from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.config import load_config
from astock_quant.models import (
    AccountSummary,
    AssetType,
    FactorBreakdown,
    InstrumentMeta,
    MarketRegime,
    OrderSide,
    Position,
    RegimeStatus,
    RiskEvaluation,
    RiskEventRecord,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.strategy.alpha_engine import AlphaEngine


def _make_signal(
    code: str,
    score: float,
    *,
    price: float = 10.0,
    action: SignalAction = SignalAction.BUY,
    can_buy: bool = True,
    can_sell: bool = True,
    use_market_regime: bool = True,
) -> SignalResult:
    return SignalResult(
        code=code,
        name=code,
        asset_type=AssetType.STOCK,
        trade_date="2026-06-01",
        mode="preclose",
        price=price,
        prev_close=price,
        change_pct=0.0,
        action=action,
        score=score,
        breakdown=FactorBreakdown(total_score=score),
        risk=RiskEvaluation(can_buy_today=can_buy, can_sell_today=can_sell),
        atr_raw=price * 0.02,
        use_market_regime=use_market_regime,
    )


def _make_pos(code: str, shares: int = 1000, price: float = 10.0) -> Position:
    return Position(
        account="paper",
        code=code,
        name=code,
        asset_type=AssetType.STOCK,
        total_shares=shares,
        available_shares=shares,
        avg_cost=price,
        last_price=price,
        market_value=shares * price,
        entry_date="2026-05-01",
    )


def _make_summary(cash: float, positions: list[Position]) -> AccountSummary:
    mv = sum(p.market_value for p in positions)
    eq = cash + mv
    return AccountSummary(
        account="paper",
        label="模拟盘",
        initial_capital=eq,
        cash=cash,
        market_value=mv,
        total_equity=eq,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=(mv / eq) if eq > 0 else 0.0,
        positions=positions,
    )


def _make_bull_regime() -> RegimeStatus:
    return RegimeStatus(
        trade_date="2026-06-01",
        benchmark_code="SH000300",
        regime=MarketRegime.BULL,
        close=4000.0,
        ma20=3900.0,
        ma60=3800.0,
        ret_10d=0.02,
        ret_20d=0.05,
        max_total_exposure=1.0,
        buy_threshold=60.0,
        summary="BULL",
    )


def test_min_swap_score_delta_1to1_greedy_pairing() -> None:
    cfg = load_config()
    cfg.strategy.enable_rank_hysteresis = True
    cfg.strategy.enter_rank_top_k = 3
    cfg.strategy.exit_rank_top_k = 4
    cfg.strategy.enter_rank_pct = None
    cfg.strategy.exit_rank_pct = None
    cfg.strategy.min_swap_score_delta = 10.0
    cfg.strategy.sell_score_threshold = 35.0
    cfg.strategy.min_holding_days = 0
    cfg.strategy.max_positions = 8

    # Raw rank order: C1(75, #1), C2(72, #2), S3(71, #3, HOLD), S4(70, #4, HOLD),
    #                 H2(68, #5, held), H1(60, #6, held), H0(30, #7, held < sell_score_th)
    signals = [
        _make_signal("SH600001", 75.0, action=SignalAction.BUY),
        _make_signal("SH600002", 72.0, action=SignalAction.BUY),
        _make_signal("SH600003", 71.0, action=SignalAction.HOLD),
        _make_signal("SH600004", 70.0, action=SignalAction.HOLD),
        _make_signal("SH600012", 68.0, action=SignalAction.HOLD),  # H2
        _make_signal("SH600011", 60.0, action=SignalAction.HOLD),  # H1
        _make_signal("SH600010", 30.0, action=SignalAction.HOLD),  # H0 (< 35.0)
    ]
    positions = [
        _make_pos("SH600010", 1000, 10.0),
        _make_pos("SH600011", 1000, 10.0),
        _make_pos("SH600012", 1000, 10.0),
    ]
    summary = _make_summary(cash=70000.0, positions=positions)
    events: list[RiskEventRecord] = []
    orders = allocate_orders(
        signals=signals,
        summary=summary,
        regime=_make_bull_regime(),
        config=cfg,
        fee_config=cfg.get_account_config("paper").fees,
        risk_events=events,
        is_rebalance_day=True,
    )
    rank_exits = {e.code for e in events if e.rule_name == "RANK_EXIT"}
    # H0 (<35.0) MUST exit without consuming replacement; H1 (60) pairs with C1 (75, delta=15>=10) -> exits;
    # H2 (68) pairs with C2 (72, delta=4<10) -> EXEMPT!
    assert "SH600010" in rank_exits
    assert "SH600011" in rank_exits
    assert "SH600012" not in rank_exits
    sell_codes = {o.code for o in orders if o.side == OrderSide.SELL and o.executable}
    assert sell_codes == {"SH600010", "SH600011"}


def test_filter_tradable_before_rank_entry_only_and_safety_floor() -> None:
    cfg = load_config()
    cfg.strategy.enable_rank_hysteresis = True
    cfg.strategy.enter_rank_top_k = 2
    cfg.strategy.exit_rank_top_k = 5
    cfg.strategy.enter_rank_pct = None
    cfg.strategy.exit_rank_pct = None
    cfg.strategy.max_positions = 8
    cfg.strategy.max_positions_per_industry = 1
    cfg.strategy.min_holding_days = 0
    profile = cfg.active_risk_profile.model_copy(update={"max_single_weight": 0.25})

    signals = [
        _make_signal("SH600519", 95.0, price=500.0, action=SignalAction.BUY),   # S1: 1-lot exceeds cap
        _make_signal("SH600036", 90.0, price=10.0, action=SignalAction.BUY),    # S2: industry cap
        _make_signal("SH600000", 85.0, price=10.0, action=SignalAction.HOLD),   # H_bank
        _make_signal("SH600101", 80.0, price=10.0, action=SignalAction.BUY),    # S3: tradable #1
        _make_signal("SH600102", 78.0, price=10.0, action=SignalAction.BUY),    # S4: tradable #2
        _make_signal("SH600999", 50.0, price=10.0, action=SignalAction.HOLD),   # H_weak (raw rank #6 > 5)
        _make_signal("SH600103", 45.0, price=10.0, action=SignalAction.BUY),    # S5 (raw rank #7 > 5)
    ]
    positions = [
        _make_pos("SH600000", 1000, 10.0),
        _make_pos("SH600999", 1000, 10.0),
    ]
    summary = _make_summary(cash=80000.0, positions=positions)
    industries = {
        "SH600519": "食品饮料",
        "SH600036": "银行",
        "SH600000": "银行",
        "SH600101": "电子",
        "SH600102": "医药",
        "SH600999": "煤炭",
        "SH600103": "汽车",
    }

    # 1. Default (False): S3 & S4 blocked by RANK_ENTER_FILTER (raw rank 4, 5 > enter_rank_top_k=2)
    cfg.strategy.filter_tradable_before_rank = False
    events_off: list[RiskEventRecord] = []
    orders_off = allocate_orders(
        signals=signals,
        summary=summary,
        regime=_make_bull_regime(),
        config=cfg,
        fee_config=cfg.get_account_config("paper").fees,
        profile=profile,
        industries=industries,
        risk_events=events_off,
        is_rebalance_day=True,
    )
    buy_codes_off = {o.code for o in orders_off if o.side == OrderSide.BUY and o.executable}
    assert buy_codes_off == set()

    # 2. Enabled (True): S1 & S2 filtered structurally, S3 & S4 promoted to tradable Top-2 and bought;
    #    S5 still blocked by safety floor (raw rank 7 > 5); H_weak still exits by raw rank (6 > 5).
    cfg.strategy.filter_tradable_before_rank = True
    events_on: list[RiskEventRecord] = []
    orders_on = allocate_orders(
        signals=signals,
        summary=summary,
        regime=_make_bull_regime(),
        config=cfg,
        fee_config=cfg.get_account_config("paper").fees,
        profile=profile,
        industries=industries,
        risk_events=events_on,
        is_rebalance_day=True,
    )
    buy_codes_on = {o.code for o in orders_on if o.side == OrderSide.BUY and o.executable}
    assert buy_codes_on == {"SH600101", "SH600102"}
    assert any(e.code == "SH600519" and e.rule_name == "ONE_LOT_EXCEEDS_CAP" for e in events_on)
    assert any(e.code == "SH600036" and e.rule_name == "INDUSTRY_COUNT_CAP" for e in events_on)
    assert any(e.code == "SH600103" and e.rule_name == "RANK_ENTER_FILTER" for e in events_on)
    assert any(e.code == "SH600999" and e.rule_name == "RANK_EXIT" for e in events_on)


def test_vol_targeting_active_deleverage_toggle() -> None:
    cfg = load_config()
    cfg.strategy.enable_vol_targeting = True
    cfg.strategy.enable_rank_hysteresis = False
    cfg.strategy.enable_single_weight_trim = False
    cfg.strategy.deleverage_deadband = 0.05
    profile = cfg.active_risk_profile.model_copy(
        update={"target_annual_vol": 0.15, "max_single_weight": 0.80}
    )

    daily_var = (0.45 ** 2) / 252.0
    cov = pd.DataFrame(
        [[daily_var, 0.0], [0.0, daily_var]],
        index=["SH600001", "SH600002"],
        columns=["SH600001", "SH600002"],
    )
    signals = [
        _make_signal("SH600001", 75.0, price=10.0, action=SignalAction.HOLD),
        _make_signal("SH600002", 80.0, price=10.0, action=SignalAction.BUY),
    ]
    summary = _make_summary(cash=30000.0, positions=[_make_pos("SH600001", 7000, 10.0)])

    # Active deleverage = True -> emits VOL_TARGET_DELEVERAGE sell
    cfg.strategy.vol_targeting_active_deleverage = True
    events_on: list[RiskEventRecord] = []
    allocate_orders(
        signals=signals,
        summary=summary,
        regime=_make_bull_regime(),
        config=cfg,
        fee_config=cfg.get_account_config("paper").fees,
        profile=profile,
        cov_matrix=cov,
        risk_events=events_on,
        is_rebalance_day=True,
    )
    assert any(e.rule_name == "VOL_TARGET_DELEVERAGE" for e in events_on)

    # Active deleverage = False -> NO VOL_TARGET_DELEVERAGE sell, but VOL_TARGETING still scales new buy budget
    cfg.strategy.vol_targeting_active_deleverage = False
    events_off: list[RiskEventRecord] = []
    orders_off = allocate_orders(
        signals=signals,
        summary=summary,
        regime=_make_bull_regime(),
        config=cfg,
        fee_config=cfg.get_account_config("paper").fees,
        profile=profile,
        cov_matrix=cov,
        risk_events=events_off,
        is_rebalance_day=True,
    )
    assert not any(e.rule_name == "VOL_TARGET_DELEVERAGE" for e in events_off)
    assert any(e.rule_name == "VOL_TARGETING" for e in events_off)
    assert not any(o.side == OrderSide.SELL and o.executable for o in orders_off)


def test_family_neutralize_strength_override() -> None:
    rng = np.random.default_rng(42)
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-10-01", periods=90)]
    codes = [f"SH6000{i:02d}" for i in range(1, 13)]
    items = [
        WatchlistItem(code=c, name=c, asset_type=AssetType.STOCK, use_market_regime=True)
        for c in codes
    ]
    industries = {
        c: ("科技" if idx < 6 else "消费")
        for idx, c in enumerate(codes)
    }
    instruments = {
        c: InstrumentMeta(
            code=c,
            name=c,
            asset_type=AssetType.STOCK,
            industry=industries[c],
            float_mv=1e10 * (idx + 1),
        )
        for idx, c in enumerate(codes)
    }
    bars_by_code: dict[str, pd.DataFrame] = {}
    for idx, c in enumerate(codes):
        drift = 0.008 if industries[c] == "科技" else -0.004
        rets = drift + rng.normal(0.0, 0.015, size=len(dates))
        close = 10.0 * np.cumprod(1.0 + rets)
        open_ = close * (1.0 + rng.normal(0.0, 0.003, size=len(dates)))
        high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.008, size=len(dates))))
        low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.008, size=len(dates))))
        vol = rng.uniform(1e6, 5e6, size=len(dates)) * (idx + 1)
        amt = vol * close
        bars_by_code[c] = pd.DataFrame(
            {
                "trade_date": dates,
                "adj_open": open_,
                "adj_high": high,
                "adj_low": low,
                "adj_close": close,
                "volume": vol,
                "amount": amt,
                "is_suspended": False,
            }
        )

    cfg_base = load_config()
    cfg_base.strategy.neutralize_strength = 0.70
    cfg_base.strategy.family_neutralize_strength = {}
    panel_base = AlphaEngine(cfg_base).compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        instruments_by_code=instruments,
        scoring_mode="alpha_static",
    )

    cfg_override = load_config()
    cfg_override.strategy.neutralize_strength = 0.70
    cfg_override.strategy.family_neutralize_strength = {"trend_quality": 0.0}
    panel_ov = AlphaEngine(cfg_override).compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        instruments_by_code=instruments,
        scoring_mode="alpha_static",
    )

    tq_diff = (panel_base.family_z["trend_quality"] - panel_ov.family_z["trend_quality"]).abs().max().max()
    vp_diff = (
        (panel_base.family_z["volume_price_alpha"] - panel_ov.family_z["volume_price_alpha"])
        .abs()
        .max()
        .max()
    )
    assert tq_diff > 1e-3
    assert vp_diff < 1e-12
