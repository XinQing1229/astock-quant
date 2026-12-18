"""Core integration tests for etf_rotation_adapter via QuantService.generate_decision."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import FeeConfig, load_config
from astock_quant.models import (
    AssetType,
    CorporateAction,
    DailyBar,
    OrderSide,
    RealtimeQuote,
    SignalAction,
)
from astock_quant.service import QuantService
from astock_quant.services.etf_rotation_adapter import (
    _map_zscore_to_display_score,
    _overlay_live_premiums_on_bundle,
    _slice_bundle_up_to,
)
from astock_quant.storage.db import QuantDB
from etf_quant.config import load_etf_config
from etf_quant.data import load_etf_data_from_sqlite

CN_TZ = timezone(timedelta(hours=8))


def _freeze_clock(
    monkeypatch: pytest.MonkeyPatch,
    date_str: str,
    time_str: str = "16:00:00",
) -> None:
    """Pin adapter clock helpers to a fixed CN timestamp."""
    monkeypatch.setattr(
        "astock_quant.services.etf_rotation_adapter.now_cn",
        lambda: datetime.fromisoformat(f"{date_str}T{time_str}+08:00"),
    )
    monkeypatch.setattr(
        "astock_quant.services.etf_rotation_adapter.today_cn_str",
        lambda: date_str,
    )


def _seed_etf_bars(
    db: QuantDB,
    *,
    n_days: int = 120,
    start_date: str = "2025-07-01",
    amount_overrides: dict[str, float] | None = None,
    drift_overrides: dict[str, float] | None = None,
    vol_overrides: dict[str, float] | None = None,
    extra_codes: list[str] | None = None,
) -> list[str]:
    """Seed realistic synthetic ETF bars into QuantDB and return sorted trading dates."""
    etf_cfg = load_etf_config()
    codes = list(dict.fromkeys([*etf_cfg.all_required_codes(), *(extra_codes or [])]))
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start_date, periods=n_days)]
    db.upsert_trading_calendar(dates)

    rng = np.random.default_rng(202604)
    base_prices = {
        "SH510880": 3.20,
        "SH513500": 2.40,
        "SH518880": 7.10,
        "SH510300": 4.00,
        "SZ159915": 2.30,
        "SH512100": 2.50,
        "SH588000": 1.35,
        "SH513100": 2.00,
        "SH513180": 0.55,
        "SH513010": 0.60,
    }
    drifts = {
        "SH510880": 0.0004,
        "SH513500": 0.0007,
        "SH518880": 0.0005,
        "SH510300": 0.0003,
        "SZ159915": 0.0014,
        "SH512100": 0.0009,
        "SH588000": 0.0018,
        "SH513100": 0.0012,
        "SH513180": -0.0005,
        "SH513010": -0.0004,
    }
    if drift_overrides:
        drifts.update(drift_overrides)

    vols = {
        "SH510880": 0.006,
        "SH513500": 0.011,
        "SH518880": 0.012,
        "SH510300": 0.010,
        "SZ159915": 0.015,
        "SH512100": 0.014,
        "SH588000": 0.016,
        "SH513100": 0.013,
        "SH513180": 0.018,
        "SH513010": 0.017,
    }
    if vol_overrides:
        vols.update(vol_overrides)

    bars: list[DailyBar] = []
    for code in codes:
        rets = drifts.get(code, 0.0003) + vols.get(code, 0.012) * rng.standard_normal(n_days)
        close_arr = base_prices.get(code, 2.0) * np.cumprod(1.0 + rets)
        open_arr = np.roll(close_arr, 1) * (1.0 + 0.0015 * rng.standard_normal(n_days))
        open_arr[0] = base_prices.get(code, 2.0)
        high_arr = np.maximum(open_arr, close_arr) * 1.006
        low_arr = np.minimum(open_arr, close_arr) * 0.994
        amt_val = (amount_overrides or {}).get(code, 5e8)
        for i, dt in enumerate(dates):
            o = round(float(open_arr[i]), 4)
            h = round(float(high_arr[i]), 4)
            l = round(float(low_arr[i]), 4)
            c = round(float(close_arr[i]), 4)
            bars.append(
                DailyBar(
                    code=code,
                    trade_date=dt,
                    raw_open=o,
                    raw_high=h,
                    raw_low=l,
                    raw_close=c,
                    adj_open=o,
                    adj_high=h,
                    adj_low=l,
                    adj_close=c,
                    adj_factor=1.0,
                    volume=round(amt_val / max(c, 0.01) / 100.0, 2),
                    amount=amt_val,
                    turnover_rate=2.0,
                    is_suspended=False,
                    source="synthetic",
                )
            )
    db.upsert_bars(bars)
    return dates


def _setup_etf_service(
    tmp_path: Path,
    *,
    auto_fill_mode: str = "manual",
    initial_capital: float = 200000.0,
) -> tuple[QuantDB, QuantService]:
    cfg = load_config()
    cfg.strategy.scoring_mode = "etf_rotation"
    db = QuantDB(tmp_path / "etf_adapter.db")
    fees = FeeConfig(
        etf_commission_rate=0.00025,
        etf_min_commission=5.0,
        etf_exempt_min5=False,
    )
    db.ensure_account(
        account="paper",
        label="ETF双引擎模拟盘",
        initial_capital=initial_capital,
        fees=fees,
        account_type="paper",
        strategy_key="etf_rotation",
        profile_name="aggressive",
        auto_fill_mode=auto_fill_mode,
    )
    svc = QuantService(config=cfg, db=db, strategy_key="etf_rotation")
    return db, svc


def _make_quote(
    code: str,
    *,
    trade_date: str,
    price: float,
    prev_close: float,
    bid1: float | None = None,
    ask1: float | None = None,
    premium_rate: float | None = None,
) -> RealtimeQuote:
    return RealtimeQuote(
        code=code,
        name=code,
        trade_date=trade_date,
        quote_time="14:40:00",
        price=price,
        open=prev_close,
        high=max(price, prev_close) * 1.01,
        low=min(price, prev_close) * 0.99,
        prev_close=prev_close,
        volume=100000.0,
        amount=price * 100000.0 * 100.0,
        limit_up=round(prev_close * 1.1, 3),
        limit_down=round(prev_close * 0.9, 3),
        source="synthetic_live",
        premium_rate=premium_rate,
        bid1_price=bid1,
        ask1_price=ask1,
        spread_bps=5.0 if (bid1 and ask1) else None,
    )


def test_manual_initial_build_preclose_and_review_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty manual account generates initial build orders, syncs confirmations, and persists review NAV."""
    db, svc = _setup_etf_service(tmp_path, auto_fill_mode="manual", initial_capital=200000.0)
    dates = _seed_etf_bars(db, n_days=120)
    last_date = dates[-1]

    # Fix clock after market close so completed_end_date == last_date
    _freeze_clock(monkeypatch, last_date, "15:30:00")

    etf_cfg = load_etf_config()
    bundle = load_etf_data_from_sqlite(db.db_path, codes=etf_cfg.all_required_codes(), start_date="2020-01-01")
    prefetched = {
        code: _make_quote(
            code,
            trade_date=last_date,
            price=float(bundle.raw_close.at[last_date, code]),
            prev_close=float(bundle.raw_close.at[dates[-2], code]),
            bid1=round(float(bundle.raw_close.at[last_date, code]) - 0.001, 3),
            ask1=round(float(bundle.raw_close.at[last_date, code]) + 0.001, 3),
        )
        for code in etf_cfg.all_required_codes()
    }

    report = svc.generate_decision(
        account="paper",
        mode="preclose",
        save_report=True,
        auto_sync=False,
        auto_sync_stale=False,
        prefetched_quotes=prefetched,
    )

    assert report.account == "paper"
    assert report.mode == "preclose"
    assert report.as_of_date == last_date
    assert report.is_rebalance_day is True
    assert len(report.orders) >= 3  # At least Core ETFs built on empty account
    assert all(o.side == OrderSide.BUY for o in report.orders)
    assert all(o.delta_shares > 0 and o.delta_shares % 100 == 0 for o in report.orders)
    assert all(o.limit_price_note == "ETF 盘口参考限价" for o in report.orders)
    assert all(o.suggested_limit_price == round(prefetched[o.code].ask1_price, 3) for o in report.orders)

    total_buy_cash = sum(o.est_gross_amount + o.est_fee for o in report.orders)
    assert total_buy_cash <= 200000.0

    # Signals sorted by (-score, code), cover Core + Satellite, and match filter_funnel
    assert len(report.signals) >= len(etf_cfg.core.active_codes()) + len(etf_cfg.satellite_pool_codes())
    assert all(s.scoring_mode == "etf_rotation" for s in report.signals)
    assert report.signals == sorted(report.signals, key=lambda s: (-s.score, s.code))
    assert report.filter_funnel["has_bars"] == len(report.signals)
    assert report.filter_funnel["actionable_orders"] == len(report.orders)
    assert any("首期建仓建议单" in n for n in report.notes)

    # Persistence: signal_report + preclose order confirmations written
    saved = db.get_latest_signal_report("paper", mode="preclose")
    assert saved is not None
    assert saved["as_of_date"] == last_date
    confs = db.list_order_confirmations("paper", last_date)
    assert len(confs) == len(report.orders)

    # Review mode with save_report=True records NAV snapshot & updates fingerprint
    rev_report = svc.generate_decision(
        account="paper",
        mode="review",
        save_report=True,
        update_nav=True,
        auto_sync=False,
        auto_sync_stale=False,
        reference_date=last_date,
    )
    assert rev_report.mode == "review"
    assert rev_report.as_of_date == last_date
    saved_rev = db.get_latest_signal_report("paper", mode="review")
    assert saved_rev is not None
    assert saved_rev["as_of_date"] == last_date
    nav_df = db.list_nav("paper")
    assert not nav_df.empty
    assert last_date in set(nav_df["trade_date"].astype(str))

    # Dry-run save_report=False does not overwrite signal report for an earlier date
    earlier_date = dates[-5]
    dry_report = svc.generate_decision(
        account="paper",
        mode="review",
        save_report=False,
        update_nav=False,
        auto_sync=False,
        auto_sync_stale=False,
        reference_date=earlier_date,
    )
    assert dry_report.as_of_date == earlier_date
    assert db.get_latest_signal_report("paper", mode="review")["as_of_date"] == last_date


def test_manual_rebalance_sell_first_buy_next_hold_day_and_ca_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify non-rebalance hold day, forced sell-first/buy-next rebalance, and authoritative CA filtering."""
    db, svc = _setup_etf_service(tmp_path, auto_fill_mode="manual", initial_capital=150000.0)
    dates = _seed_etf_bars(db, n_days=120, extra_codes=["SH510500"])

    # Pick a mid-week non-month-end date (Wednesday, not near month end)
    wed_date = next(
        d
        for d in reversed(dates[80:-2])
        if pd.Timestamp(d).weekday() == 2 and pd.Timestamp(d).day <= 20
    )
    _freeze_clock(monkeypatch, wed_date, "15:30:00")

    # Seed existing positions:
    # 1) SH510500 (not in strategy target -> must be sold to 0 on rebalance)
    # 2) SH510880 (overweight Core ETF -> partial trim on rebalance)
    buy_date = dates[70]
    svc.ledger.record_trade(
        account="paper",
        trade_date=buy_date,
        code="SH510500",
        name="中证500ETF",
        asset_type=AssetType.ETF,
        side=OrderSide.BUY,
        shares=25000,
        price=2.0,
    )
    svc.ledger.record_trade(
        account="paper",
        trade_date=buy_date,
        code="SH510880",
        name="红利ETF",
        asset_type=AssetType.ETF,
        side=OrderSide.BUY,
        shares=20000,
        price=3.2,
    )

    # Insert one authoritative CA ("provider") and one inferred CA ("inferred")
    db.upsert_corporate_actions(
        [
            CorporateAction(
                code="SH510880",
                ex_date=wed_date,
                cash_dividend_per_share=0.05,
                source="provider",
                note="分红",
            ),
            CorporateAction(
                code="SH510500",
                ex_date=wed_date,
                cash_dividend_per_share=0.02,
                source="inferred",
                note="推断分红应被过滤",
            ),
        ]
    )

    # 1. Non-rebalance observation day -> 0 orders, HOLD signals, only authoritative CA surfaced
    obs_report = svc.generate_decision(
        account="paper",
        mode="review",
        save_report=False,
        auto_sync=False,
        auto_sync_stale=False,
        reference_date=wed_date,
    )
    assert obs_report.is_rebalance_day is False
    assert obs_report.orders == []
    assert any("非调仓观察日" in n for n in obs_report.notes)
    sig_map = {s.code: s for s in obs_report.signals}
    assert sig_map["SH510500"].action == SignalAction.HOLD
    assert sig_map["SH510880"].action == SignalAction.HOLD
    assert len(obs_report.pending_corporate_actions) == 1
    assert obs_report.pending_corporate_actions[0].code == "SH510880"
    assert obs_report.pending_corporate_actions[0].source == "provider"

    # 2. Forced rebalance on same day with bid1/ask1 quotes -> SELL orders precede BUY orders
    etf_cfg = load_etf_config()
    all_codes = list(dict.fromkeys([*etf_cfg.all_required_codes(), "SH510500"]))
    bundle = load_etf_data_from_sqlite(db.db_path, codes=all_codes, start_date="2020-01-01", end_date=wed_date)
    quotes = {
        c: _make_quote(
            c,
            trade_date=wed_date,
            price=float(bundle.raw_close.at[wed_date, c]),
            prev_close=float(bundle.raw_close.iloc[-2][c]),
            bid1=round(float(bundle.raw_close.at[wed_date, c]) - 0.002, 3),
            ask1=round(float(bundle.raw_close.at[wed_date, c]) + 0.002, 3),
        )
        for c in all_codes
    }

    rebal_report = svc.generate_decision(
        account="paper",
        mode="preclose",
        save_report=False,
        auto_sync=False,
        auto_sync_stale=False,
        prefetched_quotes=quotes,
        reference_date=wed_date,
        force_rebalance=True,
    )
    assert rebal_report.is_rebalance_day is True
    assert any("强制重算调仓" in n for n in rebal_report.notes)

    sell_indices = [i for i, o in enumerate(rebal_report.orders) if o.side == OrderSide.SELL]
    buy_indices = [i for i, o in enumerate(rebal_report.orders) if o.side == OrderSide.BUY]
    assert sell_indices and buy_indices
    assert max(sell_indices) < min(buy_indices)  # Sell-first, buy-next invariant

    exit_order = next(o for o in rebal_report.orders if o.code == "SH510500")
    assert exit_order.side == OrderSide.SELL
    assert exit_order.target_shares == 0
    assert exit_order.delta_shares == -25000
    assert exit_order.suggested_limit_price == round(quotes["SH510500"].bid1_price, 3)
    assert "目标权重归零，清仓退出" in exit_order.reasons


def test_live_quotes_intraday_qdii_premium_overlay_and_active_rotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before 15:05, signal_date stays <= yesterday while live QDII premium > 8% triggers active rotation."""
    db, svc = _setup_etf_service(tmp_path, auto_fill_mode="manual", initial_capital=200000.0)
    dates = _seed_etf_bars(db, n_days=120)
    # Pick a Wednesday as "today" (intraday 14:40) so yesterday (Tuesday) is completed_end_date (non-Friday)
    today_idx = next(
        i
        for i in range(len(dates) - 2, 85, -1)
        if pd.Timestamp(dates[i]).weekday() == 2 and pd.Timestamp(dates[i]).day <= 20
    )
    today_str = dates[today_idx]
    yesterday_str = dates[today_idx - 1]
    # Remove dates after today_str so DB latest == today_str (simulating intraday partial bar)
    with db._conn() as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date > ?", (today_str,))

    # Hold QDII SH513500 (S&P500) so holding high-premium rotation (>8%) triggers even on non-rebal day
    svc.ledger.record_trade(
        account="paper",
        trade_date=dates[60],
        code="SH513500",
        name="标普500ETF",
        asset_type=AssetType.ETF,
        side=OrderSide.BUY,
        shares=20000,
        price=2.40,
    )

    # Intraday clock 14:40 (< 15:05) -> must slice signal bundle to <= completed_end_date (yesterday)
    _freeze_clock(monkeypatch, today_str, "14:40:00")
    # Suppress periodic CA network sync in this test
    db.set_meta("etf_ca_last_synced", today_str)

    etf_cfg = load_etf_config()
    bundle = load_etf_data_from_sqlite(db.db_path, codes=etf_cfg.all_required_codes(), start_date="2020-01-01")

    sync_called: list[str] = []
    snapshot_called: list[int] = []

    def fake_sync(items, **kwargs):
        sync_called.append(str(kwargs.get("end_date")))
        return SimpleNamespace(counts={it.code: 1 for it in items}, errors={})

    def fake_fetch_quotes(items):
        out: dict[str, RealtimeQuote] = {}
        for it in items:
            px = float(bundle.raw_close.at[yesterday_str, it.code]) * 1.01
            prev = float(bundle.raw_close.at[yesterday_str, it.code])
            out[it.code] = _make_quote(
                it.code,
                trade_date=today_str,
                price=round(px, 3),
                prev_close=round(prev, 3),
                bid1=round(px - 0.001, 3),
                ask1=round(px + 0.001, 3),
                premium_rate=0.095 if it.code == "SH513500" else 0.002,
            )
        return out

    def fake_record_snapshots(quotes, _extra):
        snapshot_called.append(len(quotes))

    monkeypatch.setattr(svc.market_data, "sync_market_data", fake_sync)
    monkeypatch.setattr(svc.market_data, "fetch_realtime_quotes", fake_fetch_quotes)
    monkeypatch.setattr(svc.market_data, "record_intraday_snapshots", fake_record_snapshots)

    report = svc.generate_decision(
        account="paper",
        mode="preclose",
        save_report=False,
        auto_sync=False,
        auto_sync_stale=True,
        prefetched_quotes=None,
        record_snapshots=True,
    )

    assert sync_called == [yesterday_str]
    assert snapshot_called and snapshot_called[0] >= len(etf_cfg.all_required_codes())
    # Zero lookahead: signal_date stayed at yesterday_str, while valuation as_of_date advanced to live today_str
    assert report.regime.trade_date == yesterday_str
    assert report.as_of_date == today_str
    # Active high-premium rotation triggered on non-rebal day
    assert report.is_rebalance_day is True
    assert any("主动高溢价轮换保护" in n for n in report.notes)
    assert any("QDII溢价保护" in n for n in report.notes)

    sp500_sig = next(s for s in report.signals if s.code == "SH513500")
    assert sp500_sig.etf_premium_rate == pytest.approx(0.095)
    assert any("QDII溢价" in w for w in sp500_sig.risk.warnings)
    sp500_sell = next((o for o in report.orders if o.code == "SH513500" and o.side == OrderSide.SELL), None)
    assert sp500_sell is not None


def test_incomplete_latest_cross_section_rolls_back_and_empty_db_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing latest bar for an active ETF rolls signal_date back to last complete cross-section; empty DB raises."""
    db, svc = _setup_etf_service(tmp_path, auto_fill_mode="manual")

    # 1. Empty DB raises ValueError from SQLite loader
    with pytest.raises(ValueError, match="No daily_bars found"):
        svc.generate_decision(
            account="paper",
            mode="review",
            save_report=False,
            auto_sync=False,
            auto_sync_stale=False,
        )

    # 2. Seed bars then delete latest day for one active Core ETF (SH518880)
    dates = _seed_etf_bars(db, n_days=100)
    latest_dt = dates[-1]
    prev_complete_dt = dates[-2]
    with db._conn() as conn:
        conn.execute(
            "DELETE FROM daily_bars WHERE code = ? AND trade_date = ?",
            ("SH518880", latest_dt),
        )

    _freeze_clock(monkeypatch, latest_dt)

    report = svc.generate_decision(
        account="paper",
        mode="review",
        save_report=False,
        auto_sync=False,
        auto_sync_stale=False,
    )

    assert report.regime.trade_date == prev_complete_dt
    assert report.as_of_date == prev_complete_dt
    assert any("数据完整性保护" in n and "SH518880" in n for n in report.notes)


def test_catchup_mode_integration_anchors_replays_and_reads_pending_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """next_open_catchup account anchors on day 90, replays gap on day 105, and formats catchup order notes."""
    db, svc = _setup_etf_service(tmp_path, auto_fill_mode="next_open_catchup", initial_capital=150000.0)
    all_dates = _seed_etf_bars(db, n_days=110)
    anchor_date = all_dates[89]
    later_date = all_dates[104]

    # Truncate DB to day 90 first
    with db._conn() as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date > ?", (anchor_date,))

    _freeze_clock(monkeypatch, anchor_date)

    # Step 1: Anchor on day 90 (empty account) -> queues pending_next_open, 0 executed trades yet
    rep0 = svc.generate_decision(
        account="paper",
        mode="review",
        save_report=True,
        auto_sync=False,
        auto_sync_stale=False,
    )
    assert rep0.is_rebalance_day is True
    assert len(rep0.orders) >= 3
    assert all("待下一交易日开盘自动执行" in o.limit_price_note for o in rep0.orders)
    assert rep0.pending_corporate_actions == []
    assert len(db.list_trades("paper")) == 0

    # Step 2: Dry-run (save_report=False) reads existing pending plan via get_catchup_pending_plan
    rep_dry = svc.generate_decision(
        account="paper",
        mode="review",
        save_report=False,
        auto_sync=False,
        auto_sync_stale=False,
    )
    assert rep_dry.is_rebalance_day is True
    assert len(rep_dry.orders) == len(rep0.orders)

    # Step 3: Re-seed full 110 days and advance clock to day 105 -> replays 15 days and fills trades!
    _seed_etf_bars(db, n_days=110)
    with db._conn() as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date > ?", (later_date,))
    _freeze_clock(monkeypatch, later_date)

    rep1 = svc.generate_decision(
        account="paper",
        mode="review",
        save_report=True,
        auto_sync=False,
        auto_sync_stale=False,
    )
    assert len(db.list_trades("paper")) >= 3
    assert any("本次自动追平" in n for n in rep1.notes)


def test_satellite_block_reasons_periodic_ca_sync_and_helper_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Satellite block reasons (downtrend/low ADV), 7-day CA sync gating, and adapter helpers."""
    # Helper unit checks: _map_zscore_to_display_score bounds & caps
    assert _map_zscore_to_display_score(3.0, trend_ok=True, entry_ok=True) == 98.0
    assert _map_zscore_to_display_score(3.0, trend_ok=False, entry_ok=False) == 54.0
    assert _map_zscore_to_display_score(3.0, trend_ok=True, entry_ok=False) == 64.0
    assert _map_zscore_to_display_score(-5.0, trend_ok=True, entry_ok=True) == 40.0

    db, svc = _setup_etf_service(tmp_path, auto_fill_mode="manual", initial_capital=100000.0)
    dates = _seed_etf_bars(
        db,
        n_days=120,
        # Force SH513180 strongly downward (not trend_ok) and SH512100 illiquid (not entry_ok)
        drift_overrides={"SH513180": -0.006, "SH512100": 0.003},
        amount_overrides={"SH512100": 2e7},  # 0.2亿 < 1.0亿 min_adv20_live
    )
    last_date = dates[-1]
    _freeze_clock(monkeypatch, last_date)

    ca_sync_calls: list[list[str]] = []

    def fake_ca_sync(_db, codes):
        ca_sync_calls.append(list(codes))
        return 0

    monkeypatch.setattr(
        "astock_quant.data.corporate_actions.sync_etf_corporate_actions_to_db",
        fake_ca_sync,
    )
    # Also verify graceful fallback when sync_market_data / fetch_realtime_quotes raise
    monkeypatch.setattr(
        svc.market_data,
        "sync_market_data",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("network down")),
    )
    monkeypatch.setattr(
        svc.market_data,
        "fetch_realtime_quotes",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("quote down")),
    )

    # First run: etf_ca_last_synced missing -> triggers periodic CA sync & survives network errors
    rep = svc.generate_decision(
        account="paper",
        mode="preclose",
        save_report=False,
        auto_sync=True,
        auto_sync_stale=True,
    )
    assert len(ca_sync_calls) == 1
    assert db.get_meta("etf_ca_last_synced") == last_date

    # Second run same day: < 7 days -> skips periodic CA sync
    svc.generate_decision(
        account="paper",
        mode="preclose",
        save_report=False,
        auto_sync=False,
        auto_sync_stale=True,
    )
    assert len(ca_sync_calls) == 1

    sig_map = {s.code: s for s in rep.signals}
    # Downtrend satellite ETF blocked & score capped <= 54
    down_sig = sig_map["SH513180"]
    assert down_sig.risk.pretrade_blocked is True
    assert down_sig.score <= 54.0
    assert any("动量斜率" in r or "MA20" in r for r in down_sig.risk.block_reasons)

    # Low-ADV satellite ETF blocked with liquidity reason
    low_adv_sig = sig_map["SH512100"]
    assert low_adv_sig.risk.pretrade_blocked is True
    assert any("20日均额" in r for r in low_adv_sig.risk.block_reasons)

    # Direct helper checks: _slice_bundle_up_to no-op and _overlay_live_premiums_on_bundle empty quotes
    etf_cfg = load_etf_config()
    bundle = load_etf_data_from_sqlite(db.db_path, codes=etf_cfg.all_required_codes(), start_date="2020-01-01")
    assert _slice_bundle_up_to(bundle, last_date) is bundle
    unchanged, live_dt = _overlay_live_premiums_on_bundle(bundle, {}, last_date)
    assert unchanged is bundle and live_dt is None


def test_etf_diagnostics_and_hard_stops_omit_stock_triggers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ETF diagnostics must return ETF factor scores and never populate stock stop-loss or trigger prices."""
    db, svc = _setup_etf_service(tmp_path, auto_fill_mode="manual", initial_capital=100000.0)
    dates = _seed_etf_bars(db, n_days=120)
    last_date = dates[-1]
    _freeze_clock(monkeypatch, last_date)

    svc.ledger.record_trade(
        account="paper",
        trade_date=dates[80],
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        side=OrderSide.BUY,
        shares=5000,
        price=1.0,
    )
    pos_list = svc.db.list_positions("paper")
    assert svc.compute_positions_hard_stops(pos_list) == {}

    df, sig, pos = svc.diagnose_symbol("SH510300", account="paper")
    assert not df.empty
    assert pos is not None and pos.code == "SH510300"
    assert sig is not None
    assert sig.scoring_mode == "etf_rotation"
    assert sig.risk.hard_stop_price is None
    assert sig.risk.trailing_stop_price is None
    assert sig.next_buy_trigger_price is None
    assert sig.next_sell_trigger_price is None
    assert any(
        k in sig.breakdown.component_scores
        for k in ("core_inv_var", "momentum_slope_r2", "volume_price", "vol_brake")
    )
