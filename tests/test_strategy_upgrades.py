from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd

from astock_quant.config import AppConfig, FeeConfig, load_config
from astock_quant.data.fundamentals import build_pit_financial_risk_mask
from astock_quant.models import (
    AccountSummary,
    AssetType,
    MarketRegime,
    Position,
    RegimeStatus,
    RiskEvaluation,
    FactorBreakdown,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.strategy.alpha_engine import AlphaEngine
from astock_quant.strategy.models.base import AlphaContext
from astock_quant.strategy.models.static_alpha import StaticPitAlphaModel
from astock_quant.strategy.pretrade_gate import evaluate_pretrade_gate
from astock_quant.strategy.rebalance import should_trigger_right_side_refill
from astock_quant.strategy.scorer import decide_action


def test_pit_financial_risk_mask_strictly_causal_and_missing_listing() -> None:
    dates = pd.Index(["2023-03-01", "2023-04-29", "2023-04-30", "2023-05-05"])
    codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
    pit_rows = [
        # 000001.SZ: consecutive two quarters negative profit + negative equity announced on 2023-04-30
        {
            "code": "000001.SZ",
            "report_date": "2022-09-30",
            "announce_date": "2022-10-30",
            "total_equity": 1e8,
            "np_ttm": -5e6,
        },
        {
            "code": "000001.SZ",
            "report_date": "2022-12-31",
            "announce_date": "2023-04-30",
            "total_equity": -2e7,
            "np_ttm": -1e7,
        },
        # 000002.SZ: healthy stock
        {
            "code": "000002.SZ",
            "report_date": "2022-09-30",
            "announce_date": "2022-10-28",
            "total_equity": 4.8e9,
            "np_ttm": 2.9e8,
        },
        {
            "code": "000002.SZ",
            "report_date": "2022-12-31",
            "announce_date": "2023-03-31",
            "total_equity": 5e9,
            "np_ttm": 3e8,
        },
    ]
    list_dates = {
        "000001.SZ": "2010-01-01",
        "000002.SZ": "2010-01-01",
        # 000003.SZ listed > 365 days before 2023-04-30 with zero financial announcements
        "000003.SZ": "2022-04-30",
    }
    mask = build_pit_financial_risk_mask(
        pit_rows,
        dates=dates,
        codes=codes,
        list_dates_by_code=list_dates,
    )
    # Zero lookahead: 000001.SZ is NOT flagged before announce_date 2023-04-30
    assert not bool(mask.loc["2023-03-01", "000001.SZ"])
    assert not bool(mask.loc["2023-04-29", "000001.SZ"])
    assert bool(mask.loc["2023-04-30", "000001.SZ"])
    assert bool(mask.loc["2023-05-05", "000001.SZ"])

    # Healthy stock never flagged
    assert not bool(mask["000002.SZ"].any())

    # Missing financials > 365 days after listing
    assert not bool(mask.loc["2023-03-01", "000003.SZ"])
    assert not bool(mask.loc["2023-04-29", "000003.SZ"])
    assert bool(mask.loc["2023-04-30", "000003.SZ"])
    assert bool(mask.loc["2023-05-05", "000003.SZ"])


def test_missing_fundamental_penalty_applies_only_to_missing_fundamental() -> None:
    dates = pd.Index(["2024-01-02"])
    codes = ["A", "B"]
    fam_z = {
        "trend_quality": pd.DataFrame([[0.0, 0.0]], index=dates, columns=codes),
        "tail_stability": pd.DataFrame([[0.0, 0.0]], index=dates, columns=codes),
        "volume_price_alpha": pd.DataFrame([[0.0, 0.0]], index=dates, columns=codes),
        "pullback_control": pd.DataFrame([[0.0, 0.0]], index=dates, columns=codes),
        "fundamental_quality": pd.DataFrame([[np.nan, 0.5]], index=dates, columns=codes),
    }
    prior = {
        "trend_quality": 0.25,
        "tail_stability": 0.20,
        "volume_price_alpha": 0.20,
        "pullback_control": 0.15,
        "fundamental_quality": 0.20,
    }
    cfg_default = AppConfig()
    ctx_default = AlphaContext(
        dates=list(dates),
        equity_codes=codes,
        config=cfg_default,
        equity_close=pd.DataFrame([[10.0, 10.0]], index=dates, columns=codes),
        equity_mask=pd.DataFrame(True, index=dates, columns=codes),
        equity_atomic_z={},
        equity_family_z=fam_z,
        prior_weights=prior,
        log_float_mv=None,
        log_adv20=pd.DataFrame([[15.0, 15.0]], index=dates, columns=codes),
        industry_map={},
    )
    res_default = StaticPitAlphaModel().compute_equity_z(ctx_default)
    assert abs(float(res_default.raw_composite_z.loc["2024-01-02", "A"]) - 0.0) < 1e-9

    cfg_pen = AppConfig()
    cfg_pen.strategy.missing_fundamental_penalty = -1.0
    ctx_pen = AlphaContext(
        dates=list(dates),
        equity_codes=codes,
        config=cfg_pen,
        equity_close=pd.DataFrame([[10.0, 10.0]], index=dates, columns=codes),
        equity_mask=pd.DataFrame(True, index=dates, columns=codes),
        equity_atomic_z={},
        equity_family_z=fam_z,
        prior_weights=prior,
        log_float_mv=None,
        log_adv20=pd.DataFrame([[15.0, 15.0]], index=dates, columns=codes),
        industry_map={},
    )
    res_pen = StaticPitAlphaModel().compute_equity_z(ctx_pen)
    assert abs(float(res_pen.raw_composite_z.loc["2024-01-02", "A"]) - (-0.20)) < 1e-9
    assert abs(float(res_pen.raw_composite_z.loc["2024-01-02", "B"]) - 0.10) < 1e-9


def test_pretrade_gate_etf_min_avg_daily_amount_override() -> None:
    cfg = AppConfig()
    cfg.strategy.min_avg_daily_amount = 30_000_000.0
    cfg.strategy.etf_min_avg_daily_amount = 5_000_000.0
    dates = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(70)]
    bars = pd.DataFrame(
        {
            "trade_date": dates,
            "raw_open": [1.0] * 70,
            "raw_high": [1.01] * 70,
            "raw_low": [0.99] * 70,
            "raw_close": [1.0] * 70,
            "adj_close": [1.0] * 70,
            "volume": [10_000_000.0] * 70,
            "amount": [10_000_000.0] * 70,
            "is_suspended": [0] * 70,
        }
    )
    etf_item = WatchlistItem(code="518880.SH", name="黄金ETF", asset_type=AssetType.ETF, use_market_regime=False)
    eq_item = WatchlistItem(code="000001.SZ", name="平安银行", asset_type=AssetType.STOCK, use_market_regime=True)

    etf_gate = evaluate_pretrade_gate(item=etf_item, bars_df=bars, trade_date=dates[-1], config=cfg)
    eq_gate = evaluate_pretrade_gate(item=eq_item, bars_df=bars, trade_date=dates[-1], config=cfg)

    assert etf_gate.can_buy is True
    assert eq_gate.can_buy is False
    assert "MIN_ADV_BLOCK" in eq_gate.triggered_rules


def test_defensive_etf_trend_ma60_scoring_and_decide_action() -> None:
    n = 90
    dates = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(n)]
    # Smooth uptrend followed by tiny 3-day pullback (below MA20, still above MA60)
    close = np.linspace(1.0, 1.30, n)
    close[-3:] = [1.26, 1.255, 1.25]
    bars = pd.DataFrame(
        {
            "trade_date": dates,
            "raw_open": close,
            "raw_high": close * 1.005,
            "raw_low": close * 0.995,
            "raw_close": close,
            "adj_open": close,
            "adj_high": close * 1.005,
            "adj_low": close * 0.995,
            "adj_close": close,
            "volume": np.full(n, 2e7),
            "amount": np.full(n, 2e7),
            "is_suspended": np.zeros(n, dtype=int),
        }
    )
    item = WatchlistItem(code="518880.SH", name="黄金ETF", asset_type=AssetType.ETF, use_market_regime=False)

    cfg_legacy = AppConfig()
    cfg_legacy.strategy.defensive_etf_scoring_mode = "legacy"
    res_legacy = AlphaEngine(cfg_legacy).compute_panel_scores([item], {"518880.SH": bars})

    cfg_ma60 = AppConfig()
    cfg_ma60.strategy.defensive_etf_scoring_mode = "trend_ma60"
    res_ma60 = AlphaEngine(cfg_ma60).compute_panel_scores([item], {"518880.SH": bars})

    last_dt = dates[-1]
    # Legacy caps at 44 when below MA20; trend_ma60 stays above 44 because still above MA60
    assert float(res_ma60.total_scores.loc[last_dt, "518880.SH"]) > float(res_legacy.total_scores.loc[last_dt, "518880.SH"])

    # decide_action respects explicit ma_defensive_ok override
    act_ok = decide_action(
        total_score=65.0,
        adj_close=1.25,
        ma20=1.28,
        buy_threshold=50.0,
        sell_threshold=35.0,
        is_crash_blocked=False,
        position=None,
        risk_hard_stop=False,
        risk_trailing_stop=False,
        risk_time_stop=False,
        can_buy_today=True,
        is_defensive=True,
        ma_defensive_ok=True,
    )
    act_block = decide_action(
        total_score=65.0,
        adj_close=1.25,
        ma20=1.28,
        buy_threshold=50.0,
        sell_threshold=35.0,
        is_crash_blocked=False,
        position=None,
        risk_hard_stop=False,
        risk_trailing_stop=False,
        risk_time_stop=False,
        can_buy_today=True,
        is_defensive=True,
        ma_defensive_ok=False,
    )
    assert act_ok == SignalAction.BUY
    assert act_block == SignalAction.WAIT


def test_should_trigger_right_side_refill_pure_rule() -> None:
    assert should_trigger_right_side_refill(
        enabled=True,
        is_rebalance_day=False,
        current_regime_score=0.55,
        prev_5d_regime_score=0.25,
        target_equity_exposure=0.80,
        held_equity_weight=0.45,
        is_crash=False,
        drawdown_halted=False,
    )
    # Disabled -> False
    assert not should_trigger_right_side_refill(
        enabled=False,
        is_rebalance_day=False,
        current_regime_score=0.55,
        prev_5d_regime_score=0.25,
        target_equity_exposure=0.80,
        held_equity_weight=0.45,
        is_crash=False,
        drawdown_halted=False,
    )
    # Crash or drawdown halted -> False
    assert not should_trigger_right_side_refill(
        enabled=True,
        is_rebalance_day=False,
        current_regime_score=0.55,
        prev_5d_regime_score=0.25,
        target_equity_exposure=0.80,
        held_equity_weight=0.45,
        is_crash=True,
        drawdown_halted=False,
    )
    assert not should_trigger_right_side_refill(
        enabled=True,
        is_rebalance_day=False,
        current_regime_score=0.55,
        prev_5d_regime_score=0.25,
        target_equity_exposure=0.80,
        held_equity_weight=0.45,
        is_crash=False,
        drawdown_halted=True,
    )
    # Already on rebalance day -> False
    assert not should_trigger_right_side_refill(
        enabled=True,
        is_rebalance_day=True,
        current_regime_score=0.55,
        prev_5d_regime_score=0.25,
        target_equity_exposure=0.80,
        held_equity_weight=0.45,
        is_crash=False,
        drawdown_halted=False,
    )


def _make_signal(
    code: str,
    *,
    asset_type: AssetType,
    use_market_regime: bool,
    price: float,
    score: float,
    action: SignalAction,
) -> SignalResult:
    return SignalResult(
        code=code,
        name=code,
        asset_type=asset_type,
        trade_date="2024-09-30",
        mode="review",
        price=price,
        prev_close=price,
        change_pct=0.0,
        atr_raw=0.2,
        action=action,
        score=score,
        breakdown=FactorBreakdown(
            trend_score=score,
            pullback_score=score,
            volume_score=score,
            risk_score=score,
            total_score=score,
            reasons=[],
        ),
        risk=RiskEvaluation(can_buy_today=True, can_sell_today=True),
        use_market_regime=use_market_regime,
    )


def test_allocator_same_day_defensive_takeover_and_early_refill() -> None:
    cfg = load_config()
    cfg.strategy.enable_same_day_defensive_takeover = True
    cfg.strategy.same_day_defensive_min_freed_weight = 0.15
    cfg.strategy.enable_rank_hysteresis = False

    # Case 1: Non-rebalance day regime deleverage frees >= 30% -> defensive ETF buys same day
    eq_pos = Position(
        account="default",
        code="000001.SZ",
        name="000001.SZ",
        asset_type=AssetType.STOCK,
        total_shares=8000,
        available_shares=8000,
        avg_cost=10.0,
        last_price=10.0,
        market_value=80_000.0,
        entry_date="2024-09-01",
    )
    summary = AccountSummary(
        account="default",
        label="default",
        initial_capital=100_000.0,
        cash=20_000.0,
        market_value=80_000.0,
        total_equity=100_000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.80,
        positions=[eq_pos],
    )
    regime_bear = RegimeStatus(
        regime=MarketRegime.BEAR,
        benchmark_code="000300.SH",
        trade_date="2024-09-30",
        close=3500.0,
        ret_10d=-0.03,
        summary="bear",
        ma20=3600.0,
        ma60=3700.0,
        ret_20d=-0.06,
        max_total_exposure=0.35,
        buy_threshold=70.0,
        continuous_score=0.25,
    )
    sigs = [
        _make_signal("000001.SZ", asset_type=AssetType.STOCK, use_market_regime=True, price=10.0, score=50.0, action=SignalAction.HOLD),
        _make_signal("518880.SH", asset_type=AssetType.ETF, use_market_regime=False, price=5.0, score=75.0, action=SignalAction.BUY),
    ]
    orders = allocate_orders(
        signals=sigs,
        summary=summary,
        regime=regime_bear,
        config=cfg,
        fee_config=FeeConfig(),
        is_rebalance_day=False,
        early_refill_triggered=False,
        executable_only=True,
    )
    sell_codes = {o.code for o in orders if o.side == "SELL"}
    buy_codes = {o.code for o in orders if o.side == "BUY"}
    assert "000001.SZ" in sell_codes
    assert "518880.SH" in buy_codes

    # Case 2: Non-rebalance day with early_refill_triggered=True allows equity buy
    summary_cash = AccountSummary(
        account="default",
        label="default",
        initial_capital=100_000.0,
        cash=80_000.0,
        market_value=20_000.0,
        total_equity=100_000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.20,
        positions=[],
    )
    regime_bull = RegimeStatus(
        regime=MarketRegime.BULL,
        benchmark_code="000300.SH",
        trade_date="2024-09-30",
        close=4000.0,
        ret_10d=0.05,
        summary="bull",
        ma20=3800.0,
        ma60=3700.0,
        ret_20d=0.10,
        max_total_exposure=0.90,
        buy_threshold=60.0,
        continuous_score=0.80,
    )
    eq_sigs = [
        _make_signal("000002.SZ", asset_type=AssetType.STOCK, use_market_regime=True, price=10.0, score=85.0, action=SignalAction.BUY),
    ]
    orders_no_refill = allocate_orders(
        signals=eq_sigs,
        summary=summary_cash,
        regime=regime_bull,
        config=cfg,
        fee_config=FeeConfig(),
        is_rebalance_day=False,
        early_refill_triggered=False,
        executable_only=True,
    )
    orders_refill = allocate_orders(
        signals=eq_sigs,
        summary=summary_cash,
        regime=regime_bull,
        config=cfg,
        fee_config=FeeConfig(),
        is_rebalance_day=False,
        early_refill_triggered=True,
        executable_only=True,
    )
    assert all(o.side != "BUY" for o in orders_no_refill)
    assert any(o.code == "000002.SZ" and o.side == "BUY" for o in orders_refill)
