from __future__ import annotations

import importlib
import plistlib
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest
from typer.testing import CliRunner

from astock_quant.cli.app import app as cli_app
from astock_quant.config import AppConfig, MarketConfig, NotifyConfig, load_config
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.providers import (
    CompositeMarketProvider,
    parse_sina_quote_line,
    parse_tencent_quote_line,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    CorporateAction,
    DailyBar,
    DecisionReport,
    FactorBreakdown,
    MarketRegime,
    OrderPlan,
    OrderSide,
    Position,
    RealtimeQuote,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.notify.webhook import (
    format_decision_markdown,
    format_dual_decision_markdown,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.portfolio.conditional_orders import build_conditional_orders
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.core.limit_price import (
    compute_suggested_limit_price,
    is_closing_call_auction_window,
)
from astock_quant.strategy.risk import evaluate_risk


def _biz_dates(start: date, count: int) -> list[str]:
    dates: list[str] = []
    cur = start
    while len(dates) < count:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return dates


def _make_bar(
    code: str,
    trade_date: str,
    raw_close: float,
    adj_factor: float = 1.0,
    volume: float = 20000.0,
    amount: float | None = None,
    source: str = "fake",
) -> DailyBar:
    eff_amt = amount if amount is not None else volume * 100.0 * raw_close
    return DailyBar(
        code=code,
        trade_date=trade_date,
        raw_open=raw_close * 0.995,
        raw_high=raw_close * 1.01,
        raw_low=raw_close * 0.99,
        raw_close=raw_close,
        adj_open=raw_close * 0.995 * adj_factor,
        adj_high=raw_close * 1.01 * adj_factor,
        adj_low=raw_close * 0.99 * adj_factor,
        adj_close=raw_close * adj_factor,
        adj_factor=adj_factor,
        volume=volume,
        amount=eff_amt,
        turnover_rate=1.5,
        is_suspended=False,
        source=source,
    )


def _seed_uptrend_service(
    tmp_path: Path,
    *,
    db_name: str = "p0.db",
    bars_count: int = 80,
    start_day: date = date(2026, 1, 5),
    extra_future_days: int = 10,
) -> tuple[QuantService, list[str], list[str]]:
    cfg = load_config()
    cfg.database.path = str(tmp_path / db_name)
    cfg.database.auto_backup_enabled = False
    cfg.strategy.enable_pretrade_gate = False
    svc = QuantService(cfg)
    svc.init_workspace(seed_watchlist=False)

    all_dates = _biz_dates(start_day, bars_count + extra_future_days)
    hist_dates = all_dates[:bars_count]
    svc.db.upsert_trading_calendar(all_dates)

    bench_bars = [_make_bar("SH000300", dt, 3500.0 * (1.001 ** i)) for i, dt in enumerate(hist_dates)]
    growth_bars = [_make_bar("SZ399006", dt, 2100.0 * (1.001 ** i)) for i, dt in enumerate(hist_dates)]
    small_bars = [_make_bar("SH000852", dt, 5800.0 * (1.001 ** i)) for i, dt in enumerate(hist_dates)]
    svc.db.upsert_bars(bench_bars)
    svc.db.upsert_bars(growth_bars)
    svc.db.upsert_bars(small_bars)
    return svc, hist_dates, all_dates


# ============================================================
# [P0-1] Online Trading Calendar, Freshness Check & Auto-Repair
# ============================================================


def test_p0_1_online_trading_calendar_ensure_and_offline_fallback(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "cal.db")
    db.upsert_bars([_make_bar("SH000300", "2026-03-02", 3800.0)])
    cal_calls: list[str] = []

    class OnlineCalProvider:
        def fetch_trading_calendar(self, start_date: str | None = None, end_date: str | None = None) -> list[str]:
            cal_calls.append("online")
            return ["2026-03-02", "2026-03-03", "2026-12-29", "2026-12-30"]

        def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
            return {}

    cfg = load_config()
    mds = MarketDataService(db=db, config=cfg, provider=OnlineCalProvider())  # type: ignore[arg-type]

    ok, warns = mds.ensure_trading_calendar(target_year=2026, reference_date="2026-03-03")
    assert ok is True
    assert warns == []
    assert db.get_latest_trading_date() == "2026-12-30"
    assert cal_calls == ["online"]

    # Subsequent call when year-end is already covered should NOT hit network again
    ok2, warns2 = mds.ensure_trading_calendar(target_year=2026, reference_date="2026-03-03")
    assert ok2 is True
    assert warns2 == []
    assert cal_calls == ["online"]

    # Offline fallback when online provider raises
    db2 = QuantDB(tmp_path / "cal_fail.db")
    db2.upsert_bars([_make_bar("SH000300", "2026-03-02", 3800.0)])

    class BrokenCalProvider:
        def fetch_trading_calendar(self, start_date: str | None = None, end_date: str | None = None) -> list[str]:
            raise RuntimeError("network timeout")

    mds_fail = MarketDataService(db=db2, config=cfg, provider=BrokenCalProvider())  # type: ignore[arg-type]
    ok_fail, warns_fail = mds_fail.ensure_trading_calendar(target_year=2026, reference_date="2026-03-03")
    assert ok_fail is False
    assert any("在线交易日历拉取失败" in w for w in warns_fail)
    assert db2.get_latest_trading_date() == "2026-03-02"


def test_p0_1_preclose_freshness_auto_repair_and_block_on_failure(tmp_path: Path) -> None:
    svc, hist_dates, all_dates = _seed_uptrend_service(tmp_path, db_name="fresh.db")
    # Ensure calendar covers year-end so ensure_trading_calendar stays offline
    svc.db.upsert_trading_calendar([*all_dates, "2026-12-31"])
    svc.add_watchlist_symbol("600519", name="贵州茅台", lookup_name=False)

    # Stock misses the last historical bar (prev_trade_date = hist_dates[-1]), only up to hist_dates[-2]
    stock_bars = [_make_bar("SH600519", dt, 100.0 * (1.003 ** i)) for i, dt in enumerate(hist_dates[:-1])]
    svc.db.upsert_bars(stock_bars)

    target_today = all_dates[len(hist_dates)]  # next open trading day after hist_dates[-1]
    prev_td = hist_dates[-1]
    assert svc.db.get_prev_trading_date(target_today) == prev_td

    class RepairProvider:
        def __init__(self, should_fail: bool = False) -> None:
            self.should_fail = should_fail
            self.history_calls: list[str] = []

        def fetch_trading_calendar(self, start_date: str | None = None, end_date: str | None = None) -> list[str]:
            return [*all_dates, "2026-12-31"]

        def fetch_history(
            self, code: str, asset_type: AssetType, start_date: str, end_date: str, preferred_source: str | None = None
        ) -> list[DailyBar]:
            self.history_calls.append(code)
            if self.should_fail:
                raise RuntimeError("history source down")
            last_px = 100.0 * (1.003 ** (len(hist_dates) - 1))
            return [_make_bar(code, prev_td, last_px)]

        def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
            out: dict[str, RealtimeQuote] = {}
            for it in items:
                px = 3900.0 if it.asset_type == AssetType.INDEX else 135.0
                out[it.code] = RealtimeQuote(
                    code=it.code,
                    name=it.name,
                    trade_date=target_today,
                    quote_time="14:40:00",
                    price=px,
                    open=px * 0.99,
                    high=px * 1.01,
                    low=px * 0.98,
                    prev_close=px * 0.99,
                    volume=50000.0,
                    amount=50000.0 * 100.0 * px,
                    limit_up=px * 1.10,
                    limit_down=px * 0.90,
                    bid1_price=px - 0.01,
                    bid1_vol=120.0,
                    ask1_price=px + 0.01,
                    ask1_vol=80.0,
                    spread_bps=1.48,
                    source="mock",
                )
            return out

    # Case A: Auto-repair succeeds -> SH600519 updated to prev_td and today's quote stitched cleanly
    svc.market_data.provider = RepairProvider(should_fail=False)  # type: ignore[assignment]
    rep_ok = svc.generate_decision(account="paper", mode="preclose", save_report=False, update_nav=False)
    assert any("历史日线缺口自动补拉成功" in n for n in rep_ok.notes)
    assert rep_ok.as_of_date == target_today
    assert svc.db.get_latest_bar_date("SH600519") == prev_td

    # Case B: Auto-repair fails -> SH600519 stays stale, stitching & buy blocked with explicit warning
    svc2, hist_dates2, all_dates2 = _seed_uptrend_service(tmp_path, db_name="fresh_fail.db")
    svc2.db.upsert_trading_calendar([*all_dates2, "2026-12-31"])
    svc2.add_watchlist_symbol("600519", name="贵州茅台", lookup_name=False)
    svc2.db.upsert_bars([_make_bar("SH600519", dt, 100.0 * (1.003 ** i)) for i, dt in enumerate(hist_dates2[:-1])])
    svc2.market_data.provider = RepairProvider(should_fail=True)  # type: ignore[assignment]

    rep_blocked = svc2.generate_decision(account="paper", mode="preclose", save_report=False, update_nav=False)
    assert any("历史日线缺口拦截" in n for n in rep_blocked.notes)
    sig_600519 = next(s for s in rep_blocked.signals if s.code == "SH600519")
    assert sig_600519.trade_date == hist_dates2[-2]  # today's quote was NOT stitched onto stale bar!
    assert sig_600519.risk.can_buy_today is False
    assert any("历史日线缺口" in r for r in sig_600519.risk.block_reasons)


def test_p0_1_review_auto_sync_aligns_close_before_nav(tmp_path: Path) -> None:
    svc, hist_dates, all_dates = _seed_uptrend_service(tmp_path, db_name="review_sync.db")
    svc.db.upsert_trading_calendar([*all_dates, "2026-12-31"])
    svc.add_watchlist_symbol("600519", name="贵州茅台", lookup_name=False)
    svc.db.upsert_bars([_make_bar("SH600519", dt, 100.0 * (1.002 ** i)) for i, dt in enumerate(hist_dates)])

    target_close = all_dates[len(hist_dates)]

    class CloseSyncProvider:
        def fetch_trading_calendar(self, start_date: str | None = None, end_date: str | None = None) -> list[str]:
            return [*all_dates, "2026-12-31"]

        def fetch_history(
            self, code: str, asset_type: AssetType, start_date: str, end_date: str, preferred_source: str | None = None
        ) -> list[DailyBar]:
            px = 3850.0 if asset_type == AssetType.INDEX else 125.0
            return [_make_bar(code, target_close, px)]

    svc.market_data.provider = CloseSyncProvider()  # type: ignore[assignment]
    rep = svc.generate_decision(
        account="paper",
        mode="review",
        save_report=True,
        update_nav=True,
        auto_sync=True,
        reference_date=target_close,
    )
    assert rep.as_of_date == target_close
    nav_df = svc.db.list_nav("paper")
    assert target_close in nav_df["trade_date"].tolist()


# ============================================================
# [P0-2] L1 Orderbook Parsing, Unit Consistency & Suggested Limits
# ============================================================


def test_p0_2_tencent_and_sina_orderbook_parsing_unit_consistency() -> None:
    item = WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, limit_pct=0.10)

    # Tencent: bid1..5 [9..18], ask1..5 [19..28], volumes already in lots (手)
    tc_fields = [""] * 50
    tc_fields[0] = "51"
    tc_fields[1] = "比亚迪"
    tc_fields[2] = "002594"
    tc_fields[3] = "250.00"
    tc_fields[4] = "248.00"
    tc_fields[5] = "249.00"
    tc_fields[6] = "50000"
    tc_fields[9], tc_fields[10] = "249.95", "12"
    tc_fields[11], tc_fields[12] = "249.90", "25"
    tc_fields[19], tc_fields[20] = "250.05", "18"
    tc_fields[21], tc_fields[22] = "250.10", "30"
    tc_fields[30] = "20260314144000"
    tc_fields[33] = "252.00"
    tc_fields[34] = "247.50"
    tc_fields[37] = "125000"
    tc_fields[47] = "272.80"
    tc_fields[48] = "223.20"
    q_tc = parse_tencent_quote_line(f'v_sz002594="{"~".join(tc_fields)}";', item=item)

    # Sina: bid1..5 [10(shares),11(price)]..[18,19], ask1..5 [20(shares),21(price)]..[28,29]
    sina_parts = ["0"] * 33
    sina_parts[0] = "比亚迪"
    sina_parts[1] = "249.00"
    sina_parts[2] = "248.00"
    sina_parts[3] = "250.00"
    sina_parts[4] = "252.00"
    sina_parts[5] = "247.50"
    sina_parts[8] = "5000000"
    sina_parts[9] = "1250000000"
    sina_parts[10], sina_parts[11] = "1200", "249.95"  # 1200 shares == 12 lots
    sina_parts[12], sina_parts[13] = "2500", "249.90"  # 2500 shares == 25 lots
    sina_parts[20], sina_parts[21] = "1800", "250.05"  # 1800 shares == 18 lots
    sina_parts[22], sina_parts[23] = "3000", "250.10"  # 3000 shares == 30 lots
    sina_parts[30] = "2026-03-14"
    sina_parts[31] = "14:40:00"
    q_sina = parse_sina_quote_line(f'var hq_str_sz002594="{",".join(sina_parts)}";', item=item)

    assert q_tc is not None and q_sina is not None
    assert q_tc.bid1_price == pytest.approx(q_sina.bid1_price)
    assert q_tc.bid1_vol == pytest.approx(q_sina.bid1_vol) == pytest.approx(12.0)
    assert q_tc.ask1_price == pytest.approx(q_sina.ask1_price)
    assert q_tc.ask1_vol == pytest.approx(q_sina.ask1_vol) == pytest.approx(18.0)
    assert q_tc.bids[:2] == q_sina.bids[:2]
    assert q_tc.asks[:2] == q_sina.asks[:2]
    assert q_tc.spread_bps == pytest.approx(q_sina.spread_bps)
    assert q_tc.spread_bps == pytest.approx(4.0, abs=0.05)


def test_p0_2_suggested_limits_wide_spread_sealed_and_sz_closing_auction() -> None:
    etf_item = WatchlistItem(code="SH510300", name="沪深300ETF", asset_type=AssetType.ETF, limit_pct=0.10)

    # 1. Normal 14:40 preclose window: BUY -> min(ask1 + 1 tick, limit_up); SELL -> max(bid1 - 1 tick, limit_down)
    q_norm = RealtimeQuote(
        code="SH510300",
        name="沪深300ETF",
        trade_date="2026-03-14",
        quote_time="14:40:00",
        price=4.000,
        open=3.980,
        high=4.020,
        low=3.970,
        prev_close=3.960,
        volume=100000.0,
        amount=40000000.0,
        limit_up=4.356,
        limit_down=3.564,
        bid1_price=3.999,
        bid1_vol=500.0,
        ask1_price=4.001,
        ask1_vol=400.0,
        spread_bps=5.0,
    )
    buy_lim, buy_note, buy_warns = compute_suggested_limit_price(
        OrderSide.BUY, q_norm, 4.000, AssetType.ETF, ticks_buffer=1, max_spread_bps=30.0
    )
    sell_lim, sell_note, sell_warns = compute_suggested_limit_price(
        OrderSide.SELL, q_norm, 4.000, AssetType.ETF, ticks_buffer=1, max_spread_bps=30.0
    )
    assert buy_lim == pytest.approx(4.002)
    assert "卖一 4.001+1tick" in buy_note
    assert buy_warns == []
    assert sell_lim == pytest.approx(3.998)
    assert "买一 3.999-1tick" in sell_note
    assert sell_warns == []

    # 2. Wide spread (> 30 bps) warning
    q_wide = q_norm.model_copy(update={"bid1_price": 3.980, "ask1_price": 4.020, "spread_bps": 100.0})
    _, _, wide_warns = compute_suggested_limit_price(
        OrderSide.BUY, q_wide, 4.000, AssetType.ETF, ticks_buffer=1, max_spread_bps=30.0
    )
    assert any("点差偏宽" in w for w in wide_warns)

    # 3. Limit-up sealed (bid1 at limit_up, ask1 absent) & Limit-down sealed
    tc_sealed_up = [""] * 50
    tc_sealed_up[0], tc_sealed_up[1], tc_sealed_up[2] = "1", "沪深300ETF", "510300"
    tc_sealed_up[3], tc_sealed_up[4], tc_sealed_up[5], tc_sealed_up[6] = "4.356", "3.960", "4.100", "50000"
    tc_sealed_up[9], tc_sealed_up[10] = "4.356", "9000"
    tc_sealed_up[19], tc_sealed_up[20] = "0.000", "0"
    tc_sealed_up[30], tc_sealed_up[47], tc_sealed_up[48] = "20260314144000", "4.356", "3.564"
    q_sealed_up = parse_tencent_quote_line(f'v_sh510300="{"~".join(tc_sealed_up)}";', item=etf_item)
    assert q_sealed_up is not None and q_sealed_up.is_limit_up_sealed is True

    latest_row = pd.Series({"raw_close": 4.356, "raw_high": 4.356, "raw_low": 4.10, "volume": 50000.0, "trade_date": "2026-03-14"})
    ev_up = evaluate_risk(etf_item, latest_row, None, None, load_config().active_risk_profile, atr_raw=0.05, quote=q_sealed_up)
    assert ev_up.can_buy_today is False
    assert any("涨停买一封死" in r for r in ev_up.block_reasons)

    # Limit-down sealed
    q_sealed_down = q_norm.model_copy(
        update={
            "price": 3.564,
            "bid1_price": None,
            "bid1_vol": None,
            "ask1_price": 3.564,
            "ask1_vol": 8000.0,
            "is_limit_down_sealed": True,
        }
    )
    pos_held = Position(
        account="paper",
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        total_shares=1000,
        available_shares=1000,
        avg_cost=4.0,
        entry_date="2026-03-01",
    )
    ev_down = evaluate_risk(etf_item, latest_row, None, pos_held, load_config().active_risk_profile, atr_raw=0.05, quote=q_sealed_down)
    assert ev_down.can_sell_today is False
    assert any("跌停卖一封死" in r for r in ev_down.block_reasons)

    # 4. 14:57-15:00 SZ closing call auction -> fallback to latest trade price & warn
    assert is_closing_call_auction_window("SZ002594", "14:57:30", 250.0, 250.1) is True
    assert is_closing_call_auction_window("SH600519", "14:57:30", 1680.0, 1680.5) is False
    assert is_closing_call_auction_window("SH600519", "14:57:30", None, None) is True

    q_sz_ca = RealtimeQuote(
        code="SZ002594",
        name="比亚迪",
        trade_date="2026-03-14",
        quote_time="14:58:05",
        price=250.00,
        open=248.00,
        high=252.00,
        low=247.00,
        prev_close=248.00,
        volume=60000.0,
        amount=150000000.0,
        limit_up=272.80,
        limit_down=223.20,
        bid1_price=None,
        ask1_price=None,
    )
    ca_lim, ca_note, ca_warns = compute_suggested_limit_price(
        OrderSide.BUY, q_sz_ca, 250.00, AssetType.STOCK
    )
    assert ca_lim == pytest.approx(250.00)
    assert "集合竞价" in ca_note
    assert any("集合竞价" in w for w in ca_warns)


# ============================================================
# [P0-3] Preclose/Review Templates, Dual Snapshot Reuse & Confirm
# ============================================================


def test_p0_3_templates_500_watchlist_collapse_and_dual_single_fetch(tmp_path: Path) -> None:
    svc, hist_dates, all_dates = _seed_uptrend_service(tmp_path, db_name="dual.db")
    svc.db.upsert_trading_calendar([*all_dates, "2026-12-31"])
    svc.add_watchlist_symbol("600519", name="贵州茅台", lookup_name=False)
    svc.db.upsert_bars([_make_bar("SH600519", dt, 100.0 * (1.005 ** i)) for i, dt in enumerate(hist_dates)])
    svc.create_paper_account(account="paper_alt", label="模拟盘2", initial_capital=100000.0)
    svc.record_trade("paper", hist_dates[60], "SH600519", OrderSide.BUY, 200, 110.0)
    svc.record_trade("paper_alt", hist_dates[60], "SH600519", OrderSide.BUY, 100, 110.0)

    target_today = all_dates[len(hist_dates)]
    quote_calls = 0

    class CountingRealtimeProvider:
        def fetch_trading_calendar(self, start_date: str | None = None, end_date: str | None = None) -> list[str]:
            return [*all_dates, "2026-12-31"]

        def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
            nonlocal quote_calls
            quote_calls += 1
            out: dict[str, RealtimeQuote] = {}
            for it in items:
                px = 3900.0 if it.asset_type == AssetType.INDEX else 165.0
                out[it.code] = RealtimeQuote(
                    code=it.code,
                    name=it.name,
                    trade_date=target_today,
                    quote_time="14:40:00",
                    price=px,
                    open=px * 0.99,
                    high=px * 1.01,
                    low=px * 0.985,
                    prev_close=px * 0.99,
                    volume=60000.0,
                    amount=60000.0 * 100.0 * px,
                    limit_up=px * 1.10,
                    limit_down=px * 0.90,
                    bid1_price=px - 0.02,
                    bid1_vol=100.0,
                    ask1_price=px + 0.02,
                    ask1_vol=100.0,
                    spread_bps=2.42,
                    source="mock",
                )
            return out

    svc.market_data.provider = CountingRealtimeProvider()  # type: ignore[assignment]
    reports = svc.generate_dual_decisions(accounts=["paper", "paper_alt"], mode="preclose")
    assert quote_calls == 1
    assert set(reports.keys()) == {"paper", "paper_alt"}
    dual_md = format_dual_decision_markdown(reports, slot="preclose")
    assert "账本 ·" in dual_md and "paper" in dual_md and "paper_alt" in dual_md

    # Large 500-symbol preclose report should collapse WAIT items and keep actionable orders on top
    watch_500 = [
        OrderPlan(
            code=f"SH60{i:04d}",
            name=f"测试股{i}",
            asset_type=AssetType.STOCK,
            action=SignalAction.WAIT,
            side=None,
            score=50.0 + (i % 20),
            current_shares=0,
            available_shares=0,
            target_shares=0,
            delta_shares=0,
            ref_price=10.0,
            est_gross_amount=0.0,
            est_fee=0.0,
            est_net_cash=0.0,
            current_weight=0.0,
            target_weight=0.0,
            executable=False,
        )
        for i in range(499)
    ]
    buy_top = OrderPlan(
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        action=SignalAction.BUY,
        side=OrderSide.BUY,
        score=82.0,
        current_shares=0,
        available_shares=0,
        target_shares=5000,
        delta_shares=5000,
        ref_price=4.000,
        suggested_limit_price=4.002,
        bid1_price=3.999,
        ask1_price=4.001,
        spread_bps=5.0,
        limit_price_note="卖一 4.001+1tick",
        est_gross_amount=20000.0,
        est_fee=5.0,
        est_net_cash=-20005.0,
        current_weight=0.0,
        target_weight=0.20,
        executable=True,
        reasons=["趋势多头"],
    )
    rep_500 = reports["paper_alt"].model_copy(update={"orders": [*watch_500, buy_top]})
    pre_md = format_decision_markdown(rep_500)
    assert "其余 499 只非持仓观望标的已折叠" in pre_md
    assert "建议限价: **`4.002`**" in pre_md
    assert "测试股123" not in pre_md
    assert pre_md.index("今日可执行买卖指令") < pre_md.index("大盘与账户速览")

    rev_500 = rep_500.model_copy(update={"mode": "review"})
    rev_md = format_decision_markdown(rev_500, max_watch_items=10)
    assert "Top 观察池" in rev_md
    assert "其余 489 只观察池标的已折叠" in rev_md


def test_p0_3_one_click_confirm_preclose_orders_and_review_reminder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, hist_dates, all_dates = _seed_uptrend_service(tmp_path, db_name="confirm.db")
    svc.db.upsert_trading_calendar([*all_dates, "2026-12-31"])
    svc.add_watchlist_symbol("600519", name="贵州茅台", lookup_name=False)
    svc.add_watchlist_symbol("510300", name="沪深300ETF", lookup_name=False)
    svc.db.upsert_bars([_make_bar("SH600519", dt, 100.0) for dt in hist_dates])
    svc.db.upsert_bars([_make_bar("SH510300", dt, 4.0) for dt in hist_dates])
    # Paper holds SH600519; we'll craft a preclose report with SELL SH600519 + BUY SH510300
    svc.record_trade("paper", hist_dates[50], "SH600519", OrderSide.BUY, 500, 100.0)
    as_of = hist_dates[-1]

    base_rep = svc.generate_decision("paper", mode="review", save_report=False, update_nav=False)
    sell_plan = OrderPlan(
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        action=SignalAction.SELL,
        side=OrderSide.SELL,
        score=40.0,
        current_shares=500,
        available_shares=500,
        target_shares=0,
        delta_shares=-500,
        ref_price=105.0,
        suggested_limit_price=104.98,
        est_gross_amount=52500.0,
        est_fee=50.0,
        est_net_cash=52450.0,
        current_weight=0.50,
        target_weight=0.0,
        executable=True,
    )
    buy_plan = OrderPlan(
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        action=SignalAction.BUY,
        side=OrderSide.BUY,
        score=82.0,
        current_shares=0,
        available_shares=0,
        target_shares=5000,
        delta_shares=5000,
        ref_price=4.000,
        suggested_limit_price=4.002,
        est_gross_amount=20000.0,
        est_fee=5.0,
        est_net_cash=-20005.0,
        current_weight=0.0,
        target_weight=0.20,
        executable=True,
    )
    pre_rep = base_rep.model_copy(update={"mode": "preclose", "as_of_date": as_of, "orders": [buy_plan, sell_plan]})
    svc.db.save_signal_report("paper", as_of, "preclose", pre_rep.model_dump(), profile_name=pre_rep.profile_name)

    # 1. Before confirmation, review gently reminds about 2 unconfirmed orders
    rev_before = svc.generate_decision("paper", mode="review", save_report=False, update_nav=False)
    assert any("成交确认提醒" in n and "2 笔建议单" in n for n in rev_before.notes)

    rep_dt, pending = svc.get_unconfirmed_preclose_orders("paper", trade_date=as_of)
    assert rep_dt == as_of
    # Sells must be ordered before buys!
    assert [o.code for o in pending] == ["SH600519", "SH510300"]

    # 2. Confirm via CLI `--all` (or mixed skip/edit)
    cli_mod = importlib.import_module("astock_quant.cli.app")
    monkeypatch.setattr(cli_mod, "_get_service", lambda: svc)
    res_cli = CliRunner().invoke(cli_app, ["trade", "confirm", "-a", "paper", "--date", as_of, "--all"])
    assert res_cli.exit_code == 0, res_cli.output
    assert "成交确认完成" in res_cli.output

    _, pending_after = svc.get_unconfirmed_preclose_orders("paper", trade_date=as_of)
    assert pending_after == []
    rev_after = svc.generate_decision("paper", mode="review", save_report=False, update_nav=False)
    assert not any("成交确认提醒" in n for n in rev_after.notes)


# ============================================================
# [P0-4] Trading-Day Gate, Daily Workflow Runner & launchd Plists
# ============================================================


def test_p0_4_daily_workflow_gate_idempotency_and_launchd_plists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, hist_dates, all_dates = _seed_uptrend_service(tmp_path, db_name="daily.db")
    open_day = hist_dates[-1]
    holiday_day = "2026-10-01"
    svc.db.upsert_trading_calendar([*all_dates, "2026-12-31"])
    svc.add_watchlist_symbol("600519", name="贵州茅台", lookup_name=False)
    svc.db.upsert_bars([_make_bar("SH600519", dt, 100.0 * (1.004 ** i)) for i, dt in enumerate(hist_dates)])

    sent_calls: list[tuple[str, str, str]] = []

    def fake_post(url: str, json: dict[str, Any], timeout: float) -> httpx.Response:
        sent_calls.append((url, json["card"]["header"]["title"]["content"], json["card"]["header"]["template"]))
        return httpx.Response(200, json={"code": 0, "msg": "ok"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    svc.config.notify = NotifyConfig(enabled=True, provider="feishu", webhook_url="https://open.feishu.cn/hook/test")

    class DailyProvider:
        def fetch_trading_calendar(self, start_date: str | None = None, end_date: str | None = None) -> list[str]:
            return [*all_dates, "2026-12-31"]

        def fetch_history(
            self, code: str, asset_type: AssetType, start_date: str, end_date: str, preferred_source: str | None = None
        ) -> list[DailyBar]:
            return []

        def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
            out: dict[str, RealtimeQuote] = {}
            for it in items:
                px = 3900.0 if it.asset_type == AssetType.INDEX else 145.0
                out[it.code] = RealtimeQuote(
                    code=it.code,
                    name=it.name,
                    trade_date=open_day,
                    quote_time="14:30:05",
                    price=px,
                    open=px * 0.99,
                    high=px * 1.01,
                    low=px * 0.985,
                    prev_close=px * 0.99,
                    volume=50000.0,
                    amount=50000.0 * 100.0 * px,
                    limit_up=px * 1.10,
                    limit_down=px * 0.90,
                    bid1_price=px - 0.01,
                    bid1_vol=100.0,
                    ask1_price=px + 0.01,
                    ask1_vol=100.0,
                    spread_bps=1.4,
                    source="mock",
                )
            return out

    svc.market_data.provider = DailyProvider()  # type: ignore[assignment]

    # 1. Non-trading day -> safely skipped, NO webhook sent
    skip_res = svc.run_daily_workflow("preclose", run_date=holiday_day)
    assert skip_res.status == "skipped_non_trading_day"
    assert skip_res.is_trading_day is False
    assert skip_res.notified is False
    assert len(sent_calls) == 0

    # 2. Trading day preclose -> completed & notified with orange highlight when actionable
    pre_res = svc.run_daily_workflow("preclose", run_date=open_day)
    assert pre_res.status == "completed"
    assert pre_res.is_trading_day is True
    assert pre_res.notified is True
    assert len(sent_calls) == 1
    if pre_res.has_actionable_orders:
        assert "【有操作指令】" in sent_calls[0][1]
        assert sent_calls[0][2] == "orange"

    # 3. Duplicate run on same day -> skipped, NO second push
    dup_res = svc.run_daily_workflow("preclose", run_date=open_day)
    assert dup_res.status == "skipped_already_run"
    assert dup_res.notified is False
    assert len(sent_calls) == 1

    # 4. Trading day review via CLI `astock daily --slot review`
    cli_mod = importlib.import_module("astock_quant.cli.app")
    monkeypatch.setattr(cli_mod, "_get_service", lambda: svc)
    cli_res = CliRunner().invoke(cli_app, ["daily", "--slot", "review", "--date", open_day])
    assert cli_res.exit_code == 0, cli_res.output
    assert "completed" in cli_res.output
    assert len(sent_calls) == 2

    # 5. Validate macOS launchd plist XML templates
    plist_dir = Path(__file__).resolve().parents[1] / "scripts" / "launchd"
    plists = sorted(plist_dir.glob("*.plist"))
    assert len(plists) == 2
    for plist_path in plists:
        parsed = plistlib.loads(plist_path.read_bytes())
        assert "Label" in parsed and "ProgramArguments" in parsed and "StartCalendarInterval" in parsed


# ============================================================
# [P0-5] On-Demand Corporate Actions & Calendar/Exposure Conditional Orders
# ============================================================


def test_p0_5_on_demand_provider_ca_avoids_500_symbol_storm(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "ca_ondemand.db")
    cfg.database.auto_backup_enabled = False
    cfg.market.provider_corporate_actions_mode = "on_demand"
    cfg.market.request_delay_sec = 0.0
    svc = QuantService(cfg)
    svc.init_workspace(seed_watchlist=False)

    dates = ["2026-03-02", "2026-03-03", "2026-03-04"]
    svc.db.upsert_trading_calendar([*dates, "2026-12-31"])
    svc.db.upsert_bars([_make_bar("SH000300", dt, 3800.0) for dt in dates])

    # Create 20 watchlist stocks: 1 held (SH600000), 1 with tiny dividend adj_factor change (SH600001), 18 normal
    items = [WatchlistItem(code=f"SH60{i:04d}", name=f"股票{i}", asset_type=AssetType.STOCK, limit_pct=0.10) for i in range(20)]
    for it in items:
        svc.db.upsert_watchlist(it)
        svc.db.upsert_bars([_make_bar(it.code, dt, 20.0, adj_factor=1.0) for dt in dates[:2]])

    # Held position on SH600000
    svc.record_trade("paper", "2026-03-02", "SH600000", OrderSide.BUY, 500, 20.0)

    ca_calls: list[str] = []

    class OnDemandProvider:
        def fetch_trading_calendar(self, start_date: str | None = None, end_date: str | None = None) -> list[str]:
            return [*dates, "2026-12-31"]

        def fetch_history(
            self, code: str, asset_type: AssetType, start_date: str, end_date: str, preferred_source: str | None = None
        ) -> list[DailyBar]:
            if code == "SH600001":
                # Small ex-dividend (adj_factor jumps slightly from 1.0 -> 1.005)
                return [
                    _make_bar(code, "2026-03-03", 20.0, adj_factor=1.0),
                    _make_bar(code, "2026-03-04", 19.9, adj_factor=1.005),
                ]
            return [
                _make_bar(code, "2026-03-03", 20.0, adj_factor=1.0),
                _make_bar(code, "2026-03-04", 20.1, adj_factor=1.0),
            ]

        def fetch_corporate_actions(
            self, code: str, asset_type: AssetType, start_date: str | None = None, end_date: str | None = None
        ) -> list[CorporateAction]:
            ca_calls.append(code)
            if code == "SH600001":
                return [
                    CorporateAction(
                        code=code,
                        ex_date="2026-03-04",
                        cash_dividend_per_share=0.10,
                        bonus_shares_ratio=0.0,
                        source="provider",
                    )
                ]
            return []

    svc.market_data.provider = OnDemandProvider()  # type: ignore[assignment]
    svc.sync_market_data(sync_calendar_online=False)

    # Only held SH600000 and adj-changed SH600001 should trigger fetch_corporate_actions!
    assert set(ca_calls) == {"SH600000", "SH600001"}
    stored_ca = svc.db.list_corporate_actions(code="SH600001")
    assert any(a.ex_date == "2026-03-04" and a.source == "provider" for a in stored_ca)


def test_p0_5_conditional_orders_holiday_calendar_and_exposure_cap() -> None:
    cfg = load_config()
    profile = cfg.active_risk_profile
    regime = RegimeStatus(
        trade_date="2026-09-30",
        benchmark_code="SH000300",
        regime=MarketRegime.BEAR,
        close=3400.0,
        ma20=3500.0,
        ma60=3600.0,
        ret_10d=-0.03,
        ret_20d=-0.05,
        max_total_exposure=0.50,  # 50% cap -> 100k max on 200k equity
        buy_threshold=76.0,
        summary="BEAR",
    )
    pos_hold = Position(
        account="paper",
        code="SH600036",
        name="招商银行",
        asset_type=AssetType.STOCK,
        total_shares=2000,
        available_shares=2000,
        avg_cost=40.0,
        last_price=45.0,
        market_value=90000.0,  # already 45% exposure -> only 5% (10k) exposure headroom left!
        entry_date="2026-09-01",
    )
    summary = AccountSummary(
        account="paper",
        label="模拟盘",
        initial_capital=200000.0,
        cash=110000.0,
        market_value=90000.0,
        total_equity=200000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.45,
        positions=[pos_hold],
    )
    sigs = [
        SignalResult(
            code="SH600036",
            name="招商银行",
            asset_type=AssetType.STOCK,
            trade_date="2026-09-30",
            mode="review",
            price=45.0,
            prev_close=44.5,
            change_pct=0.011,
            action=SignalAction.HOLD,
            score=70.0,
            breakdown=FactorBreakdown(trend_quality_score=72, tail_stability_score=68, volume_price_score=70, pullback_score=66, total_score=70),
            risk=RiskEvaluation(hard_stop_price=40.0, trailing_stop_price=42.5),
            atr_raw=1.2,
        ),
        SignalResult(
            code="SZ002594",
            name="比亚迪",
            asset_type=AssetType.STOCK,
            trade_date="2026-09-30",
            mode="review",
            price=40.0,
            prev_close=39.5,
            change_pct=0.012,
            action=SignalAction.WAIT,
            score=74.0,
            breakdown=FactorBreakdown(trend_quality_score=76, tail_stability_score=72, volume_price_score=74, pullback_score=70, total_score=74),
            risk=RiskEvaluation(),
            atr_raw=1.0,
            use_market_regime=True,
            benchmark_code="SH000300",
            next_buy_trigger_price=41.0,  # limit_price = 41.41 -> 10k / 41.41 = 200 shares
        ),
    ]
    # National Day holiday 10/01-10/07 -> next trading date is 2026-10-08
    cond_orders = build_conditional_orders(
        sigs,
        summary,
        [],
        "2026-09-30",
        cfg,
        profile,
        trading_dates=["2026-09-30", "2026-10-08", "2026-10-09"],
        regime=regime,
    )
    assert all(c.valid_until == "2026-10-08" for c in cond_orders)
    watch_buy = next(c for c in cond_orders if c.order_kind == "WATCH_BUY")
    # Remaining exposure = 200k * 0.50 - 90k = 10k; 10k // (41.41 * 100) = 2 lots (200 shares)
    assert watch_buy.shares == 200

    # If exposure is already full (>= 50%), WATCH_BUY should NOT be generated
    full_summary = summary.model_copy(
        update={
            "cash": 95000.0,
            "market_value": 105000.0,
            "position_ratio": 0.525,
        }
    )
    cond_full = build_conditional_orders(
        sigs,
        full_summary,
        [],
        "2026-09-30",
        cfg,
        profile,
        trading_dates=["2026-09-30", "2026-10-08"],
        regime=regime,
    )
    assert all(c.order_kind != "WATCH_BUY" for c in cond_full)
