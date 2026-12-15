from __future__ import annotations

import pandas as pd

from astock_quant.config import AppConfig, FeeConfig, RiskProfile
from astock_quant.models import (
    AccountSummary,
    DrawdownGuardState,
    OrderPlan,
    RealtimeQuote,
    RegimeStatus,
    RiskEventRecord,
    SignalResult,
)
from astock_quant.portfolio.allocator_helpers import (
    _CAP_EXCEEDED_WAIT_WARNING,
    _INSUFFICIENT_LOT_CASH_WARNING,
    _NO_AVG_DOWN_REASON,
    _REGIME_FULL_WAIT_WARNING,
    _AllocContext,
    _FastRiskEvent,
    _allocate_target_additions,
    _calc_trim_sell_shares,
    _dedupe,
    _effective_rebalance_deadband,
    _enrich_plans_with_quotes,
    _format_deadband_reason,
    _order_sort_key,
    _position_pnl_pct,
    _record_risk_event,
    _ref_price,
    _resolve_style_regime,
)
from astock_quant.portfolio.allocator_buy_stages import (
    _run_step17_vol_budget_and_deadband,
    _run_step2_classify_signals,
    _run_step25_rank_entry_and_presize,
    _run_step3_greedy_placement,
)
from astock_quant.portfolio.allocator_sell_stages import (
    _run_step1_sells,
    _run_step12_rank_exit,
    _run_step15_regime_deleverage,
    _run_step152_vol_deleverage,
    _run_step155_defensive_trim,
    _run_step16_single_weight_trim,
)


def allocate_orders(
    signals: list[SignalResult],
    summary: AccountSummary,
    regime: RegimeStatus,
    config: AppConfig,
    fee_config: FeeConfig,
    profile: RiskProfile | None = None,
    style_regimes: dict[str, RegimeStatus] | None = None,
    corr_matrix: pd.DataFrame | None = None,
    drawdown_guard: DrawdownGuardState | None = None,
    *,
    cov_matrix: pd.DataFrame | None = None,
    industries: dict[str, str] | None = None,
    max_order_notionals: dict[str, float] | None = None,
    risk_events: list[RiskEventRecord] | None = None,
    quotes: dict[str, RealtimeQuote] | None = None,
    executable_only: bool = False,
    is_rebalance_day: bool = True,
    early_refill_triggered: bool = False,
    position_held_days: dict[str, int] | None = None,
    protected_codes: set[str] | None = None,
    rank_map_override: dict[str, int] | None = None,
    valid_eq_count_override: int | None = None,
    equity_ranked_count_override: int | None = None,
    has_equity_signals_override: bool | None = None,
) -> list[OrderPlan]:
    """Translate scored signals + risk checks into executable A-share OrderPlans."""
    active_profile = profile or config.active_risk_profile
    pos_map = {p.code: p for p in summary.positions}
    sig_map = {s.code: s for s in signals}
    equity_ranked = sorted(
        [s for s in signals if s.use_market_regime],
        key=lambda s: (-s.score, s.code),
    )
    rank_map: dict[str, int] = (
        rank_map_override
        if rank_map_override is not None
        else {s.code: idx for idx, s in enumerate(equity_ranked, start=1)}
    )
    equity_ranked_count = (
        int(equity_ranked_count_override)
        if equity_ranked_count_override is not None
        else len(equity_ranked)
    )
    use_rank_hyst = bool(getattr(config.strategy, "enable_rank_hysteresis", True))
    enter_rank_top_k = max(0, int(getattr(config.strategy, "enter_rank_top_k", 0)))
    exit_rank_top_k = max(0, int(getattr(config.strategy, "exit_rank_top_k", 0)))
    enter_rank_pct = getattr(config.strategy, "enter_rank_pct", None)
    exit_rank_pct = getattr(config.strategy, "exit_rank_pct", None)
    valid_eq_count = (
        int(valid_eq_count_override)
        if valid_eq_count_override is not None
        else sum(1 for s in equity_ranked if float(s.score) > 0.0)
    )
    if enter_rank_pct is not None and float(enter_rank_pct) > 0.0 and valid_eq_count > 0:
        enter_rank_top_k = max(1, int(round(valid_eq_count * float(enter_rank_pct))))
    if exit_rank_pct is not None and float(exit_rank_pct) > 0.0 and valid_eq_count > 0:
        exit_rank_top_k = max(enter_rank_top_k + 1, int(round(valid_eq_count * float(exit_rank_pct))))

    def_max_single = max(0.0, float(getattr(config.strategy, "defensive_etf_max_single_weight", active_profile.max_single_weight)))
    def_rollover_max_single = max(
        def_max_single,
        float(getattr(config.strategy, "defensive_etf_rollover_max_single_weight", 0.45)),
    )

    total_equity = float(summary.total_equity)
    if total_equity <= 0:
        inferred_mv = sum(
            p.total_shares * _ref_price(sig_map[p.code], p)
            if p.code in sig_map
            else p.total_shares * (p.last_price or p.avg_cost)
            for p in summary.positions
        )
        total_equity = max(0.0, float(summary.cash) + inferred_mv)

    style_by_bm: dict[str, RegimeStatus] = {}
    if style_regimes:
        for k, st_reg in style_regimes.items():
            style_by_bm[k] = st_reg
            if st_reg.benchmark_code:
                style_by_bm[st_reg.benchmark_code] = st_reg

    ctx = _AllocContext(
        signals=signals,
        summary=summary,
        regime=regime,
        config=config,
        fee_config=fee_config,
        active_profile=active_profile,
        style_regimes=style_regimes,
        style_by_bm=style_by_bm,
        corr_matrix=corr_matrix,
        drawdown_guard=drawdown_guard,
        cov_matrix=cov_matrix,
        industries=industries,
        max_order_notionals=max_order_notionals,
        risk_events=risk_events,
        quotes=quotes,
        fast_mode=bool(executable_only),
        is_rebalance_day=is_rebalance_day,
        early_refill_triggered=early_refill_triggered,
        position_held_days=position_held_days,
        protected_set=set(protected_codes or ()),
        pos_map=pos_map,
        sig_map=sig_map,
        equity_ranked=equity_ranked,
        rank_map=rank_map,
        equity_ranked_count=equity_ranked_count,
        max_pos=max(0, int(getattr(config.strategy, "max_positions", 0))),
        max_ind_pos=max(0, int(getattr(config.strategy, "max_positions_per_industry", 0))),
        use_rank_hyst=use_rank_hyst,
        enter_rank_top_k=enter_rank_top_k,
        exit_rank_top_k=exit_rank_top_k,
        min_hold_days=max(0, int(getattr(config.strategy, "min_holding_days", 0))),
        def_max_total=max(0.0, float(getattr(config.strategy, "defensive_etf_max_total_weight", 0.50))),
        def_max_single=def_max_single,
        enable_def_rollover=bool(getattr(config.strategy, "enable_defensive_budget_rollover", False)),
        def_rollover_max_single=def_rollover_max_single,
        eff_def_max_single=def_max_single,
        event_trade_date=str(regime.trade_date or (signals[0].trade_date if signals else "") or ""),
        total_equity=total_equity,
        regime_cap=max(0.0, float(regime.max_total_exposure)),
        has_equity_signals=(
            bool(has_equity_signals_override)
            if has_equity_signals_override is not None
            else any(s.use_market_regime for s in signals)
        ),
        projected_cash=float(summary.cash),
    )

    _run_step1_sells(ctx)
    _run_step12_rank_exit(ctx)
    _run_step15_regime_deleverage(ctx)
    _run_step152_vol_deleverage(ctx)
    _run_step155_defensive_trim(ctx)
    _run_step16_single_weight_trim(ctx)
    _run_step2_classify_signals(ctx)
    _run_step25_rank_entry_and_presize(ctx)
    _run_step17_vol_budget_and_deadband(ctx)
    _run_step3_greedy_placement(ctx)

    plans = ctx.plans
    if quotes:
        plans = _enrich_plans_with_quotes(plans, quotes, config)

    plans.sort(key=_order_sort_key)
    return plans


__all__ = [
    "_CAP_EXCEEDED_WAIT_WARNING",
    "_INSUFFICIENT_LOT_CASH_WARNING",
    "_NO_AVG_DOWN_REASON",
    "_REGIME_FULL_WAIT_WARNING",
    "_FastRiskEvent",
    "_allocate_target_additions",
    "_calc_trim_sell_shares",
    "_dedupe",
    "_effective_rebalance_deadband",
    "_format_deadband_reason",
    "_order_sort_key",
    "_position_pnl_pct",
    "_record_risk_event",
    "_ref_price",
    "_resolve_style_regime",
    "allocate_orders",
]
