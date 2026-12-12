from __future__ import annotations

import json
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

from astock_quant.config import load_config
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.providers import TencentHttpProvider
from astock_quant.data.quality import audit_database_quality, validate_bars_on_ingest
from astock_quant.data.symbol import resolve_pit_limit_pct
from astock_quant.models import AssetType, DailyBar, WatchlistItem
from astock_quant.scheduler.daily_runner import run_daily_workflow
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.strategy.indicators import compute_indicators


def test_d1_1_star_board_volume_normalization_and_vwap_gate() -> None:
    """D1-1: Tencent 688/689 volume is converted from shares to lots; VWAP mismatch is rejected."""

    def handler(request: httpx.Request) -> httpx.Response:
        # Tencent returns STAR board volume in shares (e.g. 100,000 shares = 1,000 lots),
        # trailing amount col in 万元 (e.g. 500 万元 = 5,000,000 元 -> VWAP = 50.0元)
        payload = {
            "data": {
                "sh688981": {
                    "day": [
                        ["2026-12-08", "49.5", "50.5", "51.0", "49.0", "100000", "", "", "500.0"],
                    ]
                }
            }
        }
        return httpx.Response(200, text=json.dumps(payload))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = TencentHttpProvider(client=client)
    bars = provider.fetch_history("SH688981", AssetType.STOCK, "2026-12-08", "2026-12-08", raw_only=True)
    assert len(bars) == 1
    assert bars[0].volume == pytest.approx(1000.0)
    assert bars[0].amount == pytest.approx(5_000_000.0)
    vwap = bars[0].amount / (bars[0].volume * 100.0)
    assert bars[0].raw_low * 0.98 <= vwap <= bars[0].raw_high * 1.02

    # Bad bar where volume was NOT normalized (100x too big -> VWAP=0.50 outside [49, 51])
    bad_bar = bars[0].model_copy(update={"volume": 100000.0})
    rejected: list[tuple[DailyBar, str, str]] = []
    cleaned, issues = validate_bars_on_ingest([bad_bar], asset_type=AssetType.STOCK, rejected_out=rejected)
    assert cleaned == []
    assert len(rejected) == 1
    assert rejected[0][1] == "vwap_unit_mismatch"
    assert any(i.severity == "ERROR" and i.category == "vwap_unit_mismatch" for i in issues)


def test_d1_1_vol_rank60_unified_ignoring_turnover_rate() -> None:
    """D1-1: vol_rank60 must use volume consistently regardless of turnover_rate presence."""
    n = 65
    dates = pd.bdate_range("2026-06-01", periods=n).strftime("%Y-%m-%d").tolist()
    vol = np.linspace(1000.0, 5000.0, n)
    base = pd.DataFrame(
        {
            "trade_date": dates,
            "raw_open": np.full(n, 10.0),
            "raw_high": np.full(n, 10.2),
            "raw_low": np.full(n, 9.8),
            "raw_close": np.full(n, 10.0),
            "adj_open": np.full(n, 10.0),
            "adj_high": np.full(n, 10.2),
            "adj_low": np.full(n, 9.8),
            "adj_close": np.full(n, 10.0),
            "adj_factor": np.ones(n),
            "volume": vol,
            "amount": vol * 1000.0,
        }
    )
    with_tr = base.copy()
    # Reversed turnover_rate would flip vol_rank60 if the old branch were still active
    with_tr["turnover_rate"] = np.linspace(10.0, 1.0, n)
    ind_no_tr = compute_indicators(base)
    ind_with_tr = compute_indicators(with_tr)
    assert np.allclose(
        ind_no_tr["vol_rank60"].dropna().to_numpy(),
        ind_with_tr["vol_rank60"].dropna().to_numpy(),
    )


def test_d1_2_pit_limit_rules_and_db_seed(tmp_path: Path) -> None:
    """D1-2: ChiNext is 10% before 2020-08-24 and 20% from 2020-08-24; DB v6 seeds limit_rules."""
    db = QuantDB(tmp_path / "d1_2.db")
    assert db.get_schema_version() >= 6
    rules = db.list_limit_rules()
    assert len(rules) >= 10

    assert resolve_pit_limit_pct("SZ300750", AssetType.STOCK, "2020-08-21", rules=rules) == pytest.approx(0.10)
    assert resolve_pit_limit_pct("SZ300750", AssetType.STOCK, "2020-08-24", rules=rules) == pytest.approx(0.20)
    assert resolve_pit_limit_pct("SZ300750", AssetType.STOCK, "2020-08-21", is_st=True, rules=rules) == pytest.approx(0.05)
    assert resolve_pit_limit_pct("SZ300750", AssetType.STOCK, "2020-08-24", is_st=True, rules=rules) == pytest.approx(0.20)
    assert resolve_pit_limit_pct("SH688981", AssetType.STOCK, "2020-01-02", rules=rules) == pytest.approx(0.20)
    assert resolve_pit_limit_pct("SH600519", AssetType.STOCK, "2026-12-08", rules=rules) == pytest.approx(0.10)
    assert resolve_pit_limit_pct("SH600519", AssetType.STOCK, "2026-07-05", is_st=True, rules=rules) == pytest.approx(0.05)
    assert resolve_pit_limit_pct("SH600519", AssetType.STOCK, "2026-12-08", is_st=True, rules=rules) == pytest.approx(0.10)


def test_d1_3_quarantine_and_fail_closed_daily_workflow(tmp_path: Path) -> None:
    """D1-3: Rejected dirty bars go to data_quarantine, and daily review fails closed on ERROR audit."""
    cfg = load_config()
    svc = QuantService(config=cfg, db_path=tmp_path / "d1_3.db")
    svc.db.upsert_trading_calendar(["2026-12-07", "2026-12-08"])

    # Ingest a VWAP-mismatched bar via MarketDataService._clean_bars -> must quarantine
    bad_bar = DailyBar(
        code="SH688981",
        trade_date="2026-12-08",
        raw_open=50.0,
        raw_high=51.0,
        raw_low=49.0,
        raw_close=50.5,
        adj_open=50.0,
        adj_high=51.0,
        adj_low=49.0,
        adj_close=50.5,
        adj_factor=1.0,
        volume=100000.0,
        amount=5_000_000.0,
        source="tencent",
    )
    cleaned = svc.market_data._clean_bars([bad_bar], AssetType.STOCK)
    assert cleaned == []
    assert svc.db.count_quarantine_rows() == 1
    q_rows = svc.db.list_quarantine_rows()
    assert q_rows[0]["category"] == "vwap_unit_mismatch"

    # Directly insert a VWAP-mismatched bar to trigger audit ERROR -> daily review must fail closed
    svc.db.upsert_bars([bad_bar])
    rep = audit_database_quality(svc.db)
    assert any(i.severity == "ERROR" and i.category == "vwap_unit_mismatch" for i in rep.issues)

    svc.sync_market_data = lambda **_kw: ({}, {})  # type: ignore[method-assign]
    wf_res = run_daily_workflow(svc, slot="review", run_date="2026-12-08", notify=False)
    assert wf_res.status == "blocked_data_quality"


def test_d1_4_data_version_snapshot_and_d1_5_column_pruning(tmp_path: Path) -> None:
    """D1-4 & D1-5: Data version hash + Parquet/CSV snapshot with manifest.json + pruned batch read."""
    db = QuantDB(tmp_path / "d1_45.db")
    db.set_meta("adj_method", "multiplicative_ca")
    db.upsert_bars(
        [
            DailyBar(
                code="SH600519",
                trade_date="2026-12-07",
                raw_open=1500.0,
                raw_high=1520.0,
                raw_low=1490.0,
                raw_close=1510.0,
                adj_open=1500.0,
                adj_high=1520.0,
                adj_low=1490.0,
                adj_close=1510.0,
                adj_factor=1.0,
                volume=10000.0,
                amount=1.51e9,
                source="tencent",
            )
        ]
    )

    # D1-5: get_bars_batch_df prunes updated_at/source by default
    batch = db.get_bars_batch_df(["SH600519"])
    df = batch["SH600519"]
    assert "updated_at" not in df.columns
    assert "source" not in df.columns
    assert "adj_close" in df.columns

    # D1-4: export_data_snapshot writes manifest.json + records data_versions
    snap_dir = tmp_path / "snap"
    snap = db.export_data_snapshot(snap_dir, as_of_date="2026-12-07")
    assert Path(snap["manifest_path"]).exists()
    assert len(str(snap["dataset_hash"])) == 16
    assert snap["exported_rows"] == 1
    assert len(db.list_data_versions()) == 1


def test_d1_6_dual_source_reconciliation(tmp_path: Path) -> None:
    """D1-6: reconcile_with_secondary_source detects close/volume discrepancies cleanly."""
    db = QuantDB(tmp_path / "d1_6.db")
    cfg = load_config()
    db.upsert_bars(
        [
            DailyBar(
                code="SH600519",
                trade_date="2026-12-07",
                raw_open=1500.0,
                raw_high=1520.0,
                raw_low=1490.0,
                raw_close=1510.0,
                adj_open=1500.0,
                adj_high=1520.0,
                adj_low=1490.0,
                adj_close=1510.0,
                adj_factor=1.0,
                volume=10000.0,
                amount=1.51e9,
                source="tencent",
            ),
            DailyBar(
                code="SH600519",
                trade_date="2026-12-08",
                raw_open=1510.0,
                raw_high=1530.0,
                raw_low=1500.0,
                raw_close=1520.0,
                adj_open=1510.0,
                adj_high=1530.0,
                adj_low=1500.0,
                adj_close=1520.0,
                adj_factor=1.0,
                volume=12000.0,
                amount=1.82e9,
                source="tencent",
            ),
        ]
    )

    class _SecProvider:
        def fetch_history(self, code, asset_type, start_date, end_date, preferred_source=None, *, raw_only=False):
            return [
                DailyBar(
                    code=code,
                    trade_date="2026-12-07",
                    raw_open=1500.0,
                    raw_high=1520.0,
                    raw_low=1490.0,
                    raw_close=1510.0,
                    adj_open=1500.0,
                    adj_high=1520.0,
                    adj_low=1490.0,
                    adj_close=1510.0,
                    adj_factor=1.0,
                    volume=10000.0,
                    amount=1.51e9,
                    source="baostock",
                ),
                DailyBar(
                    code=code,
                    trade_date="2026-12-08",
                    raw_open=1510.0,
                    raw_high=1530.0,
                    raw_low=1500.0,
                    raw_close=1550.0,  # ~2% diff vs 1520
                    adj_open=1510.0,
                    adj_high=1530.0,
                    adj_low=1500.0,
                    adj_close=1550.0,
                    adj_factor=1.0,
                    volume=12000.0,
                    amount=1.86e9,
                    source="baostock",
                ),
            ]

    mds = MarketDataService(db, cfg, provider=_SecProvider())  # type: ignore[arg-type]
    rec = mds.reconcile_with_secondary_source("SH600519", AssetType.STOCK, lookback_days=20)
    assert rec["compared_days"] == 2
    assert rec["mismatched_days"] == 1
    assert rec["discrepancies"][0]["trade_date"] == "2026-12-08"
