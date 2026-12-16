from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

from astock_quant.config import load_config
from astock_quant.data.corporate_actions import (
    apply_multiplicative_adjustment,
    compute_multiplicative_adj_bars,
    infer_corporate_actions_from_bars,
    validate_corporate_action,
)
from astock_quant.data.market_data import MarketDataService, _has_pathological_adj_drop
from astock_quant.data.providers import TencentHttpProvider
from astock_quant.data.quality import (
    audit_database_quality,
    check_latest_adj_factor_integrity,
    validate_bars_on_ingest,
)
from astock_quant.data.universe import (
    audit_pit_snapshot_coverage,
    backfill_universe_snapshots_to_db,
)
from astock_quant.models import (
    AssetType,
    CorporateAction,
    DailyBar,
    InstrumentMeta,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.strategy.alpha_engine import AlphaEngine
from astock_quant.strategy.indicators import compute_indicators


def test_d0_1_tencent_hfq_missing_latest_bar_carries_forward() -> None:
    """D0-1: When Tencent hfq is missing the latest bar, carry forward prior adj_factor (never reset to 1.0)."""

    def handler(request: httpx.Request) -> httpx.Response:
        param = request.url.params.get("param", "")
        if param.endswith(",hfq"):
            payload = {
                "data": {
                    "sh600008": {
                        "hfqday": [
                            ["2026-12-04", "26.00", "26.20", "26.50", "25.80", "10000"],
                            ["2026-12-07", "26.20", "26.39", "26.60", "26.00", "12000"],
                            # 2026-12-08 hfq intentionally missing!
                        ]
                    }
                }
            }
        else:
            payload = {
                "data": {
                    "sh600008": {
                        "day": [
                            ["2026-12-04", "2.65", "2.67", "2.70", "2.63", "10000"],
                            ["2026-12-07", "2.67", "2.69", "2.71", "2.65", "12000"],
                            ["2026-12-08", "2.68", "2.70", "2.72", "2.66", "11000"],
                        ]
                    }
                }
            }
        return httpx.Response(200, text=json.dumps(payload))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = TencentHttpProvider(client=client)
    bars = provider.fetch_history("SH600008", AssetType.STOCK, "2026-12-04", "2026-12-08")
    assert len(bars) == 3
    prev_af = bars[1].adj_factor
    assert prev_af > 9.0
    # Latest bar must carry forward prev_af instead of resetting to 1.0
    assert bars[2].adj_factor == pytest.approx(prev_af, rel=1e-6)
    assert bars[2].adj_close == pytest.approx(2.70 * prev_af, rel=1e-6)

    # Indicators (ret_1d / atr14) must stay smooth with no -90% cliff
    df = pd.DataFrame([b.model_dump() for b in bars])
    ind = compute_indicators(df)
    assert abs(float(ind.iloc[-1]["ret_1d"])) < 0.05


def test_d0_1_validate_bars_rejects_dirty_adj_reset_and_pre_decision_gate() -> None:
    """D0-1: Ingest validation rejects adj_factor==1 after >1.01, and pre-decision gate flags >1% dirty."""
    bars = [
        DailyBar(
            code="SH600008",
            trade_date="2026-12-07",
            raw_open=2.67,
            raw_high=2.71,
            raw_low=2.65,
            raw_close=2.69,
            adj_open=26.20,
            adj_high=26.60,
            adj_low=26.00,
            adj_close=26.39,
            adj_factor=26.39 / 2.69,
            volume=10000.0,
            amount=2.69e6,
        ),
        DailyBar(
            code="SH600008",
            trade_date="2026-12-08",
            raw_open=2.68,
            raw_high=2.72,
            raw_low=2.66,
            raw_close=2.70,
            adj_open=2.68,
            adj_high=2.72,
            adj_low=2.66,
            adj_close=2.70,
            adj_factor=1.0,
            volume=11000.0,
            amount=2.97e6,
        ),
    ]
    cleaned, issues = validate_bars_on_ingest(bars, asset_type=AssetType.STOCK)
    assert len(cleaned) == 1
    assert cleaned[0].trade_date == "2026-12-07"
    assert any(i.severity == "ERROR" and i.category == "dirty_adj_factor_reset" for i in issues)

    df_dirty = pd.DataFrame([b.model_dump() for b in bars])
    ok, ratio, dirty_codes = check_latest_adj_factor_integrity({"SH600008": df_dirty}, "2026-12-08")
    assert ok is False
    assert ratio == pytest.approx(1.0)
    assert dirty_codes == ["SH600008"]


def test_d0_2_standard_multiplicative_adjustment_invariants() -> None:
    """D0-2: Multiplicative factor changes ONLY on ex-dates; non-ex-date adj return == raw return (<1e-6)."""
    dates = ["2025-05-06", "2025-05-07", "2025-05-08", "2025-05-09", "2025-05-12"]
    # Ex-date on 2025-05-08: cash_div=1.0, bonus_ratio=0.5 (10送5)
    # Prev raw_close = 31.0 -> P_ex = (31.0 - 1.0) / 1.5 = 20.0 -> factor jump = 31.0 / 20.0 = 1.55
    raw_closes = [30.0, 31.0, 20.4, 21.0, 20.5]
    bars = [
        DailyBar(
            code="SH600001",
            trade_date=dt,
            raw_open=rc * 0.99,
            raw_high=rc * 1.02,
            raw_low=rc * 0.98,
            raw_close=rc,
            adj_open=rc * 0.99,
            adj_high=rc * 1.02,
            adj_low=rc * 0.98,
            adj_close=rc,
            adj_factor=1.0,
            volume=50000.0,
            amount=1e8,
        )
        for dt, rc in zip(dates, raw_closes)
    ]
    ca = [
        CorporateAction(
            code="SH600001",
            ex_date="2025-05-08",
            cash_dividend_per_share=1.0,
            bonus_shares_ratio=0.5,
            source="provider",
        )
    ]

    adj_bars = apply_multiplicative_adjustment(bars, ca)
    assert adj_bars[0].adj_factor == pytest.approx(1.0)
    assert adj_bars[1].adj_factor == pytest.approx(1.0)
    assert adj_bars[2].adj_factor == pytest.approx(1.55, rel=1e-6)
    assert adj_bars[3].adj_factor == pytest.approx(1.55, rel=1e-6)
    assert adj_bars[4].adj_factor == pytest.approx(1.55, rel=1e-6)

    # Non-ex-date returns match raw returns to < 1e-6
    for idx in (1, 3, 4):
        raw_ret = adj_bars[idx].raw_close / adj_bars[idx - 1].raw_close - 1.0
        adj_ret = adj_bars[idx].adj_close / adj_bars[idx - 1].adj_close - 1.0
        assert abs(adj_ret - raw_ret) < 1e-6

    # Ex-date open return matches raw_open / P_ex - 1 (zero intraday distortion)
    ex_open_ret = adj_bars[2].adj_open / adj_bars[1].adj_close - 1.0
    expected_ex_open_ret = (20.4 * 0.99) / 20.0 - 1.0
    assert ex_open_ret == pytest.approx(expected_ex_open_ret, abs=1e-6)

    # DataFrame version matches identically
    df_out = compute_multiplicative_adj_bars(pd.DataFrame([b.model_dump() for b in bars]), ca)
    assert df_out["adj_factor"].tolist() == [b.adj_factor for b in adj_bars]


def test_d0_3_stale_calendar_and_no_cross_date_scoring(tmp_path: Path) -> None:
    """D0-3: Stale calendar resolves weekday close independently, and AlphaEngine forbids cross-date fallback."""
    cfg = load_config()
    svc = QuantService(config=cfg, db_path=tmp_path / "d0_3.db")
    svc.db.upsert_trading_calendar(["2026-12-03", "2026-12-04"])

    # Calendar stops at 2026-12-04, but now is Tuesday 2026-12-08 15:35 -> must expect 2026-12-08 (not None!)
    expected = svc.resolve_expected_close_date(reference_dt=datetime(2026, 12, 8, 15, 35))
    assert expected == "2026-12-08"

    # AlphaEngine.score_cross_section with explicit as_of_date missing from bars must return {}
    engine = AlphaEngine(cfg)
    dates = pd.bdate_range("2026-09-01", periods=40).strftime("%Y-%m-%d").tolist()
    df = pd.DataFrame(
        {
            "trade_date": dates,
            "adj_open": np.linspace(10, 12, 40),
            "adj_high": np.linspace(10.2, 12.2, 40),
            "adj_low": np.linspace(9.8, 11.8, 40),
            "adj_close": np.linspace(10.1, 12.1, 40),
            "volume": np.full(40, 10000.0),
            "amount": np.full(40, 1e8),
            "is_suspended": np.zeros(40, dtype=bool),
        }
    )
    items = [WatchlistItem(code="SH600001", name="测试", asset_type=AssetType.STOCK)]
    res_missing = engine.score_cross_section(items, {"SH600001": df}, as_of_date="2026-12-08")
    assert res_missing == {}


def test_d0_4_negative_bonus_blocked_and_pathological_drop_no_full_refresh() -> None:
    """D0-4: Negative inferred splits are blocked, last bar is excluded, and pathological drop blocks full refresh."""
    dates = pd.bdate_range("2026-11-01", periods=10).strftime("%Y-%m-%d").tolist()
    rows = []
    for i, dt in enumerate(dates):
        af = 10.0 if i < 9 else 1.0  # Last bar has dirty adj_factor=1.0 (-90% collapse)
        rc = 10.0
        rows.append(
            {
                "trade_date": dt,
                "raw_open": rc * 0.99,
                "raw_high": rc * 1.01,
                "raw_low": rc * 0.98,
                "raw_close": rc,
                "adj_open": rc * 0.99 * af,
                "adj_high": rc * 1.01 * af,
                "adj_low": rc * 0.98 * af,
                "adj_close": rc * af,
                "adj_factor": af,
            }
        )
    df = pd.DataFrame(rows)
    inferred = infer_corporate_actions_from_bars("SH600008", df)
    assert inferred == []
    # Even if exclude_last_bar=False, negative inferred bonus must still be rejected!
    inferred_all = infer_corporate_actions_from_bars("SH600008", df, exclude_last_bar=False)
    assert all(a.bonus_shares_ratio >= 0.0 for a in inferred_all)

    bad_ca = CorporateAction(
        code="SH600008",
        ex_date="2026-12-08",
        cash_dividend_per_share=0.0,
        bonus_shares_ratio=-0.90,
        source="inferred",
    )
    ok, _ = validate_corporate_action(bad_ca, prev_raw_close=10.0)
    assert ok is False

    cached_tail = df.iloc[5:9]
    fetched_dirty = [
        DailyBar(
            code="SH600008",
            trade_date=dates[-1],
            raw_open=9.9,
            raw_high=10.1,
            raw_low=9.8,
            raw_close=10.0,
            adj_open=9.9,
            adj_high=10.1,
            adj_low=9.8,
            adj_close=10.0,
            adj_factor=1.0,
            volume=1000.0,
            amount=1e6,
        )
    ]
    assert _has_pathological_adj_drop(cached_tail, fetched_dirty) is True


def test_d0_5_no_silent_current_constituent_backfill_and_pit_audit(tmp_path: Path) -> None:
    """D0-5: Missing historical constituents must NOT silently backfill from current watchlist."""
    db = QuantDB(tmp_path / "d0_5.db")
    db.upsert_watchlist_batch(
        [WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK)]
    )
    db.upsert_instruments_batch(
        [
            InstrumentMeta(
                code="SH600519",
                name="贵州茅台",
                asset_type=AssetType.STOCK,
                list_date="2001-08-27",
                float_mv=2.0e12,
            )
        ],
        overwrite_manual_fields=True,
    )

    res = backfill_universe_snapshots_to_db(
        db,
        start_date="2024-01-01",
        end_date="2024-07-05",
        presets=["zz1000"],
        historical_constituent_fetcher=lambda _p, _d: [],
    )
    assert res["dates_written"] == 0
    assert len(res["non_pit_dates"]) == 3

    # Audit PIT coverage with one missing-bar member
    db.upsert_universe_snapshots(
        [
            UniverseSnapshotRow(
                as_of_date="2024-01-01",
                universe_name="csi800",
                code="SH600519",
            ),
            UniverseSnapshotRow(
                as_of_date="2024-01-01",
                universe_name="csi800",
                code="SH600999",  # no bars in DB
            ),
        ]
    )
    db.upsert_bars(
        [
            DailyBar(
                code="SH600519",
                trade_date="2024-01-02",
                raw_open=1700.0,
                raw_high=1710.0,
                raw_low=1690.0,
                raw_close=1705.0,
                adj_open=1700.0,
                adj_high=1710.0,
                adj_low=1690.0,
                adj_close=1705.0,
                adj_factor=1.0,
                volume=10000.0,
                amount=1.7e9,
            )
        ]
    )
    audit = audit_pit_snapshot_coverage(db)
    assert audit["unique_data_missing_codes"] == ["SH600999"]
    assert audit["overall_missing_ratio"] == pytest.approx(0.5)

    # Default config unifies live & backtest size neutralization to log(ADV20)
    cfg = load_config()
    assert cfg.universe.use_float_mv_neutralize is False


def test_d0_audit_database_quality_flags_d0_errors(tmp_path: Path) -> None:
    """audit_database_quality must emit ERROR for negative CA, dirty latest adj_factor, and stale calendar."""
    db = QuantDB(tmp_path / "d0_audit.db")
    db.upsert_trading_calendar(["2026-12-04"])
    db.upsert_bars(
        [
            DailyBar(
                code="SH600008",
                trade_date="2026-12-07",
                raw_open=2.67,
                raw_high=2.71,
                raw_low=2.65,
                raw_close=2.69,
                adj_open=26.20,
                adj_high=26.60,
                adj_low=26.00,
                adj_close=26.39,
                adj_factor=9.81,
                volume=10000.0,
                amount=2.69e7,
            ),
            DailyBar(
                code="SH600008",
                trade_date="2026-12-08",
                raw_open=2.68,
                raw_high=2.72,
                raw_low=2.66,
                raw_close=2.70,
                adj_open=2.68,
                adj_high=2.72,
                adj_low=2.66,
                adj_close=2.70,
                adj_factor=1.0,
                volume=11000.0,
                amount=2.97e7,
            ),
        ]
    )
    # P2-1B [D2-4]: upsert_corporate_actions blocks negative bonus_shares_ratio pre-write.
    written = db.upsert_corporate_actions(
        [
            CorporateAction(
                code="SH600008",
                ex_date="2026-12-08",
                cash_dividend_per_share=0.0,
                bonus_shares_ratio=-0.898,
                source="inferred",
            )
        ]
    )
    assert written == 0
    # Simulate a legacy dirty row already in SQLite to verify audit_database_quality catches it.
    with db._conn() as conn:
        conn.execute(
            """
            INSERT INTO corporate_actions (code, ex_date, cash_dividend_per_share, bonus_shares_ratio, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("SH600008", "2026-12-08", 0.0, -0.898, "inferred", "2026-12-08T00:00:00"),
        )
    rep = audit_database_quality(db)
    err_cats = {i.category for i in rep.issues if i.severity == "ERROR"}
    assert "dirty_latest_adj_factor" in err_cats
    assert "negative_bonus_ca" in err_cats
    assert "stale_trading_calendar" in err_cats


def test_d0_2_tencent_raw_only_skips_hfq_request() -> None:
    """raw_only=True must fetch only raw klines without issuing any hfq request."""
    requested_params: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        param = request.url.params.get("param", "")
        requested_params.append(param)
        assert not param.endswith(",hfq"), "raw_only=True must not request hfq"
        payload = {
            "data": {
                "sh600519": {
                    "day": [
                        ["2026-12-07", "1500.0", "1510.0", "1520.0", "1495.0", "20000"],
                        ["2026-12-08", "1512.0", "1525.0", "1530.0", "1508.0", "21000"],
                    ]
                }
            }
        }
        return httpx.Response(200, text=json.dumps(payload))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = TencentHttpProvider(client=client)
    bars = provider.fetch_history(
        "SH600519",
        AssetType.STOCK,
        "2026-12-07",
        "2026-12-08",
        raw_only=True,
    )
    assert len(requested_params) == 1
    assert len(bars) == 2
    assert all(b.adj_factor == pytest.approx(1.0) for b in bars)
    assert bars[1].raw_close == pytest.approx(1525.0)


def test_d0_2_market_data_multiplicative_incremental_and_ex_date_sync(tmp_path: Path) -> None:
    """In multiplicative_ca mode, incremental sync fetches raw_only and carries/multiplies adj_factor."""
    db = QuantDB(tmp_path / "d0_2_mult_sync.db")
    cfg = load_config()
    db.set_meta("adj_method", "multiplicative_ca")
    db.upsert_trading_calendar(["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09"])

    # Seed existing multiplicative bars through 2026-12-07 with adj_factor=1.50
    db.upsert_bars(
        [
            DailyBar(
                code="SH600001",
                trade_date="2026-12-04",
                raw_open=19.8,
                raw_high=20.2,
                raw_low=19.6,
                raw_close=20.0,
                adj_open=29.7,
                adj_high=30.3,
                adj_low=29.4,
                adj_close=30.0,
                adj_factor=1.5,
                volume=10000.0,
                amount=2.0e7,
                source="tencent",
            ),
            DailyBar(
                code="SH600001",
                trade_date="2026-12-07",
                raw_open=20.0,
                raw_high=20.5,
                raw_low=19.9,
                raw_close=20.0,
                adj_open=30.0,
                adj_high=30.75,
                adj_low=29.85,
                adj_close=30.0,
                adj_factor=1.5,
                volume=12000.0,
                amount=2.4e7,
                source="tencent",
            ),
        ]
    )

    class _StubProvider:
        def __init__(self) -> None:
            self.history_calls: list[dict[str, object]] = []
            self.ca_calls: int = 0
            self.next_bars: list[DailyBar] = []
            self.next_ca: list[CorporateAction] = []

        def fetch_history(
            self,
            code: str,
            asset_type: AssetType,
            start_date: str,
            end_date: str,
            preferred_source: str | None = None,
            *,
            raw_only: bool = False,
        ) -> list[DailyBar]:
            self.history_calls.append(
                {
                    "code": code,
                    "start_date": start_date,
                    "end_date": end_date,
                    "raw_only": raw_only,
                }
            )
            return list(self.next_bars)

        def fetch_corporate_actions(
            self,
            code: str,
            asset_type: AssetType,
            start_date: str | None = None,
            end_date: str | None = None,
        ) -> list[CorporateAction]:
            self.ca_calls += 1
            return list(self.next_ca)

    stub = _StubProvider()
    mds = MarketDataService(db, cfg, provider=stub)  # type: ignore[arg-type]

    # 1) Non-ex-date incremental sync on 2026-12-08: raw_only=True, carries forward adj_factor=1.5
    stub.next_bars = [
        DailyBar(
            code="SH600001",
            trade_date="2026-12-07",
            raw_open=20.0,
            raw_high=20.5,
            raw_low=19.9,
            raw_close=20.0,
            adj_open=20.0,
            adj_high=20.5,
            adj_low=19.9,
            adj_close=20.0,
            adj_factor=1.0,
            volume=12000.0,
            amount=2.4e7,
            source="tencent",
        ),
        DailyBar(
            code="SH600001",
            trade_date="2026-12-08",
            raw_open=20.1,
            raw_high=20.6,
            raw_low=20.0,
            raw_close=20.4,
            adj_open=20.1,
            adj_high=20.6,
            adj_low=20.0,
            adj_close=20.4,
            adj_factor=1.0,
            volume=13000.0,
            amount=2.65e7,
            source="tencent",
        ),
    ]
    cnt = mds.sync_symbol("SH600001", AssetType.STOCK, end_date="2026-12-08")
    assert cnt == 1
    assert stub.history_calls[-1]["raw_only"] is True
    assert stub.history_calls[-1]["start_date"] == "2026-12-07"
    df_after_1208 = db.get_bars_df("SH600001")
    row_1208 = df_after_1208[df_after_1208["trade_date"] == "2026-12-08"].iloc[0]
    assert float(row_1208["adj_factor"]) == pytest.approx(1.5, rel=1e-6)
    assert float(row_1208["adj_close"]) == pytest.approx(20.4 * 1.5, rel=1e-6)
    assert db.list_corporate_actions(code="SH600001") == []

    # 2) Ex-date incremental sync on 2026-12-09 (10送10 + 派息0.4):
    # prev_raw_close=20.4 -> P_ex = (20.4 - 0.4) / 2.0 = 10.0 -> new_af = 1.5 * (20.4 / 10.0) = 3.06
    stub.next_ca = [
        CorporateAction(
            code="SH600001",
            ex_date="2026-12-09",
            cash_dividend_per_share=0.4,
            bonus_shares_ratio=1.0,
            source="provider",
        )
    ]
    stub.next_bars = [
        DailyBar(
            code="SH600001",
            trade_date="2026-12-09",
            raw_open=10.2,
            raw_high=10.5,
            raw_low=10.0,
            raw_close=10.3,
            adj_open=10.2,
            adj_high=10.5,
            adj_low=10.0,
            adj_close=10.3,
            adj_factor=1.0,
            volume=25000.0,
            amount=2.57e7,
            source="tencent",
        )
    ]
    cnt_ex = mds.sync_symbol("SH600001", AssetType.STOCK, end_date="2026-12-09")
    assert cnt_ex == 1
    assert stub.ca_calls == 1  # Triggered on-demand by >11.5% raw price gap
    df_after_1209 = db.get_bars_df("SH600001")
    row_1209 = df_after_1209[df_after_1209["trade_date"] == "2026-12-09"].iloc[0]
    expected_af = 1.5 * (20.4 / 10.0)
    assert float(row_1209["adj_factor"]) == pytest.approx(expected_af, rel=1e-6)
    assert float(row_1209["adj_open"]) == pytest.approx(10.2 * expected_af, rel=1e-6)
    assert float(row_1209["adj_close"]) == pytest.approx(10.3 * expected_af, rel=1e-6)
    # No inferred CA created in multiplicative mode
    assert all(a.source == "provider" for a in db.list_corporate_actions(code="SH600001"))


def test_d0_4_cross_source_constant_adj_rescale_triggers_clean_full_refresh(tmp_path: Path) -> None:
    """Cross-source constant adj_factor rescale (e.g. akshare 1.0 -> tencent 0.3776) must full-refresh cleanly."""
    dates = ["2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"]
    closes = [7.709, 7.473, 7.574, 7.563]

    def _bar(dt: str, rc: float, af: float, src: str) -> DailyBar:
        return DailyBar(
            code="SH518880",
            trade_date=dt,
            raw_open=rc,
            raw_high=rc * 1.01,
            raw_low=rc * 0.99,
            raw_close=rc,
            adj_open=rc * af,
            adj_high=rc * 1.01 * af,
            adj_low=rc * 0.99 * af,
            adj_close=rc * af,
            adj_factor=af,
            volume=100000.0,
            amount=rc * 100000.0 * 100.0,
            source=src,
        )

    cached_bars = [_bar(dt, rc, 1.0, "akshare") for dt, rc in zip(dates[:3], closes[:3])]
    cached_tail = pd.DataFrame([b.model_dump() for b in cached_bars])
    tencent_bars = [_bar(dt, rc, 0.3776, "tencent") for dt, rc in zip(dates, closes)]

    # 1) Clean cross-source constant-ratio rescale is NOT pathological
    assert _has_pathological_adj_drop(cached_tail, tencent_bars) is False

    # 2) Same-source >50% collapse remains blocked
    same_src_drop = [_bar(dt, rc, 0.3776, "akshare") for dt, rc in zip(dates, closes)]
    assert _has_pathological_adj_drop(cached_tail, same_src_drop) is True

    # 3) Cross-source reset from >1.01 to 1.0 remains blocked
    cached_high_af = pd.DataFrame(
        [_bar(dt, rc, 2.5, "akshare").model_dump() for dt, rc in zip(dates[:3], closes[:3])]
    )
    reset_to_one = [_bar(dt, rc, 1.0, "tencent") for dt, rc in zip(dates, closes)]
    assert _has_pathological_adj_drop(cached_high_af, reset_to_one) is True

    # 4) End-to-end sync_symbol: akshare cached -> tencent fallback -> full refresh on tencent
    db = QuantDB(tmp_path / "d0_4_cross_src.db")
    cfg = load_config()
    db.upsert_trading_calendar(dates)
    db.upsert_bars(cached_bars, source="akshare")

    class _CrossSourceStubProvider:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def fetch_history(
            self,
            code: str,
            asset_type: AssetType,
            start_date: str,
            end_date: str,
            preferred_source: str | None = None,
            *,
            raw_only: bool = False,
        ) -> list[DailyBar]:
            self.calls.append(
                {
                    "code": code,
                    "start_date": start_date,
                    "end_date": end_date,
                    "preferred_source": preferred_source,
                }
            )
            return [b for b in tencent_bars if start_date <= b.trade_date <= end_date]

    stub = _CrossSourceStubProvider()
    mds = MarketDataService(db, cfg, provider=stub)  # type: ignore[arg-type]
    written = mds.sync_symbol("SH518880", AssetType.ETF, end_date="2026-12-15")
    assert written == len(tencent_bars)
    assert len(stub.calls) == 2  # overlap fetch + drift full refresh
    assert stub.calls[1]["preferred_source"] == "tencent"

    df_after = db.get_bars_df("SH518880")
    assert df_after["trade_date"].tolist() == dates
    assert all(abs(float(af) - 0.3776) < 1e-6 for af in df_after["adj_factor"].tolist())
    st = db.get_sync_state("SH518880")
    assert st is not None
    assert st.status == "ok"
    assert st.last_source == "tencent"
    assert st.last_trade_date == "2026-12-15"


def test_etf_multiplicative_sync_and_rebuild_with_reverse_split(tmp_path: Path) -> None:
    """ETF in multiplicative_ca mode uses raw_only + official CA (including reverse splits) and rebuilds cleanly."""
    from astock_quant.data.quality import validate_corporate_actions_contract

    # 1) Contract allows official provider/manual ETF reverse split in [-0.9, 0), still blocks inferred < 0
    cleaned, issues = validate_corporate_actions_contract(
        [
            CorporateAction(
                code="SH512100",
                ex_date="2022-09-05",
                cash_dividend_per_share=0.0,
                bonus_shares_ratio=-0.6344,
                source="provider",
                note="ETF官方折算",
            ),
            CorporateAction(
                code="SH512100",
                ex_date="2022-09-06",
                cash_dividend_per_share=0.0,
                bonus_shares_ratio=-0.5,
                source="inferred",
            ),
        ]
    )
    assert len(cleaned) == 1
    assert cleaned[0].ex_date == "2022-09-05"
    assert cleaned[0].bonus_shares_ratio == pytest.approx(-0.6344)
    assert any(i.category == "contract_negative_corporate_action" for i in issues)

    # 2) Seed ETF bars polluted by additive hfq offset + official dividend & reverse-split CA
    db = QuantDB(tmp_path / "etf_mult.db")
    cfg = load_config()
    db.set_meta("adj_method", "multiplicative_ca")
    dates = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
    db.upsert_trading_calendar(dates)

    # Polluted bars with additive offset (+1.0) on adj_close
    db.upsert_bars(
        [
            DailyBar(
                code="SH510880",
                trade_date="2026-12-07",
                raw_open=3.0,
                raw_high=3.1,
                raw_low=2.95,
                raw_close=3.0,
                adj_open=4.0,
                adj_high=4.1,
                adj_low=3.95,
                adj_close=4.0,
                adj_factor=4.0 / 3.0,
                volume=10000.0,
                amount=3.0e6,
                source="tencent",
            ),
            DailyBar(
                code="SH510880",
                trade_date="2026-12-08",
                raw_open=2.88,
                raw_high=2.92,
                raw_low=2.85,
                raw_close=2.88,
                adj_open=3.88,
                adj_high=3.92,
                adj_low=3.85,
                adj_close=3.88,
                adj_factor=3.88 / 2.88,
                volume=10000.0,
                amount=2.88e6,
                source="tencent",
            ),
            DailyBar(
                code="SH510880",
                trade_date="2026-12-09",
                raw_open=2.95,
                raw_high=3.05,
                raw_low=2.90,
                raw_close=3.024,
                adj_open=3.95,
                adj_high=4.05,
                adj_low=3.90,
                adj_close=4.024,
                adj_factor=4.024 / 3.024,
                volume=10000.0,
                amount=3.0e6,
                source="tencent",
            ),
        ],
        source="tencent",
    )
    written_ca = db.upsert_corporate_actions(
        [
            CorporateAction(
                code="SH510880",
                ex_date="2026-12-08",
                cash_dividend_per_share=0.12,
                bonus_shares_ratio=0.0,
                source="provider",
            )
        ]
    )
    assert written_ca == 1

    # 3) rebuild_multiplicative_bars must rebuild ETF (not skip) and eliminate additive distortion
    class _EtfRawStubProvider:
        def __init__(self) -> None:
            self.raw_only_flags: list[bool] = []

        def fetch_history(
            self,
            code: str,
            asset_type: AssetType,
            start_date: str,
            end_date: str,
            preferred_source: str | None = None,
            *,
            raw_only: bool = False,
        ) -> list[DailyBar]:
            self.raw_only_flags.append(raw_only)
            return [
                DailyBar(
                    code=code,
                    trade_date="2026-12-10",
                    raw_open=3.05,
                    raw_high=3.10,
                    raw_low=3.00,
                    raw_close=3.08448,
                    adj_open=3.05,
                    adj_high=3.10,
                    adj_low=3.00,
                    adj_close=3.08448,
                    adj_factor=1.0,
                    volume=10000.0,
                    amount=3.08e6,
                    source="tencent",
                )
            ]

    stub = _EtfRawStubProvider()
    mds = MarketDataService(db, cfg, provider=stub)  # type: ignore[arg-type]
    res = mds.rebuild_multiplicative_bars(["SH510880"], include_inferred_ca=False)
    assert res["symbols_rebuilt"] == 1

    rebuilt = db.get_bars_df("SH510880")
    expected_af = 3.0 / (3.0 - 0.12)
    assert float(rebuilt.iloc[0]["adj_factor"]) == pytest.approx(1.0)
    assert float(rebuilt.iloc[1]["adj_factor"]) == pytest.approx(expected_af, rel=1e-6)
    assert float(rebuilt.iloc[2]["adj_factor"]) == pytest.approx(expected_af, rel=1e-6)
    # Non-ex-date adjusted return matches raw return exactly
    raw_ret = float(rebuilt.iloc[2]["raw_close"]) / float(rebuilt.iloc[1]["raw_close"]) - 1.0
    adj_ret = float(rebuilt.iloc[2]["adj_close"]) / float(rebuilt.iloc[1]["adj_close"]) - 1.0
    assert adj_ret == pytest.approx(raw_ret, abs=1e-6)

    # 4) Incremental ETF sync in multiplicative_ca mode fetches raw_only=True and preserves adj_factor
    written = mds.sync_symbol("SH510880", AssetType.ETF, end_date="2026-12-10")
    assert written == 1
    assert stub.raw_only_flags == [True]
    after_sync = db.get_bars_df("SH510880")
    assert float(after_sync.iloc[-1]["adj_factor"]) == pytest.approx(expected_af, rel=1e-6)
    rep = audit_database_quality(db)
    assert not any(i.category == "negative_bonus_ca" for i in rep.issues)


def test_etf_unheld_on_demand_ca_and_retroactive_rebuild(tmp_path: Path) -> None:
    """Unheld ETFs in multiplicative_ca mode auto-check official CA once/day and rebuild retroactively on late CA."""
    db = QuantDB(tmp_path / "etf_retro.db")
    cfg = load_config()
    db.set_meta("adj_method", "multiplicative_ca")
    dates = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
    db.upsert_trading_calendar(dates)

    # Seed unheld ETF bars through 2026-12-09 with adj_factor=1.0 (dividend on 2026-12-08 not yet synced)
    for dt, rc in [("2026-12-07", 3.0), ("2026-12-08", 2.88), ("2026-12-09", 2.94)]:
        db.upsert_bars(
            [
                DailyBar(
                    code="SH510880",
                    trade_date=dt,
                    raw_open=rc,
                    raw_high=rc,
                    raw_low=rc,
                    raw_close=rc,
                    adj_open=rc,
                    adj_high=rc,
                    adj_low=rc,
                    adj_close=rc,
                    adj_factor=1.0,
                    volume=10000.0,
                    amount=rc * 1.0e6,
                    source="tencent",
                )
            ],
            source="tencent",
        )

    class _RetroStubProvider:
        def __init__(self) -> None:
            self.ca_calls = 0

        def fetch_history(
            self,
            code: str,
            asset_type: AssetType,
            start_date: str,
            end_date: str,
            preferred_source: str | None = None,
            *,
            raw_only: bool = False,
        ) -> list[DailyBar]:
            return [
                DailyBar(
                    code=code,
                    trade_date="2026-12-10",
                    raw_open=3.0,
                    raw_high=3.0,
                    raw_low=3.0,
                    raw_close=3.0,
                    adj_open=3.0,
                    adj_high=3.0,
                    adj_low=3.0,
                    adj_close=3.0,
                    adj_factor=1.0,
                    volume=10000.0,
                    amount=3.0e6,
                    source="tencent",
                )
            ]

        def fetch_corporate_actions(
            self,
            code: str,
            asset_type: AssetType,
            start_date: str,
            end_date: str,
        ) -> list[CorporateAction]:
            self.ca_calls += 1
            return [
                CorporateAction(
                    code=code,
                    ex_date="2026-12-08",
                    cash_dividend_per_share=0.12,
                    bonus_shares_ratio=0.0,
                    source="provider",
                )
            ]

    stub = _RetroStubProvider()
    mds = MarketDataService(db, cfg, provider=stub)  # type: ignore[arg-type]
    # Unheld ETF incremental sync on 2026-12-10 discovers late 2026-12-08 dividend -> auto-rebuilds history + applies to 12-10
    written = mds.sync_symbol("SH510880", AssetType.ETF, end_date="2026-12-10", is_held=False)
    assert written == 1
    assert stub.ca_calls == 1

    df = db.get_bars_df("SH510880")
    expected_af = 3.0 / (3.0 - 0.12)
    assert float(df.iloc[0]["adj_factor"]) == pytest.approx(1.0)
    assert float(df.iloc[1]["adj_factor"]) == pytest.approx(expected_af, rel=1e-6)
    assert float(df.iloc[2]["adj_factor"]) == pytest.approx(expected_af, rel=1e-6)
    assert float(df.iloc[3]["adj_factor"]) == pytest.approx(expected_af, rel=1e-6)

    # Re-running on the same as_of_date does NOT re-fetch F10 CA (throttled to once/day)
    written2 = mds.sync_symbol("SH510880", AssetType.ETF, end_date="2026-12-10", is_held=False)
    assert written2 == 0
    assert stub.ca_calls == 1
