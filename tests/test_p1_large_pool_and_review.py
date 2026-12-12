from __future__ import annotations

import time
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import FeeConfig, load_config
from astock_quant.data.market_data import estimate_intraday_volume_scale
from astock_quant.models import (
    AccountSummary,
    AssetType,
    DailyBar,
    FactorBreakdown,
    InstrumentMeta,
    IntradaySnapshot,
    MarketRegime,
    OrderSide,
    Position,
    RealtimeQuote,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.notify.webhook import format_decision_markdown
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.service import QuantService


def _biz_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_signal(
    code: str,
    score: float,
    action: SignalAction = SignalAction.BUY,
    price: float = 10.0,
    asset_type: AssetType = AssetType.STOCK,
    use_market_regime: bool = True,
) -> SignalResult:
    return SignalResult(
        code=code,
        name=code,
        asset_type=asset_type,
        trade_date="2026-03-10",
        mode="preclose",
        price=price,
        prev_close=price * 0.99,
        change_pct=0.01,
        action=action,
        score=score,
        breakdown=FactorBreakdown(
            trend_quality_score=score,
            tail_stability_score=score,
            volume_price_score=score,
            pullback_score=score,
            total_score=score,
        ),
        risk=RiskEvaluation(can_buy_today=True, can_sell_today=True),
        atr_raw=price * 0.02,
        use_market_regime=use_market_regime,
    )


def _make_bull_regime(trade_date: str = "2026-03-10") -> RegimeStatus:
    return RegimeStatus(
        trade_date=trade_date,
        benchmark_code="SH000300",
        regime=MarketRegime.BULL,
        close=4000.0,
        ma20=3900.0,
        ma60=3800.0,
        ret_10d=0.03,
        ret_20d=0.06,
        max_total_exposure=1.0,
        buy_threshold=66.0,
        summary="多头",
    )


# ============================================================
# [P1-2] Top-K Cap, Industry Count Cap & Rank Hysteresis
# ============================================================


def test_p1_2_top_k_cap_industry_count_and_rank_hysteresis() -> None:
    cfg = load_config()
    cfg.strategy.max_daily_turnover = 1.0
    fee_cfg = FeeConfig()

    # 1. Bull market with 60 BUY candidates across 30 industries: strictly <= max_positions (8) and <= max_positions_per_industry (2)
    sigs = []
    industries = {}
    for i in range(60):
        code = f"SH{600000 + i:06d}"
        sigs.append(_make_signal(code, score=95.0 - i * 0.2, action=SignalAction.BUY, price=10.0))
        industries[code] = f"IND_{i % 6}"  # Top 8 are across 6 industries -> some industries have >= 2 in Top 8

    # Make top 4 all in IND_0 to verify industry count cap blocks 3rd & 4th in IND_0
    for i in range(4):
        industries[f"SH{600000 + i:06d}"] = "IND_HOT"

    summary = AccountSummary(
        account="paper",
        label="Paper",
        initial_capital=200000.0,
        cash=200000.0,
        market_value=0.0,
        total_equity=200000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.0,
        positions=[],
    )
    plans = allocate_orders(sigs, summary, _make_bull_regime(), cfg, fee_cfg, industries=industries)
    buys = [p for p in plans if p.action == SignalAction.BUY and p.executable]
    assert 1 <= len(buys) <= cfg.strategy.max_positions
    hot_buys = [p for p in buys if industries[p.code] == "IND_HOT"]
    assert len(hot_buys) <= cfg.strategy.max_positions_per_industry

    # 2. Rank Hysteresis: 40-symbol universe where held stock drops to rank 12 (<= exit_rank_top_k=25) -> HOLD (no churn)
    # and another held stock drops to rank 32 (> exit_rank_top_k=25) -> SELL (rank exit)
    cfg.strategy.enter_rank_top_k = 8
    cfg.strategy.exit_rank_top_k = 25
    sigs_hyst = [
        _make_signal(f"SH{600100 + i:06d}", score=95.0 - i, action=SignalAction.BUY if i < 20 else SignalAction.WAIT, price=10.0)
        for i in range(40)
    ]
    held_keep_code = f"SH{600100 + 11:06d}"  # rank 12 (between 9 and 25)
    held_drop_code = f"SH{600100 + 31:06d}"  # rank 32 (> 25)
    # Mark held ones as HOLD signals above sell threshold
    for idx, s in enumerate(sigs_hyst):
        if s.code in (held_keep_code, held_drop_code):
            sigs_hyst[idx] = s.model_copy(update={"action": SignalAction.HOLD})

    pos_keep = Position(
        account="paper",
        code=held_keep_code,
        name=held_keep_code,
        asset_type=AssetType.STOCK,
        total_shares=2000,
        available_shares=2000,
        avg_cost=10.0,
        entry_date="2026-02-01",
        last_price=10.0,
        market_value=20000.0,
    )
    pos_drop = Position(
        account="paper",
        code=held_drop_code,
        name=held_drop_code,
        asset_type=AssetType.STOCK,
        total_shares=2000,
        available_shares=2000,
        avg_cost=10.0,
        entry_date="2026-02-01",
        last_price=10.0,
        market_value=20000.0,
    )
    summary_hyst = AccountSummary(
        account="paper",
        label="Paper",
        initial_capital=200000.0,
        cash=160000.0,
        market_value=40000.0,
        total_equity=200000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.2,
        positions=[pos_keep, pos_drop],
    )
    plans_hyst = allocate_orders(sigs_hyst, summary_hyst, _make_bull_regime(), cfg, fee_cfg)
    by_code_hyst = {p.code: p for p in plans_hyst}
    assert by_code_hyst[held_keep_code].action == SignalAction.HOLD
    assert by_code_hyst[held_drop_code].action == SignalAction.SELL
    assert by_code_hyst[held_drop_code].executable is True
    assert any("跌出缓冲线" in r for r in by_code_hyst[held_drop_code].reasons)

    # Non-held stock at rank 12 (> enter_rank_top_k=8) is blocked from new entry
    non_held_rank12 = f"SH{600100 + 10:06d}"  # rank 11
    assert by_code_hyst[non_held_rank12].action == SignalAction.WAIT


# ============================================================
# [P1-3] Batch DB & 500-Symbol Performance Benchmark (< 10s)
# ============================================================


def test_p1_3_batch_db_and_500_symbol_preclose_under_10s(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "perf500.db")
    cfg.database.auto_backup_enabled = False
    cfg.default_watchlist = []
    svc = QuantService(cfg)
    svc.init_workspace()

    n_days = 180
    dates = _biz_dates(date(2025, 1, 2), n_days)
    # Seed trading calendar through year-end 2025-12-31 so freshness check needs zero network
    cal_dates = sorted(set(dates) | {"2025-12-31"})
    svc.db.upsert_trading_calendar(cal_dates)

    # Seed all configured style benchmarks (SH000300 / SZ399006 / SH000852)
    bench_bars: list[DailyBar] = []
    for bm_code in ("SH000300", "SZ399006", "SH000852"):
        for i, dt in enumerate(dates):
            bench_bars.append(
                DailyBar(
                    code=bm_code,
                    trade_date=dt,
                    raw_open=3500.0 + i * 2.0,
                    raw_high=3515.0 + i * 2.0,
                    raw_low=3490.0 + i * 2.0,
                    raw_close=3505.0 + i * 2.0,
                    adj_open=3500.0 + i * 2.0,
                    adj_high=3515.0 + i * 2.0,
                    adj_low=3490.0 + i * 2.0,
                    adj_close=3505.0 + i * 2.0,
                    adj_factor=1.0,
                    volume=1e8,
                    amount=1e11,
                )
            )
    svc.db.upsert_bars(bench_bars, source="tencent")

    wl_items: list[WatchlistItem] = []
    inst_metas: list[InstrumentMeta] = []
    all_bars: list[DailyBar] = []
    quotes: dict[str, RealtimeQuote] = {}

    last_hist_dt = dates[-2]
    target_dt = dates[-1]

    for idx in range(500):
        code = f"SH{600000 + idx:06d}"
        wl_items.append(WatchlistItem(code=code, name=f"股票{idx:03d}", asset_type=AssetType.STOCK, limit_pct=0.10))
        inst_metas.append(
            InstrumentMeta(
                code=code,
                name=f"股票{idx:03d}",
                asset_type=AssetType.STOCK,
                exchange="SH",
                board="MAIN",
                limit_pct=0.10,
                price_tick=0.01,
                industry=f"行业{idx % 20}",
                list_date="2020-01-02",
            )
        )
        base = 12.0 + (idx % 10)
        slope = 1.001 + (idx % 15) * 0.0002
        for d_i, dt in enumerate(dates[:-1]):
            c = round(base * (slope ** d_i), 2)
            all_bars.append(
                DailyBar(
                    code=code,
                    trade_date=dt,
                    raw_open=c * 0.995,
                    raw_high=c * 1.01,
                    raw_low=c * 0.99,
                    raw_close=c,
                    adj_open=c * 0.995,
                    adj_high=c * 1.01,
                    adj_low=c * 0.99,
                    adj_close=c,
                    adj_factor=1.0,
                    volume=500000.0,
                    amount=c * 5e7,
                )
            )
        q_px = round(base * (slope ** (n_days - 1)), 2)
        quotes[code] = RealtimeQuote(
            code=code,
            name=f"股票{idx:03d}",
            trade_date=target_dt,
            quote_time="14:40:00",
            price=q_px,
            open=q_px * 0.995,
            high=q_px * 1.01,
            low=q_px * 0.99,
            prev_close=round(base * (slope ** (n_days - 2)), 2),
            volume=450000.0,
            amount=q_px * 4.5e7,
            limit_up=round(q_px * 1.10, 2),
            limit_down=round(q_px * 0.90, 2),
            bid1_price=q_px - 0.01,
            ask1_price=q_px,
        )

    # Also quote benchmark on target_dt
    quotes["SH000300"] = RealtimeQuote(
        code="SH000300",
        name="沪深300",
        trade_date=target_dt,
        quote_time="14:40:00",
        price=3865.0,
        open=3855.0,
        high=3870.0,
        low=3850.0,
        prev_close=3859.0,
        volume=9e7,
        amount=9e10,
        limit_up=4245.0,
        limit_down=3473.0,
    )

    svc.db.upsert_watchlist_batch(wl_items)
    svc.db.upsert_instruments_batch(inst_metas, overwrite_manual_fields=True)
    # Bulk insert 500x179 bars cleanly (also seed bench bar for target_dt - 1 covered already)
    svc.db.upsert_bars(all_bars, source="tencent")

    # Verify batch helpers return all 500 entries safely (> SQLite 400 chunk)
    codes_500 = [it.code for it in wl_items]
    tail_map = svc.db.get_tail_bars_batch_df(codes_500, limit=160)
    assert len(tail_map) == 500
    assert all(len(df) == 160 for df in tail_map.values())
    inst_map = svc.db.get_instruments_batch(codes_500)
    assert len(inst_map) == 500
    ca_batch = svc.db.list_corporate_actions_batch(codes_500)
    assert len(ca_batch) == 500
    ss_batch = svc.db.get_sync_states_batch(codes_500)
    assert isinstance(ss_batch, dict)

    # Time 500-symbol preclose decision generation end-to-end
    t0 = time.perf_counter()
    rep = svc.generate_decision(
        account="paper",
        mode="preclose",
        prefetched_quotes=quotes,
        reference_date=target_dt,
        save_report=True,
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 10.0, f"500-symbol preclose took {elapsed:.2f}s (> 10s limit)"
    assert len(rep.signals) == 500
    buys = [o for o in rep.orders if o.action == SignalAction.BUY and o.executable]
    assert 1 <= len(buys) <= cfg.strategy.max_positions
    assert last_hist_dt == dates[-2]
    print(f"[PERF] 500-symbol preclose completed in {elapsed:.3f}s")


# ============================================================
# [P1-1] Rule-Based Universe Sync & Holding Protection
# ============================================================


def test_p1_1_universe_sync_dedup_metadata_and_holding_protection(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "uni.db")
    cfg.database.auto_backup_enabled = False
    cfg.default_watchlist = []
    svc = QuantService(cfg)
    svc.init_workspace()

    def _mock_cons(preset: str) -> list[dict[str, str]]:
        if preset == "hs300":
            return [
                {"code": "600519", "name": "贵州茅台"},
                {"code": "600036", "name": "招商银行"},
                {"code": "000001", "name": "平安银行"},
            ]
        if preset == "zz500":
            return [
                {"code": "600036", "name": "招商银行"},  # duplicate overlap with hs300
                {"code": "002463", "name": "沪电股份"},
            ]
        return []

    def _mock_meta(codes: list[str] | None) -> dict[str, dict[str, str]]:
        return {
            "SH600519": {"industry": "白酒", "list_date": "2001-08-27", "name": "贵州茅台"},
            "SH600036": {"industry": "银行", "list_date": "2002-04-09", "name": "招商银行"},
            "SZ000001": {"industry": "银行", "list_date": "1991-04-03", "name": "平安银行"},
            "SZ002463": {"industry": "电子元件", "list_date": "2010-08-18", "name": "沪电股份"},
        }

    res1 = svc.sync_universe(
        presets=["hs300", "zz500"],
        include_etfs=True,
        deactivate_removed=True,
        enrich_metadata=True,
        constituent_fetcher=_mock_cons,
        metadata_fetcher=_mock_meta,
    )
    assert res1.added_count == 8  # 4 unique stocks + 4 core defensive ETFs (defensive_etfs_only=True)
    assert res1.industry_filled_count >= 4
    inst_maotai = svc.db.get_instrument("SH600519")
    assert inst_maotai is not None and inst_maotai.industry == "白酒" and inst_maotai.list_date == "2001-08-27"
    wl_gold = svc.db.get_watchlist_item("SH518880")
    assert wl_gold is not None and wl_gold.use_market_regime is False

    # Open position in SZ000001, then remove SZ000001 and SH600036 from hs300 on rebalance
    svc.ledger.import_position("paper", "SZ000001", "平安银行", AssetType.STOCK, 500, 10.0, "2025-01-02")

    def _mock_cons_rebal(preset: str) -> list[dict[str, str]]:
        if preset == "hs300":
            return [{"code": "600519", "name": "贵州茅台"}]
        return []

    res2 = svc.sync_universe(
        presets=["hs300"],
        include_etfs=True,
        deactivate_removed=True,
        enrich_metadata=True,
        constituent_fetcher=_mock_cons_rebal,
        metadata_fetcher=_mock_meta,
    )
    assert "SZ000001" in res2.protected_held_codes
    assert res2.deactivated_count >= 1
    assert svc.db.get_watchlist_item("SZ000001").enabled is True
    assert svc.db.get_watchlist_item("SH600036").enabled is False

    # Idempotent rerun leaves added_count=0
    res3 = svc.sync_universe(
        presets=["hs300"],
        include_etfs=True,
        deactivate_removed=True,
        enrich_metadata=True,
        constituent_fetcher=_mock_cons_rebal,
        metadata_fetcher=_mock_meta,
    )
    assert res3.added_count == 0


# ============================================================
# [P1-4] & [P1-5] Post-Close Delta, Trigger Review & PnL Reconciliation
# ============================================================


def test_p1_4_and_p1_5_review_delta_triggers_and_exact_pnl_breakdown(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "rev_pnl.db")
    cfg.database.auto_backup_enabled = False
    cfg.default_watchlist = []
    cfg.strategy.enable_pretrade_gate = False
    svc = QuantService(cfg)
    svc.init_workspace()

    dates = _biz_dates(date(2025, 1, 2), 95)
    svc.db.upsert_trading_calendar([*dates, "2025-12-31"])
    bench_closes = [3500.0 * (1.001 ** i) for i in range(95)]
    bench_bars = []
    for bm in ("SH000300", "SZ399006", "SH000852"):
        for i, dt in enumerate(dates):
            c = bench_closes[i]
            bench_bars.append(
                DailyBar(
                    code=bm,
                    trade_date=dt,
                    raw_open=c * 0.998,
                    raw_high=c * 1.005,
                    raw_low=c * 0.995,
                    raw_close=c,
                    adj_open=c * 0.998,
                    adj_high=c * 1.005,
                    adj_low=c * 0.995,
                    adj_close=c,
                    adj_factor=1.0,
                    volume=1e8,
                    amount=1e11,
                )
            )
    svc.db.upsert_bars(bench_bars, source="tencent")

    # Stock A steady uptrend (held), Stock B flat then jumps on last day (triggers yesterday buy watch)
    bars_all: list[DailyBar] = []
    closes_a = [20.0 * (1.002 ** i) for i in range(95)]
    closes_b = [30.0 * (1.0005 ** i) for i in range(94)] + [30.0 * (1.0005 ** 93) * 1.09]
    for code, cl in (("SH600036", closes_a), ("SZ002594", closes_b)):
        for i, dt in enumerate(dates):
            c = round(cl[i], 2)
            hi = round(c * (1.02 if i == 94 else 1.008), 2)
            lo = round(c * 0.99, 2)
            bars_all.append(
                DailyBar(
                    code=code,
                    trade_date=dt,
                    raw_open=round(c * 0.996, 2),
                    raw_high=hi,
                    raw_low=lo,
                    raw_close=c,
                    adj_open=round(c * 0.996, 2),
                    adj_high=hi,
                    adj_low=lo,
                    adj_close=c,
                    adj_factor=1.0,
                    volume=800000.0 if i == 94 and code == "SZ002594" else 300000.0,
                    amount=c * 5e7,
                )
            )
    svc.db.upsert_bars(bars_all, source="tencent")
    svc.db.upsert_watchlist_batch(
        [
            WatchlistItem(code="SH600036", name="招商银行", asset_type=AssetType.STOCK, limit_pct=0.10),
            WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, limit_pct=0.10),
        ]
    )

    # Hold SH600036 from earlier date, run yesterday's review at dates[-2]
    day_prev = dates[-2]
    day_curr = dates[-1]
    svc.record_trade("paper", dates[-10], "SH600036", OrderSide.BUY, 1000, round(closes_a[-10], 2))

    # Build day_prev bars snapshot temporarily to save yesterday's review report & NAV
    svc.market_data.get_bars = lambda c, **_kw: svc.db.get_bars_df(c, end_date=day_prev)
    rep_prev = svc.generate_decision("paper", mode="review", save_report=True, update_nav=True)
    # Restore normal batch loading & today's trade + cash flow on day_curr
    del svc.market_data.__dict__["get_bars"]
    svc.record_cash_flow("paper", day_curr, 10000.0, note="追加保证金")
    svc.record_trade("paper", day_curr, "SZ002594", OrderSide.BUY, 500, round(closes_b[-1] * 0.99, 2))
    svc.record_trade("paper", day_curr, "SH600036", OrderSide.SELL, 200, round(closes_a[-1] * 1.005, 2))

    rep_curr = svc.generate_decision("paper", mode="review", save_report=True, update_nav=True)
    assert rep_curr.daily_pnl is not None
    dp = rep_curr.daily_pnl
    # Exact reconciliation with NAV change after cash_flow & intraday buy/sell + fees!
    assert abs(dp.residual_pnl) <= 0.02
    assert dp.cash_flow_today == pytest.approx(10000.0)
    assert dp.total_fees_today > 0.0
    assert {p.code for p in dp.positions} == {"SH600036", "SZ002594"}
    assert rep_curr.review_delta is not None
    rd = rep_curr.review_delta
    assert rd.prev_report_date == day_prev
    assert len(rd.holding_deltas) >= 1
    assert rd.holding_deltas[0].hard_stop_cushion_pct is not None
    # Verify webhook markdown renders PnL and Delta cleanly alongside preserved sections
    md = format_decision_markdown(rep_curr)
    assert "## 当日盈亏拆解与基准超额" in md
    assert "## 组合风险摘要" in md


# ============================================================
# [P1-6] Asset-Specific U-Shaped Volume Curves & Calibration
# ============================================================


def test_p1_6_asset_specific_volume_curves_and_calibration(tmp_path: Path) -> None:
    s_stock, prev_s = estimate_intraday_volume_scale("14:30:00", asset_type=AssetType.STOCK)
    s_etf, prev_e = estimate_intraday_volume_scale("14:30:00", asset_type=AssetType.ETF)
    assert prev_s is False and prev_e is False
    assert s_etf > s_stock > 1.0

    # 10:00 intraday preview
    s_stock_am, prev_am = estimate_intraday_volume_scale("10:00:00", asset_type=AssetType.STOCK)
    s_etf_am, _ = estimate_intraday_volume_scale("10:00:00", asset_type=AssetType.ETF)
    assert prev_am is True
    assert s_etf_am > s_stock_am

    cfg = load_config()
    cfg.database.path = str(tmp_path / "volcal.db")
    cfg.database.auto_backup_enabled = False
    svc = QuantService(cfg)
    svc.init_workspace()

    dates = _biz_dates(date(2025, 2, 3), 8)
    bars = []
    snaps = []
    for dt in dates:
        bars.append(
            DailyBar(
                code="SH510300",
                trade_date=dt,
                raw_open=4.0,
                raw_high=4.05,
                raw_low=3.95,
                raw_close=4.02,
                adj_open=4.0,
                adj_high=4.05,
                adj_low=3.95,
                adj_close=4.02,
                adj_factor=1.0,
                volume=1000000.0,
                amount=4.02e8,
            )
        )
        snaps.append(
            IntradaySnapshot(
                code="SH510300",
                trade_date=dt,
                quote_time="14:30:00",
                price=4.01,
                open=4.0,
                high=4.03,
                low=3.98,
                prev_close=4.0,
                volume=720000.0,  # actual ETF 14:30 ratio ~ 0.72 vs prior 0.79
                amount=2.88e8,
                volume_scale=1.26,
            )
        )
    svc.db.upsert_bars(bars, source="tencent")
    svc.db.upsert_intraday_snapshots(snaps)

    cal_summary = svc.market_data.calibrate_intraday_volume_curves(min_samples_per_bucket=5)
    assert "ETF" in cal_summary
    assert cal_summary["ETF"]["updated_buckets"] >= 1
    assert cal_summary["ETF"]["after_mae"] < cal_summary["ETF"]["before_mae"]
    # Calibrated curve is persisted and used automatically in MarketDataService
    assert svc.db.get_meta("volume_curve_calibrated:ETF") is not None

