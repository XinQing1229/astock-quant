"""Comprehensive verification tests for all 4 phases of jqdatasdk-inspired upgrades."""

from __future__ import annotations

import inspect
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from astock_quant.config import AppConfig
from astock_quant.core.query_semantics import (
    apply_bar_query_semantics,
    validate_fundamental_date_args,
    validate_window_args,
)
from astock_quant.data.calendar_service import TradingCalendarService
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.preopen_snapshot import PreOpenSnapshotStore, build_preopen_info
from astock_quant.data.provider_hithink import HithinkProvider
from astock_quant.models import (
    AssetType,
    DailyBar,
    JobLockClass,
    RealtimeQuote,
    RestrictedUnlockEvent,
    WatchlistItem,
)
from astock_quant.storage.db import QuantDB
from astock_quant.strategy.pretrade_gate import evaluate_pretrade_gate
from astock_quant.web_server.app import create_app

CST = timezone(timedelta(hours=8))


def _date_ms(yyyy_mm_dd: str) -> int:
    dt = datetime.strptime(yyyy_mm_dd, "%Y-%m-%d").replace(tzinfo=CST)
    return int(dt.timestamp() * 1000)


def _parquet_bytes(df: pd.DataFrame, tmp_path: Path, name: str) -> bytes:
    p = tmp_path / name
    df.to_parquet(p, index=False)
    return p.read_bytes()


# ---------------------------------------------------------------------------
# Phase 1: Tiered Hithink dump caching & finalized-window LRU bar caching
# ---------------------------------------------------------------------------


def test_hithink_tiered_dump_ttl_and_postclose_refresh(tmp_path: Path) -> None:
    daily_10d_df = pd.DataFrame(
        [
            {
                "thscode": "600519.SH",
                "currency": "CNY",
                "interval": "1d",
                "adjusted": "none",
                "date_ms": _date_ms("2026-12-15"),
                "open_price": 1500.0,
                "high_price": 1520.0,
                "low_price": 1490.0,
                "close_price": 1510.0,
                "volume": 3500000.0,
                "turnover": 5285000000.0,
            }
        ]
    )
    daily_full_df = pd.DataFrame(
        [
            {
                "thscode": "600519.SH",
                "currency": "CNY",
                "interval": "1d",
                "adjusted": "none",
                "date_ms": _date_ms("2025-01-02"),
                "open_price": 1400.0,
                "high_price": 1410.0,
                "low_price": 1390.0,
                "close_price": 1405.0,
                "volume": 2000000.0,
                "turnover": 2810000000.0,
            }
        ]
    )
    adj_df = pd.DataFrame(
        [
            {
                "thscode": "600519.SH",
                "ticker": "600519",
                "ex_date_ms": _date_ms("2026-12-15"),
                "dividend_per_share": 10.0,
                "per_share_bonus": 0.0,
                "allotment_ratio": 0.0,
                "allotment_price": 0.0,
                "currency": "CNY",
            }
        ]
    )
    b_10d = _parquet_bytes(daily_10d_df, tmp_path, "src_10d.parquet")
    b_full = _parquet_bytes(daily_full_df, tmp_path, "src_full.parquet")
    b_ca = _parquet_bytes(adj_df, tmp_path, "src_ca.parquet")

    counts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        counts[p] = counts.get(p, 0) + 1
        if p == "/api/dump/market-dumps/daily-k-10d/download-url":
            return httpx.Response(200, json={"code": 0, "data": {"presigned_url": "https://mock.local/10d.parquet"}})
        if p == "/api/dump/market-dumps/daily-k/download-url":
            return httpx.Response(200, json={"code": 0, "data": {"presigned_url": "https://mock.local/full.parquet"}})
        if p == "/api/dump/market-dumps/adjustment-factors/download-url":
            return httpx.Response(200, json={"code": 0, "data": {"presigned_url": "https://mock.local/ca.parquet"}})
        if p == "/10d.parquet":
            return httpx.Response(200, content=b_10d)
        if p == "/full.parquet":
            return httpx.Response(200, content=b_full)
        if p == "/ca.parquet":
            return httpx.Response(200, content=b_ca)
        return httpx.Response(404)

    clock = [datetime(2026, 12, 15, 14, 0, 0, tzinfo=CST)]
    prov = HithinkProvider(
        api_key="test-key",
        base_url="https://mock.local",
        cache_dir=tmp_path / "cache",
        cache_ttl_sec=14400,
        intraday_10d_ttl_sec=300,
        now_fn=lambda: clock[0],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        allow_dotenv=False,
    )

    # 14:00 CST: initial fetch downloads 10d, full, and ca once
    prov.fetch_history("SH600519", AssetType.STOCK, "2025-01-01", "2026-12-15", raw_only=False)
    assert counts["/api/dump/market-dumps/daily-k-10d/download-url"] == 1
    assert counts["/api/dump/market-dumps/daily-k/download-url"] == 1
    assert counts["/api/dump/market-dumps/adjustment-factors/download-url"] == 1

    # 14:02 CST (within 300s intraday TTL): all 3 hit cache
    clock[0] = datetime(2026, 12, 15, 14, 2, 0, tzinfo=CST)
    prov.fetch_history("SH600519", AssetType.STOCK, "2025-01-01", "2026-12-15", raw_only=False)
    assert counts["/api/dump/market-dumps/daily-k-10d/download-url"] == 1
    assert counts["/api/dump/market-dumps/daily-k/download-url"] == 1
    assert counts["/api/dump/market-dumps/adjustment-factors/download-url"] == 1

    # 15:35 CST (past 15:30 finalized cutoff): 10d & ca MUST refresh, full stays cached for the day
    clock[0] = datetime(2026, 12, 15, 15, 35, 0, tzinfo=CST)
    prov.fetch_history("SH600519", AssetType.STOCK, "2025-01-01", "2026-12-15", raw_only=False)
    assert counts["/api/dump/market-dumps/daily-k-10d/download-url"] == 2
    assert counts["/api/dump/market-dumps/adjustment-factors/download-url"] == 2
    assert counts["/api/dump/market-dumps/daily-k/download-url"] == 1

    # 16:30 CST (still post-close finalized): 10d, ca, full all hit finalized cache
    clock[0] = datetime(2026, 12, 15, 16, 30, 0, tzinfo=CST)
    prov.fetch_history("SH600519", AssetType.STOCK, "2025-01-01", "2026-12-15", raw_only=False)
    assert counts["/api/dump/market-dumps/daily-k-10d/download-url"] == 2
    assert counts["/api/dump/market-dumps/adjustment-factors/download-url"] == 2
    assert counts["/api/dump/market-dumps/daily-k/download-url"] == 1

    # Next day 09:05 CST: calendar rollover invalidates full, 10d, and ca
    clock[0] = datetime(2026, 12, 16, 9, 5, 0, tzinfo=CST)
    prov.fetch_history("SH600519", AssetType.STOCK, "2025-01-01", "2026-12-15", raw_only=False)
    assert counts["/api/dump/market-dumps/daily-k-10d/download-url"] == 3
    assert counts["/api/dump/market-dumps/adjustment-factors/download-url"] == 3
    assert counts["/api/dump/market-dumps/daily-k/download-url"] == 2


def test_market_data_finalized_lru_cache_and_revision_invalidation(tmp_path: Path, monkeypatch) -> None:
    db = QuantDB(tmp_path / "quant.db")
    cfg = AppConfig()
    svc = MarketDataService(db, cfg)

    bars = [
        DailyBar(
            code="SH600519",
            trade_date=f"2024-01-0{i}",
            raw_open=100.0 + i,
            raw_high=101.0 + i,
            raw_low=99.0 + i,
            raw_close=100.0 + i,
            adj_open=100.0 + i,
            adj_high=101.0 + i,
            adj_low=99.0 + i,
            adj_close=100.0 + i,
            adj_factor=1.0,
            volume=1000.0,
            amount=100000.0,
            source="test",
        )
        for i in range(2, 6)
    ]
    db.upsert_bars(bars)

    orig_get_bars_df = db.get_bars_df
    db_calls = [0]

    def spy_get_bars_df(*args, **kwargs):
        db_calls[0] += 1
        return orig_get_bars_df(*args, **kwargs)

    monkeypatch.setattr(db, "get_bars_df", spy_get_bars_df)

    # Strictly historical window hits finalized LRU on second read and isolates caller mutations
    df1 = svc.get_bars("SH600519", start_date="2024-01-02", end_date="2024-01-05")
    assert db_calls[0] == 1
    df1.loc[0, "raw_close"] = -999.0
    df2 = svc.get_bars("SH600519", start_date="2024-01-02", end_date="2024-01-05")
    assert db_calls[0] == 1
    assert float(df2.loc[0, "raw_close"]) == pytest.approx(102.0)

    # Writing new bar bumps bars revision -> cache invalidates automatically
    db.upsert_bars(
        [
            DailyBar(
                code="SH600519",
                trade_date="2024-01-06",
                raw_open=106.0,
                raw_high=107.0,
                raw_low=105.0,
                raw_close=106.0,
                adj_open=106.0,
                adj_high=107.0,
                adj_low=105.0,
                adj_close=106.0,
                adj_factor=1.0,
                volume=1000.0,
                amount=106000.0,
                source="test",
            )
        ]
    )
    svc.get_bars("SH600519", start_date="2024-01-02", end_date="2024-01-05")
    assert db_calls[0] == 2

    # Unbounded / today window bypasses finalized cache
    svc.get_bars("SH600519")
    svc.get_bars("SH600519")
    assert db_calls[0] == 4


# ---------------------------------------------------------------------------
# Phase 2: Query semantics pure functions, MarketDataService facade & etf_quant isolation
# ---------------------------------------------------------------------------


def test_query_semantics_validation_paused_and_fq_ref_date(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="互斥"):
        validate_window_args(start_date="2024-01-01", count=10)
    with pytest.raises(ValueError, match="正整数"):
        validate_window_args(count=0)
    with pytest.raises(ValueError, match="不能晚于"):
        validate_window_args(start_date="2024-02-01", end_date="2024-01-01")
    with pytest.raises(ValueError, match="互斥"):
        validate_fundamental_date_args(watch_date="2024-05-01", report_date="2024-03-31")
    assert validate_fundamental_date_args(watch_date="2024-05-01") == "watch_date"

    db = QuantDB(tmp_path / "quant.db")
    svc = MarketDataService(db, AppConfig())
    db.upsert_bars(
        [
            DailyBar(
                code="SH600000",
                trade_date="2024-01-02",
                raw_open=10.0,
                raw_high=10.5,
                raw_low=9.8,
                raw_close=10.0,
                adj_open=10.0,
                adj_high=10.5,
                adj_low=9.8,
                adj_close=10.0,
                adj_factor=1.0,
                volume=1000.0,
                amount=10000.0,
                is_suspended=False,
                source="test",
            ),
            DailyBar(
                code="SH600000",
                trade_date="2024-01-03",
                raw_open=10.0,
                raw_high=10.0,
                raw_low=10.0,
                raw_close=10.0,
                adj_open=10.0,
                adj_high=10.0,
                adj_low=10.0,
                adj_close=10.0,
                adj_factor=1.0,
                volume=0.0,
                amount=0.0,
                is_suspended=True,
                source="test",
            ),
            DailyBar(
                code="SH600000",
                trade_date="2024-01-04",
                raw_open=10.0,
                raw_high=10.2,
                raw_low=9.9,
                raw_close=10.0,
                adj_open=20.0,
                adj_high=20.4,
                adj_low=19.8,
                adj_close=20.0,
                adj_factor=2.0,
                volume=1500.0,
                amount=15000.0,
                is_suspended=False,
                source="test",
            ),
            DailyBar(
                code="SH600000",
                trade_date="2024-01-05",
                raw_open=11.0,
                raw_high=11.2,
                raw_low=10.8,
                raw_close=11.0,
                adj_open=22.0,
                adj_high=22.4,
                adj_low=21.6,
                adj_close=22.0,
                adj_factor=2.0,
                volume=1800.0,
                amount=19800.0,
                is_suspended=False,
                source="test",
            ),
        ]
    )

    # Strict causal truncation: as_of_date blocks 2024-01-05 even if end_date is later
    df_causal = svc.get_bars("SH600000", end_date="2024-01-10", as_of_date="2024-01-04")
    assert list(df_causal["trade_date"]) == ["2024-01-02", "2024-01-03", "2024-01-04"]

    # skip_paused + count returns 2 non-paused bars
    df_skip = svc.get_bars("SH600000", as_of_date="2024-01-04", count=2, skip_paused=True)
    assert list(df_skip["trade_date"]) == ["2024-01-02", "2024-01-04"]

    # fill_paused="nan" preserves date alignment and nulls paused row
    df_nan = svc.get_bars("SH600000", as_of_date="2024-01-04", fill_paused="nan")
    assert len(df_nan) == 3
    assert np.isnan(df_nan.loc[1, "raw_close"])

    # fq_ref_date view scales adj_close so benchmark day equals raw_close without mutating DB
    df_fq = svc.get_bars("SH600000", as_of_date="2024-01-04", fq_ref_date="2024-01-04")
    assert float(df_fq.loc[2, "adj_close"]) == pytest.approx(10.0)
    assert float(df_fq.loc[0, "adj_close"]) == pytest.approx(5.0)
    # Verify underlying DB remains untouched (backward-adjusted adj_close == 20.0)
    raw_db = db.get_bars_df("SH600000", start_date="2024-01-04", end_date="2024-01-04")
    assert float(raw_db.loc[0, "adj_close"]) == pytest.approx(20.0)

    # Verify etf_quant/data.py does NOT import astock_quant.data (strict isolation)
    etf_data_src = Path("src/etf_quant/data.py").read_text(encoding="utf-8")
    assert "astock_quant.data" not in etf_data_src


# ---------------------------------------------------------------------------
# Phase 3: Multi-process safe TradingCalendarService & pretrade_gate bisect
# ---------------------------------------------------------------------------


def test_trading_calendar_service_bisect_and_cross_connection_invalidation(tmp_path: Path) -> None:
    db_path = tmp_path / "quant.db"
    db = QuantDB(db_path)
    cal = TradingCalendarService(db)

    # Empty calendar fallback
    assert cal.is_trade_day("2026-01-05") is False
    assert cal.get_previous_trade_date("2026-01-05") is None
    assert cal.get_trade_days(count=5) == []

    db.upsert_trading_calendar(["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"])
    assert cal.is_trade_day("2026-01-06") is True
    assert cal.is_trade_day("2026-01-10") is False
    assert cal.get_previous_trade_date("2026-01-10", inclusive=True) == "2026-01-09"
    assert cal.get_previous_trade_date("2026-01-06", inclusive=False) == "2026-01-05"
    assert cal.get_next_trade_date("2026-01-06", inclusive=False) == "2026-01-07"
    assert cal.offset_trade_date("2026-01-05", 2) == "2026-01-07"
    assert cal.offset_trade_date("2026-01-08", -2) == "2026-01-06"
    assert cal.get_trade_days(end_date="2026-01-08", count=3) == ["2026-01-06", "2026-01-07", "2026-01-08"]

    with pytest.raises(ValueError, match="互斥"):
        cal.get_trade_days(start_date="2026-01-05", count=3)

    # Simulate external process writing directly to SQLite without calling cal.refresh()
    ext_conn = sqlite3.connect(str(db_path))
    ext_conn.execute(
        "INSERT INTO trading_calendar (trade_date, exchange, is_open) VALUES ('2026-01-12', 'SSE', 1)"
    )
    ext_conn.commit()
    ext_conn.close()

    assert cal.get_latest_trade_date() == "2026-01-12"
    assert cal.is_trade_day("2026-01-12") is True

    # Verify _preloaded_cal private hack was removed from MarketDataService.sync_symbol
    sig = inspect.signature(MarketDataService.sync_symbol)
    assert "_preloaded_cal" not in sig.parameters

    # Verify pretrade_gate uses calendar.offset_trade_date cleanly for unlock lookahead
    cfg = AppConfig()
    cfg.strategy.min_avg_daily_amount = 0.0
    cfg.strategy.min_listing_days = 0
    cfg.strategy.unlock_lookahead_trading_days = 2
    item = WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK)
    res = evaluate_pretrade_gate(
        item=item,
        bars_df=pd.DataFrame(),
        trade_date="2026-01-06",
        config=cfg,
        upcoming_unlocks=[
            RestrictedUnlockEvent(
                code="SH600519",
                unlock_date="2026-01-08",
                unlock_ratio_float=0.10,
                share_type="首发原股东限售股份",
            )
        ],
        calendar=cal,
    )
    assert res.can_buy is False
    assert "UPCOMING_UNLOCK_BLOCK" in res.triggered_rules


# ---------------------------------------------------------------------------
# Phase 4: PreOpenSnapshot, FastAPI X-Request-ID & X-Truncated headers
# ---------------------------------------------------------------------------


def test_preopen_snapshot_prevents_ex_div_false_kill_switch_and_blocks_suspended() -> None:
    cfg = AppConfig()
    cfg.strategy.min_avg_daily_amount = 0.0
    cfg.strategy.min_listing_days = 0
    item = WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10)

    # Day 1 raw_close=100, Day 2 ex-dividend drops raw_close to 80 (-20% > 12% guard) while corporate_actions not yet synced
    bars_df = pd.DataFrame(
        [
            {"trade_date": "2026-06-01", "raw_close": 100.0, "adj_close": 100.0, "adj_factor": 1.0, "amount": 5e8, "volume": 1e6, "raw_high": 101.0, "raw_low": 99.0},
            {"trade_date": "2026-06-02", "raw_close": 80.0, "adj_close": 100.0, "adj_factor": 1.25, "amount": 5e8, "volume": 1e6, "raw_high": 81.0, "raw_low": 79.0},
        ]
    )
    ex_quote = RealtimeQuote(
        code="SH600519",
        name="贵州茅台",
        trade_date="2026-06-02",
        quote_time="09:25:00",
        price=80.0,
        open=80.0,
        high=80.0,
        low=80.0,
        prev_close=80.0,
        volume=1000.0,
        amount=80000.0,
        limit_up=88.0,
        limit_down=72.0,
        is_suspended=False,
    )
    info = build_preopen_info(item, "2026-06-02", last_bar=bars_df.iloc[0], quote=ex_quote)
    assert info.is_ex_dividend is True
    assert info.adj_factor == pytest.approx(1.25)
    assert info.high_limit == pytest.approx(88.0)

    store = PreOpenSnapshotStore()
    store.put_batch("2026-06-02", [info])
    assert store.get("2026-06-02", "600519") is not None

    # Without preopen_info or ex_action -> triggers PRICE_ANOMALY_KILL_SWITCH
    res_no_preopen = evaluate_pretrade_gate(item, bars_df, "2026-06-02", cfg)
    assert "PRICE_ANOMALY_KILL_SWITCH" in res_no_preopen.triggered_rules

    # With preopen_info marking ex_dividend -> does NOT falsely trigger kill switch
    res_with_preopen = evaluate_pretrade_gate(item, bars_df, "2026-06-02", cfg, preopen_info=info)
    assert "PRICE_ANOMALY_KILL_SWITCH" not in res_with_preopen.triggered_rules
    assert res_with_preopen.can_buy is True

    # Suspended pre-open snapshot blocks immediately
    susp_quote = RealtimeQuote(
        code="SH600519",
        name="贵州茅台",
        trade_date="2026-06-02",
        quote_time="09:25:00",
        price=0.0,
        open=0.0,
        high=0.0,
        low=0.0,
        prev_close=100.0,
        volume=0.0,
        amount=0.0,
        limit_up=110.0,
        limit_down=90.0,
        is_suspended=True,
    )
    susp_info = build_preopen_info(item, "2026-06-02", last_bar=bars_df.iloc[0], quote=susp_quote)
    res_susp = evaluate_pretrade_gate(item, bars_df, "2026-06-02", cfg, preopen_info=susp_info)
    assert res_susp.can_buy is False
    assert "PREOPEN_SUSPENDED_BLOCK" in res_susp.triggered_rules


def test_web_server_request_id_and_truncation_headers(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "quant.db",
        ops_db_path=tmp_path / "ops.db",
        infra_config=AppConfig(),
        frontend_dist_dir=tmp_path / "no_dist",
    )
    client = TestClient(app)

    # Auto-generated X-Request-ID and explicit X-Truncated=false on empty jobs list
    r1 = client.get("/api/admin/jobs?limit=2")
    assert r1.status_code == 200
    assert r1.headers.get("X-Request-ID", "").startswith("req-")
    assert r1.headers.get("X-Truncated") == "false"

    # Client-supplied X-Request-ID is echoed back
    r2 = client.get("/api/admin/jobs?limit=2", headers={"X-Request-ID": "trace-custom-42"})
    assert r2.status_code == 200
    assert r2.headers.get("X-Request-ID") == "trace-custom-42"

    # Enqueue 2 jobs and request limit=2 -> X-Truncated=true
    q = app.state.job_queue
    q.enqueue(job_type="sync_market_data", payload={}, lock_class=JobLockClass.CPU_READONLY)
    q.enqueue(job_type="sync_market_data", payload={}, lock_class=JobLockClass.CPU_READONLY)
    r3 = client.get("/api/admin/jobs?limit=2")
    assert r3.status_code == 200
    assert len(r3.json()) == 2
    assert r3.headers.get("X-Truncated") == "true"
