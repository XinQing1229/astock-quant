from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from astock_quant.config import AppConfig, MarketConfig, load_config
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.providers import CompositeMarketProvider
from astock_quant.data.quality import audit_database_quality, validate_bars_on_ingest
from astock_quant.data.symbol import build_instrument_meta, calc_limit_prices
from astock_quant.models import (
    AssetType,
    CorporateAction,
    DailyBar,
    OrderSide,
    RealtimeQuote,
    WatchlistItem,
)
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION


def _make_bar(
    code: str,
    trade_date: str,
    raw_close: float,
    adj_factor: float = 1.0,
    volume: float = 10000.0,
    turnover_rate: float | None = 1.5,
    source: str = "tencent",
) -> DailyBar:
    return DailyBar(
        code=code,
        trade_date=trade_date,
        raw_open=raw_close * 0.99,
        raw_high=raw_close * 1.01,
        raw_low=raw_close * 0.98,
        raw_close=raw_close,
        adj_open=raw_close * 0.99 * adj_factor,
        adj_high=raw_close * 1.01 * adj_factor,
        adj_low=raw_close * 0.98 * adj_factor,
        adj_close=raw_close * adj_factor,
        adj_factor=adj_factor,
        volume=volume,
        amount=volume * 100.0 * raw_close,
        turnover_rate=turnover_rate,
        is_suspended=(volume <= 0.0),
        source=source,
    )


def _make_dates(start: date, count: int) -> list[str]:
    dates: list[str] = []
    cur = start
    while len(dates) < count:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return dates


def test_transaction_atomicity_on_trade_and_replace_bars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config()
    service = QuantService(config=cfg, db_path=tmp_path / "atomic.db")
    service.ledger.init_default_accounts()
    service.db.upsert_bars([_make_bar("SH600519", "2026-03-02", 1500.0)])

    # 1. Simulate crash inside insert_trade -> cash & positions must fully roll back
    orig_insert = service.db.insert_trade

    def boom_insert(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("simulated disk error")

    monkeypatch.setattr(service.db, "insert_trade", boom_insert)
    with pytest.raises(RuntimeError, match="simulated disk error"):
        service.record_trade(
            account="paper",
            trade_date="2026-03-02",
            code="600519",
            side=OrderSide.BUY,
            shares=100,
            price=1500.0,
        )
    monkeypatch.setattr(service.db, "insert_trade", orig_insert)

    assert service.db.get_account("paper")["cash"] == 200000.0
    assert service.db.get_position("paper", "SH600519") is None
    assert service.db.list_trades("paper") == []

    # 2. Simulate failure inside replace_bars -> existing bars must remain intact
    orig_upsert = service.db.upsert_bars

    def boom_upsert(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("upsert failure")

    monkeypatch.setattr(service.db, "upsert_bars", boom_upsert)
    with pytest.raises(RuntimeError, match="upsert failure"):
        service.db.replace_bars("SH600519", [_make_bar("SH600519", "2026-03-03", 1520.0)])
    monkeypatch.setattr(service.db, "upsert_bars", orig_upsert)

    bars_after = service.db.get_bars_df("SH600519")
    assert len(bars_after) == 1
    assert bars_after.iloc[0]["trade_date"] == "2026-03-02"


def test_manual_corporate_action_persists_and_marks_applied(tmp_path: Path) -> None:
    cfg = load_config()
    service = QuantService(config=cfg, db_path=tmp_path / "manual_ca.db")
    service.ledger.import_position(
        account="paper",
        code="600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        shares=100,
        avg_cost=100.0,
        entry_date="2026-02-01",
        set_cash=190000.0,
        peak_price=110.0,
    )

    updated = service.apply_manual_corporate_action(
        account="paper",
        code="600519",
        cash_dividend_per_share=5.0,
        bonus_shares_ratio=0.5,
        trade_date="2026-03-05",
    )
    assert updated is not None
    assert updated.total_shares == 150
    assert service.db.get_account("paper")["cash"] == pytest.approx(190500.0)

    stored_ca = service.db.list_corporate_actions(code="SH600519")
    assert len(stored_ca) == 1
    assert stored_ca[0].source == "manual"
    assert stored_ca[0].ex_date == "2026-03-05"
    assert ("SH600519", "2026-03-05") in service.db.list_applied_corporate_actions("paper")

    # Inferred or provider actions must NOT overwrite manual record
    saved = service.db.upsert_corporate_actions(
        [
            CorporateAction(
                code="SH600519",
                ex_date="2026-03-05",
                cash_dividend_per_share=1.0,
                bonus_shares_ratio=0.0,
                source="inferred",
            ),
            CorporateAction(
                code="SH600519",
                ex_date="2026-03-05",
                cash_dividend_per_share=2.0,
                bonus_shares_ratio=0.0,
                source="provider",
            ),
            CorporateAction(
                code="SH600519",
                ex_date="2026-03-06",
                cash_dividend_per_share=3.0,
                bonus_shares_ratio=0.0,
                source="provider",
            ),
        ],
        overwrite_manual=False,
    )
    assert saved == 1
    assert service.db.list_corporate_actions(code="SH600519")[0].cash_dividend_per_share == pytest.approx(5.0)

    # Inferred must NOT overwrite provider record either
    saved2 = service.db.upsert_corporate_actions(
        [
            CorporateAction(
                code="SH600519",
                ex_date="2026-03-06",
                cash_dividend_per_share=0.5,
                bonus_shares_ratio=0.0,
                source="inferred",
            )
        ],
        overwrite_manual=False,
    )
    assert saved2 == 0
    assert service.db.list_corporate_actions(code="SH600519")[1].source == "provider"


def test_schema_v1_to_v2_migration_preserves_data_and_drops_redundant_index(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE watchlist (
            code TEXT PRIMARY KEY, name TEXT NOT NULL, asset_type TEXT NOT NULL,
            limit_pct REAL NOT NULL DEFAULT 0.10, use_market_regime INTEGER NOT NULL DEFAULT 1,
            enabled INTEGER NOT NULL DEFAULT 1, notes TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
        );
        CREATE TABLE daily_bars (
            code TEXT NOT NULL, trade_date TEXT NOT NULL,
            raw_open REAL NOT NULL, raw_high REAL NOT NULL, raw_low REAL NOT NULL, raw_close REAL NOT NULL,
            adj_open REAL NOT NULL, adj_high REAL NOT NULL, adj_low REAL NOT NULL, adj_close REAL NOT NULL,
            adj_factor REAL NOT NULL DEFAULT 1.0, volume REAL NOT NULL DEFAULT 0.0,
            amount REAL NOT NULL DEFAULT 0.0, turnover_rate REAL, is_suspended INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (code, trade_date)
        );
        CREATE INDEX idx_daily_bars_code_date ON daily_bars (code, trade_date);
        CREATE TABLE accounts (
            account TEXT PRIMARY KEY, label TEXT NOT NULL, initial_capital REAL NOT NULL,
            cash REAL NOT NULL, fees_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE positions (
            account TEXT NOT NULL, code TEXT NOT NULL, name TEXT NOT NULL, asset_type TEXT NOT NULL,
            total_shares INTEGER NOT NULL, available_shares INTEGER NOT NULL, avg_cost REAL NOT NULL,
            entry_date TEXT NOT NULL, entry_atr REAL NOT NULL DEFAULT 0.0, peak_price REAL NOT NULL DEFAULT 0.0,
            last_trade_date TEXT NOT NULL DEFAULT '', PRIMARY KEY (account, code)
        );
        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, trade_date TEXT NOT NULL,
            code TEXT NOT NULL, name TEXT NOT NULL, asset_type TEXT NOT NULL, side TEXT NOT NULL,
            shares INTEGER NOT NULL, price REAL NOT NULL, gross_amount REAL NOT NULL,
            commission REAL NOT NULL, stamp_duty REAL NOT NULL, transfer_fee REAL NOT NULL,
            total_fee REAL NOT NULL, net_cash_flow REAL NOT NULL, note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE nav_history (
            account TEXT NOT NULL, trade_date TEXT NOT NULL, cash REAL NOT NULL,
            market_value REAL NOT NULL, total_equity REAL NOT NULL, daily_return REAL NOT NULL DEFAULT 0.0,
            PRIMARY KEY (account, trade_date)
        );
        CREATE TABLE daily_signals (
            account TEXT NOT NULL, trade_date TEXT NOT NULL, mode TEXT NOT NULL,
            payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY (account, trade_date, mode)
        );
        CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE corporate_actions (
            code TEXT NOT NULL, ex_date TEXT NOT NULL, cash_dividend_per_share REAL NOT NULL DEFAULT 0.0,
            bonus_shares_ratio REAL NOT NULL DEFAULT 0.0, source TEXT NOT NULL DEFAULT 'inferred',
            note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL, PRIMARY KEY (code, ex_date)
        );
        CREATE TABLE applied_corporate_actions (
            account TEXT NOT NULL, code TEXT NOT NULL, ex_date TEXT NOT NULL, applied_at TEXT NOT NULL,
            PRIMARY KEY (account, code, ex_date)
        );
        INSERT INTO daily_signals VALUES (
            'paper', '2026-03-10', 'review', '{"profile_name":"aggressive","ok":true}', '2026-03-10 16:00:00'
        );
        PRAGMA user_version = 1;
        """
    )
    conn.commit()
    conn.close()

    db = QuantDB(db_file)
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION

    with db._conn() as c2:
        idx_names = {
            r[0]
            for r in c2.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_daily_bars_code_date" not in idx_names
        assert "idx_daily_bars_date" in idx_names

        bar_cols = {r[1] for r in c2.execute("PRAGMA table_info(daily_bars)").fetchall()}
        assert {"source", "updated_at"}.issubset(bar_cols)

        tbl_names = {
            r[0]
            for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"trading_calendar", "instruments", "sync_state", "intraday_snapshots"}.issubset(tbl_names)

    migrated_sig = db.get_latest_signal_report("paper", mode="review", profile_name="aggressive")
    assert migrated_sig is not None
    assert migrated_sig["ok"] is True


def test_bars_revision_invalidates_cache_on_same_row_count_overwrite(tmp_path: Path) -> None:
    cfg = load_config()
    service = QuantService(config=cfg, db_path=tmp_path / "rev_cache.db")
    service.add_watchlist_symbol("510300", name="沪深300ETF", lookup_name=False)

    dates = _make_dates(date(2026, 1, 5), 75)
    service.db.upsert_bars([_make_bar("SH000300", dt, 3800.0 + i) for i, dt in enumerate(dates)])
    service.db.upsert_bars([_make_bar("SH510300", dt, 4.0 + i * 0.01, adj_factor=1.0) for i, dt in enumerate(dates)])

    rep_agg = service.generate_decision(account="paper", mode="review", profile_name="aggressive")
    rep_def = service.generate_decision(account="paper", mode="review", profile_name="defensive")

    # Both profiles coexist on the same trade_date without overwriting each other
    assert service.get_cached_decision("paper", mode="review", profile_name="aggressive") is not None
    assert service.get_cached_decision("paper", mode="review", profile_name="defensive") is not None
    assert rep_agg.profile_name == "aggressive"
    assert rep_def.profile_name == "defensive"

    rev_before = service.db.get_bars_revision()
    # Overwrite exact same row count and max trade_date with adjusted adj_factor
    service.db.upsert_bars([_make_bar("SH510300", dt, 4.0 + i * 0.01, adj_factor=1.25) for i, dt in enumerate(dates)])
    assert service.db.get_bars_revision() > rev_before
    assert service.get_cached_decision("paper", mode="review", profile_name="aggressive") is None


def test_calc_limit_prices_precision_by_asset_type() -> None:
    # Low-priced stock (< 10 RMB) MUST round to 2 decimals, not 3
    up_stk, down_stk = calc_limit_prices(5.12, 0.10, asset_type=AssetType.STOCK)
    assert up_stk == 5.63
    assert down_stk == 4.61

    # ETF MUST round to 3 decimals
    up_etf, down_etf = calc_limit_prices(5.12, 0.10, asset_type=AssetType.ETF)
    assert up_etf == 5.632
    assert down_etf == 4.608

    meta = build_instrument_meta("688981", name="中芯国际", asset_type=AssetType.STOCK)
    assert meta.board == "STAR"
    assert meta.price_tick == 0.01
    assert meta.limit_pct == 0.20


def test_provider_ttl_cooldown_stickiness_and_calendar_skip(tmp_path: Path) -> None:
    calls: list[str] = []

    class RateLimitedProv:
        name = "p1"

        def fetch_history(self, code: str, asset_type: AssetType, start_date: str, end_date: str) -> list[DailyBar]:
            calls.append("p1")
            raise RuntimeError("429 Too Many Requests")

    class HealthyProv:
        name = "p2"

        def fetch_history(self, code: str, asset_type: AssetType, start_date: str, end_date: str) -> list[DailyBar]:
            calls.append("p2")
            return [_make_bar(code, "2026-03-10", 100.0, source="p2")]

    comp = CompositeMarketProvider(
        config=MarketConfig(request_delay_sec=0.0, cooldown_ttl_sec=1),
        history_providers=[RateLimitedProv(), HealthyProv()],
        max_retries=1,
    )
    bars = comp.fetch_history("600519", AssetType.STOCK, "2026-03-01", "2026-03-10")
    assert len(bars) == 1
    assert comp.is_provider_cooled_down("p1") is True

    # Preferred source p2 puts p2 first
    calls.clear()
    comp.fetch_history("600519", AssetType.STOCK, "2026-03-01", "2026-03-10", preferred_source="p2")
    assert calls == ["p2"]

    # After TTL expires, p1 recovers automatically
    comp._cooled_down_providers["p1"] = time.monotonic() - 0.1
    assert comp.is_provider_cooled_down("p1") is False

    # Calendar-aware incremental sync skips redundant fetch when latest bar >= calendar latest
    db = QuantDB(tmp_path / "cal_skip.db")
    db.upsert_trading_calendar(["2026-03-09", "2026-03-10"])
    db.upsert_bars([_make_bar("SH600519", "2026-03-10", 100.0, source="p2")])
    calls.clear()
    svc = MarketDataService(db=db, config=AppConfig(market=MarketConfig(request_delay_sec=0.0)), provider=comp)
    assert svc.sync_symbol("SH600519", AssetType.STOCK, end_date="2026-03-10") == 0
    assert calls == []


def test_quality_gate_audit_backup_export_and_snapshots(tmp_path: Path) -> None:
    dirty = [
        _make_bar("SH600519", "bad-date", 10.0),
        _make_bar("SH600519", "2026-03-02", -5.0),
        DailyBar(
            code="SH600519",
            trade_date="2026-03-03",
            raw_open=10.0,
            raw_high=9.5,  # broken high < open
            raw_low=10.5,  # broken low > open
            raw_close=10.2,
            adj_open=10.0,
            adj_high=9.5,
            adj_low=10.5,
            adj_close=10.2,
            adj_factor=1.0,
            volume=5000.0,
            amount=0.0,
            turnover_rate=None,
            source="tencent",
        ),
    ]
    cleaned, ingest_issues = validate_bars_on_ingest(dirty, asset_type=AssetType.STOCK)
    assert len(cleaned) == 1
    assert cleaned[0].raw_high == 10.2
    assert cleaned[0].raw_low == 10.0
    cats = {i.category for i in ingest_issues}
    assert {"invalid_bars_dropped", "ohlc_repaired", "missing_turnover_rate"}.issubset(cats)

    db = QuantDB(tmp_path / "ops.db")
    db.upsert_bars([_make_bar("SH000300", "2026-03-03", 3800.0, turnover_rate=None)])
    db.upsert_bars([_make_bar("SH000300", "2026-03-04", 3810.0, turnover_rate=None)])
    db.upsert_bars(cleaned)

    report = audit_database_quality(db, benchmark_code="SH000300")
    assert report.total_bars == 3
    assert report.null_turnover_count == 3
    assert report.zero_amount_count == 1
    assert any(i.category == "stale_symbol" and i.code == "SH600519" for i in report.issues)

    # Intraday snapshot persistence
    mds = MarketDataService(db=db, config=AppConfig())
    written_snaps = mds.record_intraday_snapshots(
        {
            "SH510300": RealtimeQuote(
                code="SH510300",
                name="沪深300ETF",
                trade_date="2026-03-04",
                quote_time="14:40:00",
                price=4.02,
                open=4.00,
                high=4.03,
                low=3.99,
                prev_close=4.00,
                volume=100000.0,
                amount=40200000.0,
                limit_up=4.40,
                limit_down=3.60,
                source="tencent",
                iopv=4.01,
                premium_rate=0.002494,
            )
        }
    )
    assert written_snaps == 1
    snaps = db.list_intraday_snapshots(code="SH510300")
    assert len(snaps) == 1
    assert snaps[0].iopv == pytest.approx(4.01)

    # Rolling backup retention & online backup integrity
    bdir = tmp_path / "backups"
    b1 = db.create_rolling_backup(bdir, keep_count=2)
    b2 = db.create_rolling_backup(bdir, keep_count=2)
    b3 = db.create_rolling_backup(bdir, keep_count=2)
    kept = list(bdir.glob("quant_*.db"))
    assert len(kept) == 2
    assert b3.exists() and not b1.exists() and b2.exists()

    # Verify backed-up file is readable as a valid QuantDB
    restored = QuantDB(b3)
    assert restored.get_bars_version()[0] == 3

    # Parquet export
    exp = db.export_bars_to_parquet(tmp_path / "exports")
    exp_path = Path(exp["daily_bars"])
    assert exp_path.exists()
    loaded = pd.read_parquet(exp_path) if exp_path.suffix == ".parquet" else pd.read_csv(exp_path)
    assert len(loaded) == 3
