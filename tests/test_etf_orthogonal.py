"""Tests for Schema v15 orthogonal ETF datasets, parsers, repo upserts, and PIT loaders."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from astock_quant.data.etf_orthogonal import (
    compute_nav_premium_rows,
    enrich_share_flow_metrics,
    parse_cboe_iv_csv,
    parse_etf_scale_df,
    parse_etf_spot_em_shares_df,
    parse_qvix_df,
    sync_etf_orthogonal_data,
)
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION
from etf_quant.data import load_etf_data_from_sqlite


def test_schema_v15_orthogonal_tables_and_repo_roundtrip(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "ortho.db")
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION >= 15

    # Upsert daily_etf_shares & verify idempotent roundtrip
    n_sh = db.upsert_daily_etf_shares(
        [
            {
                "code": "SH510300",
                "trade_date": "2026-01-05",
                "shares": 100_000_000.0,
                "share_change": 2_000_000.0,
                "share_change_pct": 0.0204,
                "net_inflow_est": 8_000_000.0,
                "source": "akshare_sse_scale",
            },
            {
                "code": "SH510300",
                "trade_date": "2026-01-06",
                "shares": 105_000_000.0,
                "share_change": 5_000_000.0,
                "share_change_pct": 0.05,
                "net_inflow_est": 20_500_000.0,
                "source": "akshare_sse_scale",
            },
        ]
    )
    assert n_sh == 2
    sh_rows = db.list_daily_etf_shares(codes=["SH510300"], start_date="2026-01-05")
    assert len(sh_rows) == 2
    assert sh_rows[1]["share_change_pct"] == pytest.approx(0.05)

    # Upsert daily_etf_iv & verify roundtrip
    n_iv = db.upsert_daily_etf_iv(
        [
            {
                "code": "SH510300",
                "trade_date": "2026-01-05",
                "iv_open": 18.2,
                "iv_high": 19.5,
                "iv_low": 17.8,
                "iv_close": 18.9,
                "source": "akshare_index_option_300etf_qvix",
            },
            {
                "code": "SH510300",
                "trade_date": "2026-01-06",
                "iv_open": 19.0,
                "iv_high": 20.1,
                "iv_low": 18.6,
                "iv_close": 19.4,
                "source": "akshare_index_option_300etf_qvix",
            },
        ]
    )
    assert n_iv == 2
    iv_rows = db.list_daily_etf_iv(codes=["SH510300"])
    assert len(iv_rows) == 2
    assert iv_rows[0]["iv_close"] == pytest.approx(18.9)


def test_nav_premium_backfill_preserves_live_intraday_iopv(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "prem.db")

    # Live intraday IOPV capture on 2026-01-06
    db.upsert_daily_etf_premium(
        [
            {
                "code": "SH513100",
                "trade_date": "2026-01-06",
                "close_price": 1.60,
                "iopv": 1.50,
                "premium_rate": 0.0667,
                "quote_time": "14:50:00",
                "source": "intraday_rollup",
            }
        ]
    )

    nav_df = pd.DataFrame(
        {
            "净值日期": ["2026-01-05", "2026-01-06", "2026-01-07"],
            "单位净值": [1.48, 1.52, 0.50],  # 2026-01-07 extreme outlier (>50% prem) filtered out
        }
    )
    raw_close = {"2026-01-05": 1.554, "2026-01-06": 1.60, "2026-01-07": 1.60}
    backfill_rows = compute_nav_premium_rows("SH513100", nav_df, raw_close)
    assert len(backfill_rows) == 2
    assert backfill_rows[0]["trade_date"] == "2026-01-05"
    assert backfill_rows[0]["premium_rate"] == pytest.approx(1.554 / 1.48 - 1.0, abs=1e-6)
    assert backfill_rows[0]["quote_time"] == "00:00:00"

    db.upsert_daily_etf_premium(backfill_rows)
    stored = {r["trade_date"]: r for r in db.list_daily_etf_premium(codes=["SH513100"])}
    # Gap date filled by nav_backfill
    assert stored["2026-01-05"]["source"] == "nav_backfill"
    assert stored["2026-01-05"]["premium_rate"] == pytest.approx(0.05, abs=1e-6)
    # Live intraday capture strictly preserved (not overwritten by quote_time='00:00:00')
    assert stored["2026-01-06"]["source"] == "intraday_rollup"
    assert stored["2026-01-06"]["premium_rate"] == pytest.approx(0.0667, abs=1e-6)


def test_parsers_and_pit_bundle_loaders(tmp_path: Path) -> None:
    sse_df = pd.DataFrame(
        {
            "基金代码": ["510300", "510050"],
            "基金份额": [100_000_000.0, 50_000_000.0],
            "统计日期": ["2026-01-05", "2026-01-05"],
        }
    )
    sse_df_d2 = pd.DataFrame(
        {
            "基金代码": ["510300"],
            "基金份额": [104_000_000.0],
            "统计日期": ["2026-01-06"],
        }
    )
    parsed = parse_etf_scale_df(sse_df, {"SH510300"}, exchange_prefix="SH")
    parsed.extend(parse_etf_scale_df(sse_df_d2, {"SH510300"}, exchange_prefix="SH"))
    enriched = enrich_share_flow_metrics(
        parsed,
        raw_close_by_code_date={("SH510300", "2026-01-06"): 4.0},
    )
    assert len(enriched) == 2
    assert enriched[0]["share_change_pct"] is None
    assert enriched[1]["share_change"] == pytest.approx(4_000_000.0)
    assert enriched[1]["share_change_pct"] == pytest.approx(0.04)
    assert enriched[1]["net_inflow_est"] == pytest.approx(16_000_000.0)

    qvix_df = pd.DataFrame(
        {
            "date": ["2026-01-05", "2026-01-06"],
            "open": [18.0, 19.0],
            "high": [19.5, 20.0],
            "low": [17.5, 18.5],
            "close": [18.8, 19.6],
        }
    )
    iv_rows = parse_qvix_df("SH510300", qvix_df)
    assert len(iv_rows) == 2
    assert iv_rows[1]["iv_close"] == pytest.approx(19.6)

    # End-to-end MarketDataBundle read-only load + PIT lag check
    db_file = tmp_path / "bundle_ortho.db"
    db = QuantDB(db_file)
    with db.transaction() as conn:
        for td, px in [("2026-01-05", 4.0), ("2026-01-06", 4.1), ("2026-01-07", 4.2)]:
            for code in ("SH510300", "SH513100"):
                conn.execute(
                    """
                    INSERT INTO daily_bars
                        (code, trade_date, raw_open, raw_high, raw_low, raw_close,
                         adj_open, adj_high, adj_low, adj_close, adj_factor, volume, amount, is_suspended, source, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, 1000.0, 1000000.0, 0, 'test', '2026-01-08')
                    """,
                    (code, td, px, px * 1.01, px * 0.99, px, px, px * 1.01, px * 0.99, px),
                )
    db.upsert_daily_etf_shares(enriched)
    db.upsert_daily_etf_iv(iv_rows)
    db.upsert_daily_etf_premium(
        [
            {"code": "SH513100", "trade_date": "2026-01-05", "premium_rate": 0.02, "quote_time": "00:00:00", "source": "nav_backfill"},
            {"code": "SH513100", "trade_date": "2026-01-07", "premium_rate": 0.07, "quote_time": "00:00:00", "source": "nav_backfill"},
            {"code": "SH510300", "trade_date": "2026-01-05", "premium_rate": 0.005, "quote_time": "00:00:00", "source": "nav_backfill"},
            {"code": "SH510300", "trade_date": "2026-01-07", "premium_rate": 0.018, "quote_time": "14:50:00", "source": "intraday_rollup"},
        ]
    )

    bundle = load_etf_data_from_sqlite(db_file, codes=["SH510300", "SH513100"])
    # On 2026-01-06 (idx=1), T-day share change (0.04) is NOT yet published -> lag_days=1 sees 2026-01-05 (None)
    assert bundle.latest_share_change_pct(1, "SH510300", lag_days=1) is None
    # On 2026-01-07 (idx=2), lag_days=1 sees 2026-01-06 share change (0.04)
    assert bundle.latest_share_change_pct(2, "SH510300", lag_days=1) == pytest.approx(0.04)
    # QVIX is contemporaneous at close
    assert bundle.latest_iv_close(1, "SH510300") == pytest.approx(19.6)
    # Automatic PIT lag for nav_backfill:
    # - QDII SH513100 nav_backfill lags by 2 days -> 2026-01-07 sees 2026-01-05 (0.02), never leaks 0.07
    assert bundle.latest_premium_rate("2026-01-05", "SH513100") is None
    assert bundle.latest_premium_rate("2026-01-07", "SH513100") == pytest.approx(0.02)
    # - Domestic SH510300 nav_backfill lags by 1 day -> 2026-01-06 sees 2026-01-05 (0.005)
    assert bundle.latest_premium_rate("2026-01-05", "SH510300") is None
    assert bundle.latest_premium_rate("2026-01-06", "SH510300") == pytest.approx(0.005)
    # - Live intraday_rollup on 2026-01-07 has 0 lag and takes priority over backfill
    assert bundle.latest_premium_rate("2026-01-07", "SH510300") == pytest.approx(0.018)


def test_szse_retry_and_em_spot_fallback_with_unit_normalization(tmp_path: Path) -> None:
    # 1) Unit normalization check: 10,000-share unit vs raw shares
    spot_df = pd.DataFrame(
        {
            "代码": ["159915", "510300"],
            # 159915 reported in 10,000-share units (2_500_000 * 10_000 = 2.5e10 shares * 2.0 = 5e10 mcap)
            "最新份额": [2_500_000.0, 50_000_000_000.0],
            "总市值": [50_000_000_000.0, 200_000_000_000.0],
            "最新价": [2.0, 4.0],
            "数据日期": ["2026-12-16", "2026-12-16"],
        }
    )
    parsed = parse_etf_spot_em_shares_df(spot_df, {"SZ159915", "SH510300"})
    by_code = {str(r["code"]): float(r["shares"]) for r in parsed}
    assert by_code["SZ159915"] == pytest.approx(25_000_000_000.0)
    assert by_code["SH510300"] == pytest.approx(50_000_000_000.0)

    # 2) End-to-end SZSE SSL failure retries then falls back to EastMoney spot seamlessly
    db = QuantDB(tmp_path / "szse_fb.db")
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO daily_bars
                (code, trade_date, raw_open, raw_high, raw_low, raw_close,
                 adj_open, adj_high, adj_low, adj_close, adj_factor, volume, amount, is_suspended, source, updated_at)
            VALUES ('SZ159915', '2026-12-16', 2.0, 2.05, 1.98, 2.0, 2.0, 2.05, 1.98, 2.0, 1.0, 1e7, 2e7, 0, 'test', '2026-12-16')
            """
        )

    class FakeAk:
        def __init__(self) -> None:
            self.szse_calls = 0
            self.spot_calls = 0

        def fund_etf_scale_szse(self) -> pd.DataFrame:
            self.szse_calls += 1
            raise RuntimeError("SSLEOFError simulated")

        def fund_etf_spot_em(self) -> pd.DataFrame:
            self.spot_calls += 1
            return spot_df

    fake_ak = FakeAk()
    summary = sync_etf_orthogonal_data(
        db,
        ["SZ159915"],
        sync_nav_premium=False,
        sync_shares=True,
        sync_qvix=False,
        latest_trade_date="2026-12-16",
        ak_module=fake_ak,
        szse_retries=2,
        retry_sleep_sec=0.0,
    )
    assert fake_ak.szse_calls == 2
    assert fake_ak.spot_calls == 1
    assert summary.shares_written == 1
    assert summary.errors == []
    stored = db.list_daily_etf_shares(codes=["SZ159915"])
    assert len(stored) == 1
    assert stored[0]["source"] == "akshare_em_spot_scale"
    assert stored[0]["shares"] == pytest.approx(25_000_000_000.0)


def test_daily_review_workflow_triggers_etf_orthogonal_sync_nonblocking(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from astock_quant.config import AppConfig
    from astock_quant.service import QuantService

    cfg = AppConfig()
    cfg.database.path = str(tmp_path / "daily.db")
    cfg.market.enable_daily_etf_orthogonal_sync = True
    svc = QuantService(config=cfg)
    svc.db.upsert_trading_calendar(["2026-12-16"])

    dummy_audit = SimpleNamespace(issues=[])
    monkeypatch.setattr(svc.market_data, "ensure_trading_calendar", lambda reference_date=None: (False, []))
    monkeypatch.setattr(svc, "sync_market_data", lambda **kwargs: ({"SH510300": 1}, {}))
    monkeypatch.setattr(svc, "audit_data_quality", lambda: dummy_audit)
    monkeypatch.setattr(svc, "generate_dual_decisions", lambda **kwargs: {})

    calls: list[str] = []

    def _boom_ortho(*, trade_date=None, **kwargs):
        calls.append(str(trade_date))
        raise RuntimeError("transient network failure")

    monkeypatch.setattr(svc, "sync_etf_orthogonal_daily", _boom_ortho)

    # Review slot calls orthogonal sync and remains completed even if orthogonal sync fails
    res = svc.run_daily_workflow(slot="review", run_date="2026-12-16", accounts=["paper"], notify=False)
    assert res.status == "completed"
    assert calls == ["2026-12-16"]

    # Preclose slot must NOT call orthogonal sync
    calls.clear()
    monkeypatch.setattr(svc, "audit_preclose_readiness", lambda reference_date=None: dummy_audit)
    res_pre = svc.run_daily_workflow(slot="preclose", run_date="2026-12-16", accounts=["paper"], notify=False)
    assert res_pre.status == "completed"
    assert calls == []


def test_cboe_iv_parser_strict_pit_alignment_and_v17_iv_engine(tmp_path: Path) -> None:
    from etf_quant.engines import create_etf_combiner, list_etf_engine_versions
    from etf_quant.config import EtfStrategyConfig

    csv_text = "DATE,OPEN,HIGH,LOW,CLOSE\n01/05/2026,15.0,16.0,14.5,15.5\n01/06/2026,16.0,22.0,15.5,21.5\n"
    rows = parse_cboe_iv_csv("SH513500", csv_text)
    assert len(rows) == 2
    assert rows[0]["trade_date"] == "2026-01-05"
    assert rows[0]["iv_close"] == pytest.approx(15.5)
    assert rows[1]["trade_date"] == "2026-01-06"
    assert rows[1]["iv_close"] == pytest.approx(21.5)

    # Verify strict US-timezone PIT lag (< T) & SH510880 proxy inheritance from SH510300/SH510050
    db_file = tmp_path / "cboe_pit.db"
    db = QuantDB(db_file)
    with db.transaction() as conn:
        for td, px in [("2026-01-05", 2.0), ("2026-01-06", 2.02), ("2026-01-07", 2.04)]:
            for code in ("SH510880", "SH513500"):
                conn.execute(
                    """
                    INSERT INTO daily_bars
                        (code, trade_date, raw_open, raw_high, raw_low, raw_close,
                         adj_open, adj_high, adj_low, adj_close, adj_factor, volume, amount, is_suspended, source, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, 1000.0, 1000000.0, 0, 'test', '2026-01-08')
                    """,
                    (code, td, px, px * 1.01, px * 0.99, px, px, px * 1.01, px * 0.99, px),
                )
    db.upsert_daily_etf_iv(rows)
    db.upsert_daily_etf_iv(
        [
            {"code": "SH510050", "trade_date": "2026-01-05", "iv_close": 19.2, "source": "akshare_qvix"},
            {"code": "SH510300", "trade_date": "2026-01-06", "iv_close": 18.4, "source": "akshare_qvix"},
        ]
    )

    bundle = load_etf_data_from_sqlite(db_file, codes=["SH510880", "SH513500"])
    # US VIX on 2026-01-05 is NOT visible on A-share 2026-01-05 (idx=0); visible on 2026-01-06 (idx=1)
    assert bundle.latest_iv_close(0, "SH513500") is None
    assert bundle.latest_iv_close(1, "SH513500") == pytest.approx(15.5)
    # US VIX jump (21.5) on 2026-01-06 is NOT leaked onto 2026-01-06; visible on 2026-01-07 (idx=2)
    assert bundle.latest_iv_close(2, "SH513500") == pytest.approx(21.5)
    # SH510880 inherits SH510050 on idx=0 (contemporaneous) and prefers SH510300 on idx=1
    assert bundle.latest_iv_close(0, "SH510880") == pytest.approx(19.2)
    assert bundle.latest_iv_close(1, "SH510880") == pytest.approx(18.4)

    # Engine registration check
    versions = list_etf_engine_versions()
    assert "v1.6" in versions and "v1.7" in versions and "v1.7-iv" in versions
    cfg = EtfStrategyConfig()
    cfg.meta.engine_version = "v1.7-iv"
    comb = create_etf_combiner(cfg)
    assert comb.__class__.__name__ == "EwmaYzIvDualEngineCombiner"


def test_bars_repo_orthogonal_query_helpers(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "repo_helpers.db")
    assert db.list_recent_bar_trade_dates(5) == []
    assert db.list_recent_bar_trade_dates(0) == []
    assert db.list_present_bar_codes([]) == []
    assert db.get_bar_raw_closes_map([]) == {}

    with db.transaction() as conn:
        for code, td, px in [
            ("SH510300", "2026-01-05", 4.0),
            ("SH510300", "2026-01-06", 4.1),
            ("SH513100", "2026-01-07", 1.5),
            ("SH513500", "2026-01-07", 0.0),
        ]:
            conn.execute(
                """
                INSERT INTO daily_bars
                    (code, trade_date, raw_open, raw_high, raw_low, raw_close,
                     adj_open, adj_high, adj_low, adj_close, adj_factor, volume, amount, is_suspended, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, 1000.0, 1000000.0, 0, 'test', '2026-01-08')
                """,
                (code, td, px, px, px, px, px, px, px, px),
            )

    assert db.list_recent_bar_trade_dates(2) == ["2026-01-07", "2026-01-06"]
    assert db.list_present_bar_codes(["SZ159915", "SH513100", "SH510300", "SH513100"]) == [
        "SH513100",
        "SH510300",
    ]
    closes = db.get_bar_raw_closes_map(["SH510300", "SH513500", "SZ159915"])
    assert closes == {"SH510300": {"2026-01-05": 4.0, "2026-01-06": 4.1}}
