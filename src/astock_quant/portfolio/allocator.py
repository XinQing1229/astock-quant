from __future__ import annotations

from dataclasses import dataclass
import math

import pandas as pd

from astock_quant.config import AppConfig, FeeConfig, RiskProfile
from astock_quant.data.symbol import (
    LotRule,
    default_limit_pct,
    default_style_benchmark,
    default_use_market_regime,
    resolve_lot_rule,
    round_buy_shares,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    DrawdownGuardState,
    MarketRegime,
    OrderPlan,
    OrderSide,
    Position,
    RealtimeQuote,
    RegimeStatus,
    RiskEventRecord,
    SignalAction,
    SignalResult,
)
from astock_quant.portfolio.fees import calculate_fees, max_affordable_shares
from astock_quant.portfolio.risk_model import (
    compute_correlated_cluster_weight,
    compute_correlation_discounts,
    compute_effective_vol_cap,
)
from astock_quant.core.limit_price import compute_suggested_limit_price

_NO_AVG_DOWN_REASON = "触发浮亏禁补仓护栏，暂不加仓"
_INSUFFICIENT_LOT_CASH_WARNING = "可用现金不足买入1手(100股)"
_CAP_EXCEEDED_WAIT_WARNING = "1手金额超出单标的/组合仓位上限，暂不开仓"
_REGIME_FULL_WAIT_WARNING = "当前大盘仓位上限已满，暂不开仓"


def _calc_trim_sell_shares(
    desired_sell_value: float,
    price: float,
    total_shares: int,
    available_shares: int,
    lot_rule: LotRule,
) -> int:
    step = max(1, int(lot_rule.sell_step))
    lots_needed = math.ceil(max(0.0, (desired_sell_value / price) - 1e-9) / float(step))
    sell_shares = min(available_shares, lots_needed * step)
    if total_shares - sell_shares < lot_rule.min_buy_shares and available_shares == total_shares:
        sell_shares = available_shares
    return sell_shares


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(x for x in items if x))


def _ref_price(signal: SignalResult, pos: Position | None) -> float:
    if signal.price > 0:
        return float(signal.price)
    if pos is not None:
        if pos.last_price > 0:
            return float(pos.last_price)
        if pos.avg_cost > 0:
            return float(pos.avg_cost)
    return 0.0


def _position_pnl_pct(pos: Position, ref_price: float) -> float:
    if pos.avg_cost > 0 and ref_price > 0:
        return (ref_price - pos.avg_cost) / pos.avg_cost
    if pos.unrealized_pnl_pct != 0.0:
        return float(pos.unrealized_pnl_pct)
    return 0.0


def _effective_rebalance_deadband(sig: SignalResult, config: AppConfig) -> float:
    if sig.asset_type == AssetType.ETF and config.strategy.etf_rebalance_deadband is not None:
        return max(0.0, float(config.strategy.etf_rebalance_deadband))
    return max(0.0, float(config.strategy.rebalance_deadband))


def _format_deadband_reason(deadband: float) -> str:
    pct = deadband * 100.0
    if abs(pct - round(pct)) < 1e-6:
        pct_str = f"{int(round(pct))}%"
    else:
        pct_str = f"{pct:.1f}%"
    return f"调仓幅度低于{pct_str}防抖阈值，维持持仓省手续费"


@dataclass(slots=True)
class _FastRiskEvent:
    trade_date: str
    code: str
    rule_name: str
    action_taken: str
    ref_price: float = 0.0
    notional_amount: float = 0.0
    detail: str = ""

    def model_dump(self) -> dict[str, object]:
        return {
            "trade_date": self.trade_date,
            "code": self.code,
            "rule_name": self.rule_name,
            "action_taken": self.action_taken,
            "ref_price": self.ref_price,
            "notional_amount": self.notional_amount,
            "detail": self.detail,
        }


def _record_risk_event(
    risk_events: list[RiskEventRecord] | None,
    *,
    trade_date: str,
    code: str,
    rule_name: str,
    action_taken: str,
    ref_price: float = 0.0,
    notional_amount: float = 0.0,
    detail: str = "",
    fast_construct: bool = False,
) -> None:
    if risk_events is None:
        return
    if fast_construct:
        risk_events.append(
            _FastRiskEvent(
                trade_date=trade_date,
                code=code,
                rule_name=rule_name,
                action_taken=action_taken,
                ref_price=round(float(ref_price), 4),
                notional_amount=round(float(notional_amount), 2),
                detail=detail,
            )  # type: ignore[arg-type]
        )
        return
    risk_events.append(
        RiskEventRecord(
            trade_date=trade_date,
            code=code,
            rule_name=rule_name,
            action_taken=action_taken,
            ref_price=round(float(ref_price), 4),
            notional_amount=round(float(notional_amount), 2),
            detail=detail,
        )
    )


def _allocate_target_additions(
    candidates: list[SignalResult],
    current_weights: dict[str, float],
    max_single_weight: float,
    regime_add_budget: float,
    overall_add_budget: float,
    corr_discounts: dict[str, float] | None = None,
) -> dict[str, float]:
    """Water-fill score/ATR target weight additions under single-symbol, regime, and overall caps."""
    if not candidates or overall_add_budget <= 1e-9:
        return {c.code: 0.0 for c in candidates}

    raw_weights: dict[str, float] = {}
    rem_headroom: dict[str, float] = {}
    use_regime_map: dict[str, bool] = {}

    for sig in candidates:
        atr_pct = (sig.atr_raw / sig.price) if (sig.atr_raw > 0 and sig.price > 0) else 0.03
        disc = corr_discounts.get(sig.code, 1.0) if corr_discounts else 1.0
        raw_weights[sig.code] = (max(sig.score, 1.0) / max(atr_pct, 0.015)) * disc
        rem_headroom[sig.code] = max(0.0, max_single_weight - current_weights.get(sig.code, 0.0)) * disc
        use_regime_map[sig.code] = bool(sig.use_market_regime)

    allocated: dict[str, float] = {c.code: 0.0 for c in candidates}
    remaining_overall = max(0.0, overall_add_budget)
    remaining_regime = max(0.0, min(regime_add_budget, overall_add_budget))

    active = [
        c.code
        for c in candidates
        if rem_headroom[c.code] > 1e-9 and (not use_regime_map[c.code] or remaining_regime > 1e-9)
    ]

    while active and remaining_overall > 1e-9:
        sum_raw = sum(raw_weights[code] for code in active)
        if sum_raw <= 0:
            break

        tentative = {code: remaining_overall * (raw_weights[code] / sum_raw) for code in active}
        alpha = 1.0

        for code in active:
            if tentative[code] > 1e-12:
                alpha = min(alpha, rem_headroom[code] / tentative[code])

        regime_tentative_sum = sum(tentative[code] for code in active if use_regime_map[code])
        if regime_tentative_sum > 1e-12:
            alpha = min(alpha, remaining_regime / regime_tentative_sum)

        if alpha <= 1e-12:
            break

        for code in active:
            inc = alpha * tentative[code]
            allocated[code] += inc
            rem_headroom[code] = max(0.0, rem_headroom[code] - inc)
            remaining_overall = max(0.0, remaining_overall - inc)
            if use_regime_map[code]:
                remaining_regime = max(0.0, remaining_regime - inc)

        active = [
            code
            for code in active
            if rem_headroom[code] > 1e-9 and (not use_regime_map[code] or remaining_regime > 1e-9)
        ]

    return allocated


def _order_sort_key(plan: OrderPlan) -> tuple[int, float, str]:
    if plan.action == SignalAction.SELL and plan.executable:
        bucket = 0
    elif plan.action == SignalAction.SELL and not plan.executable:
        bucket = 1
    elif plan.action == SignalAction.BUY and plan.executable:
        bucket = 2
    elif plan.action == SignalAction.HOLD:
        bucket = 3
    else:
        bucket = 4
    return (bucket, -plan.score, plan.code)


def _resolve_style_regime(
    code: str,
    asset_type: object,
    name: str,
    sig: SignalResult | None,
    style_by_bm: dict[str, RegimeStatus],
    config: AppConfig,
) -> tuple[str, RegimeStatus | None]:
    if not style_by_bm:
        return "", None
    bm_code = (sig.benchmark_code if sig is not None and sig.benchmark_code else "") or default_style_benchmark(
        code, asset_type, name, config.market.style_benchmarks
    )
    return bm_code, style_by_bm.get(bm_code)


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
    protected_set = set(protected_codes or ())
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
    max_pos = max(0, int(getattr(config.strategy, "max_positions", 0)))
    max_ind_pos = max(0, int(getattr(config.strategy, "max_positions_per_industry", 0)))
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
    min_hold_days = max(0, int(getattr(config.strategy, "min_holding_days", 0)))
    def_max_total = max(0.0, float(getattr(config.strategy, "defensive_etf_max_total_weight", 0.50)))
    def_max_single = max(0.0, float(getattr(config.strategy, "defensive_etf_max_single_weight", active_profile.max_single_weight)))
    enable_def_rollover = bool(getattr(config.strategy, "enable_defensive_budget_rollover", False))
    def_rollover_max_single = max(
        def_max_single,
        float(getattr(config.strategy, "defensive_etf_rollover_max_single_weight", 0.45)),
    )
    eff_def_max_single = def_max_single
    event_trade_date = str(regime.trade_date or (signals[0].trade_date if signals else "") or "")
    fast_mode = bool(executable_only)

    def _make_exec_plan(**kw: Any) -> OrderPlan:
        if fast_mode:
            return OrderPlan.model_construct(
                reasons=[],
                warnings=[],
                suggested_limit_price=None,
                bid1_price=None,
                ask1_price=None,
                spread_bps=None,
                limit_price_note="",
                **kw,
            )
        return OrderPlan(**kw)

    total_equity = float(summary.total_equity)
    if total_equity <= 0:
        inferred_mv = sum(
            p.total_shares * _ref_price(sig_map[p.code], p)
            if p.code in sig_map
            else p.total_shares * (p.last_price or p.avg_cost)
            for p in summary.positions
        )
        total_equity = max(0.0, float(summary.cash) + inferred_mv)

    projected_cash = float(summary.cash)
    plans: list[OrderPlan] = []
    handled_codes: set[str] = set()
    sell_weight_used = 0.0

    # Track post-sell held weights for exposure budgeting (including unsignaled holdings).
    post_sell_weights: dict[str, float] = {}
    post_sell_use_regime: dict[str, bool] = {}

    for pos in summary.positions:
        if pos.code not in sig_map:
            px = pos.last_price if pos.last_price > 0 else pos.avg_cost
            post_sell_weights[pos.code] = (pos.total_shares * px / total_equity) if total_equity > 0 else 0.0
            post_sell_use_regime[pos.code] = default_use_market_regime(pos.code, pos.asset_type)

    # ---------- Step 1: Sells first ----------
    for sig in signals:
        if sig.action != SignalAction.SELL or sig.code not in pos_map:
            continue

        pos = pos_map[sig.code]
        price = _ref_price(sig, pos)
        current_mv = pos.total_shares * price
        current_weight = (current_mv / total_equity) if total_equity > 0 else 0.0
        can_sell = bool(sig.risk.can_sell_today) and pos.available_shares > 0

        if sig.risk.hard_stop_triggered:
            sell_rule = "HARD_STOP"
        elif sig.risk.trailing_stop_triggered:
            sell_rule = "TRAILING_STOP"
        elif sig.risk.time_stop_triggered:
            sell_rule = "TIME_STOP"
        else:
            sell_rule = "SIGNAL_SELL"

        # Non-rebalance days execute ONLY protective risk stops (HARD/TRAILING/TIME_STOP).
        if not is_rebalance_day and sell_rule == "SIGNAL_SELL":
            continue

        if can_sell:
            sell_shares = pos.available_shares
            target_shares = pos.total_shares - sell_shares
            delta_shares = -sell_shares
            est_gross = round(sell_shares * price, 2)
            est_fee = calculate_fees(sig.asset_type, OrderSide.SELL, est_gross, fee_config).total_fee
            est_net_cash = round(est_gross - est_fee, 2)
            projected_cash = round(projected_cash + est_net_cash, 2)
            target_weight = (target_shares * price / total_equity) if total_equity > 0 else 0.0
            sold_weight = max(0.0, current_weight - target_weight)
            sell_weight_used += sold_weight

            if fast_mode:
                plans.append(
                    _make_exec_plan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=sig.score,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=target_shares,
                        delta_shares=delta_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=target_weight,
                        executable=True,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
                _record_risk_event(
                    risk_events,
                    trade_date=sig.trade_date or event_trade_date,
                    code=sig.code,
                    rule_name=sell_rule,
                    action_taken="FORCE_SELL",
                    ref_price=price,
                    notional_amount=est_gross,
                    detail="",
                    fast_construct=True,
                )
            else:
                reasons = _dedupe(list(sig.breakdown.reasons))
                warnings = _dedupe(list(sig.risk.warnings))
                if target_shares > 0:
                    warnings = _dedupe([*warnings, "部分仓位受T+1锁定，本次仅卖出可用股数"])
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=sig.score,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=target_shares,
                        delta_shares=delta_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=target_weight,
                        executable=True,
                        reasons=reasons,
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
                _record_risk_event(
                    risk_events,
                    trade_date=sig.trade_date or event_trade_date,
                    code=sig.code,
                    rule_name=sell_rule,
                    action_taken="FORCE_SELL",
                    ref_price=price,
                    notional_amount=est_gross,
                    detail="；".join(reasons[:2]),
                )
            if target_shares > 0:
                post_sell_weights[sig.code] = target_weight
                post_sell_use_regime[sig.code] = bool(sig.use_market_regime)
        else:
            if not fast_mode:
                reasons = _dedupe(list(sig.breakdown.reasons))
                warnings = _dedupe(list(sig.risk.warnings))
                block_warnings = _dedupe([*sig.risk.block_reasons, *warnings])
                if pos.available_shares <= 0 and not any("T+1" in w for w in block_warnings):
                    block_warnings.append("今日买入受T+1锁定，暂不可卖出")
                if not block_warnings:
                    block_warnings.append("受跌停/停牌或风控限制，当前不可卖出")

                # Blocked sell does NOT credit cash to projected_cash and retains portfolio weight.
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=sig.score,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=pos.total_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=reasons,
                        warnings=block_warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            post_sell_weights[sig.code] = current_weight
            post_sell_use_regime[sig.code] = bool(sig.use_market_regime)

        handled_codes.add(sig.code)

    # Populate remaining held weights for Step 1.5 / 1.6 active de-leveraging
    for pos in summary.positions:
        if pos.code in handled_codes:
            continue
        sig = sig_map.get(pos.code)
        px = (
            _ref_price(sig, pos)
            if sig is not None
            else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
        )
        post_sell_weights[pos.code] = (pos.total_shares * px / total_equity) if total_equity > 0 else 0.0
        post_sell_use_regime[pos.code] = (
            bool(sig.use_market_regime)
            if sig is not None
            else default_use_market_regime(pos.code, pos.asset_type)
        )

    style_by_bm: dict[str, RegimeStatus] = {}
    if style_regimes:
        for k, st_reg in style_regimes.items():
            style_by_bm[k] = st_reg
            if st_reg.benchmark_code:
                style_by_bm[st_reg.benchmark_code] = st_reg

    def _emit_deleverage_sell(
        pos: Position,
        sig: SignalResult | None,
        sell_shares: int,
        can_sell: bool,
        price: float,
        current_weight: float,
        reason_text: str,
    ) -> float:
        nonlocal projected_cash
        if can_sell and sell_shares > 0:
            target_shares = pos.total_shares - sell_shares
            delta_shares = -sell_shares
            est_gross = round(sell_shares * price, 2)
            est_fee = calculate_fees(pos.asset_type, OrderSide.SELL, est_gross, fee_config).total_fee
            est_net_cash = round(est_gross - est_fee, 2)
            projected_cash = round(projected_cash + est_net_cash, 2)
            target_weight = (target_shares * price / total_equity) if total_equity > 0 else 0.0

            if fast_mode:
                plans.append(
                    _make_exec_plan(
                        code=pos.code,
                        name=pos.name,
                        asset_type=pos.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=sig.score if sig is not None else 0.0,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=target_shares,
                        delta_shares=delta_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=target_weight,
                        executable=True,
                        hard_stop_price=sig.risk.hard_stop_price if sig is not None else None,
                        trailing_stop_price=sig.risk.trailing_stop_price if sig is not None else None,
                        next_buy_trigger_price=sig.next_buy_trigger_price if sig is not None else None,
                        next_sell_trigger_price=sig.next_sell_trigger_price if sig is not None else None,
                    )
                )
            else:
                base_reasons = list(sig.breakdown.reasons) if sig is not None else []
                base_warnings = list(sig.risk.warnings) if sig is not None else []
                reasons = _dedupe([*base_reasons, reason_text])
                warnings = _dedupe(base_warnings)
                if target_shares > 0 and pos.available_shares < pos.total_shares:
                    warnings = _dedupe([*warnings, "部分仓位受T+1锁定，本次仅卖出可用股数"])
                plans.append(
                    OrderPlan(
                        code=pos.code,
                        name=pos.name,
                        asset_type=pos.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=sig.score if sig is not None else 0.0,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=target_shares,
                        delta_shares=delta_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=target_weight,
                        executable=True,
                        reasons=reasons,
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price if sig is not None else None,
                        trailing_stop_price=sig.risk.trailing_stop_price if sig is not None else None,
                        next_buy_trigger_price=sig.next_buy_trigger_price if sig is not None else None,
                        next_sell_trigger_price=sig.next_sell_trigger_price if sig is not None else None,
                    )
                )
            post_sell_weights[pos.code] = target_weight
            handled_codes.add(pos.code)
            return max(0.0, current_weight - target_weight)

        if not fast_mode:
            base_reasons = list(sig.breakdown.reasons) if sig is not None else []
            base_warnings = list(sig.risk.warnings) if sig is not None else []
            reasons = _dedupe([*base_reasons, reason_text])
            block_list = list(sig.risk.block_reasons) if sig is not None else []
            block_warnings = _dedupe([*block_list, *base_warnings])
            if pos.available_shares <= 0 and not any("T+1" in w for w in block_warnings):
                block_warnings.append("今日买入受T+1锁定，暂不可卖出")
            if not block_warnings:
                block_warnings.append("受跌停/停牌或风控限制，当前不可卖出")

            plans.append(
                OrderPlan(
                    code=pos.code,
                    name=pos.name,
                    asset_type=pos.asset_type,
                    action=SignalAction.SELL,
                    side=OrderSide.SELL,
                    score=sig.score if sig is not None else 0.0,
                    current_shares=pos.total_shares,
                    available_shares=pos.available_shares,
                    target_shares=pos.total_shares,
                    delta_shares=0,
                    ref_price=price,
                    est_gross_amount=0.0,
                    est_fee=0.0,
                    est_net_cash=0.0,
                    current_weight=current_weight,
                    target_weight=current_weight,
                    executable=False,
                    reasons=reasons,
                    warnings=block_warnings,
                    hard_stop_price=sig.risk.hard_stop_price if sig is not None else None,
                    trailing_stop_price=sig.risk.trailing_stop_price if sig is not None else None,
                    next_buy_trigger_price=sig.next_buy_trigger_price if sig is not None else None,
                    next_sell_trigger_price=sig.next_sell_trigger_price if sig is not None else None,
                )
            )
        post_sell_weights[pos.code] = current_weight
        handled_codes.add(pos.code)
        return 0.0

    # ---------- Step 1.2: Rank Hysteresis Exit (rebalance days only, equity pool, min_holding_days) ----------
    min_swap_delta = max(0.0, float(getattr(config.strategy, "min_swap_score_delta", 0.0)))
    sell_score_th = float(getattr(config.strategy, "sell_score_threshold", 35.0))
    filter_tradable_entry = bool(getattr(config.strategy, "filter_tradable_before_rank", False))
    if (
        is_rebalance_day
        and use_rank_hyst
        and exit_rank_top_k > 0
        and equity_ranked_count > exit_rank_top_k
    ):
        rank_exit_candidates: list[tuple[Position, int, float]] = []
        for pos in sorted(summary.positions, key=lambda p: p.code):
            if pos.code in handled_codes or pos.total_shares <= 0:
                continue
            if not post_sell_use_regime.get(pos.code, True):
                continue
            if position_held_days is not None and min_hold_days > 0:
                if position_held_days.get(pos.code, 0) < min_hold_days:
                    continue
            rank = rank_map.get(pos.code)
            if rank is None or rank <= exit_rank_top_k:
                continue
            sig = sig_map.get(pos.code)
            h_score = float(sig.score) if sig is not None else 0.0
            rank_exit_candidates.append((pos, rank, h_score))

        replacements: list[SignalResult] = []
        rep_idx = 0
        if min_swap_delta > 0.0 and rank_exit_candidates:
            rank_exit_candidates.sort(key=lambda item: (item[2], item[0].code))
            cur_held_codes = {c for c, w in post_sell_weights.items() if w > 1e-9}
            cur_ind_counts: dict[str, int] = {}
            if industries:
                for c in cur_held_codes:
                    ind_v = str(industries.get(c, "") or "").strip()
                    if ind_v:
                        cur_ind_counts[ind_v] = cur_ind_counts.get(ind_v, 0) + 1
            halt_buys = drawdown_guard is not None and drawdown_guard.halt_new_buys
            if not halt_buys:
                for s in equity_ranked:
                    if s.code in cur_held_codes or s.code in handled_codes or s.code in protected_set:
                        continue
                    if s.action != SignalAction.BUY or not s.risk.can_buy_today:
                        continue
                    if style_by_bm:
                        _, st_reg = _resolve_style_regime(
                            s.code, s.asset_type, s.name, s, style_by_bm, config
                        )
                        if st_reg is not None and (
                            st_reg.regime == MarketRegime.CRASH or st_reg.max_total_exposure <= 1e-9
                        ):
                            continue
                    raw_r = rank_map.get(s.code, 999999)
                    if filter_tradable_entry:
                        if exit_rank_top_k > 0 and raw_r > exit_rank_top_k:
                            continue
                    else:
                        if enter_rank_top_k > 0 and raw_r > enter_rank_top_k:
                            continue
                    px_s = _ref_price(s, None)
                    rule_s = resolve_lot_rule(s.code, s.asset_type)
                    one_lot_w = (float(rule_s.min_buy_shares) * px_s / total_equity) if (px_s > 0.0 and total_equity > 0.0) else 0.0
                    if one_lot_w > active_profile.max_single_weight + 1e-9:
                        continue
                    ind_s = str(industries.get(s.code, "") or "").strip() if industries else ""
                    if max_ind_pos > 0 and ind_s and cur_ind_counts.get(ind_s, 0) >= max_ind_pos:
                        continue
                    replacements.append(s)
                    if filter_tradable_entry and enter_rank_top_k > 0 and len(replacements) >= enter_rank_top_k:
                        break

        for pos, rank, h_score in rank_exit_candidates:
            if min_swap_delta > 0.0 and h_score >= sell_score_th:
                if rep_idx >= len(replacements):
                    break
                delta = float(replacements[rep_idx].score) - h_score
                if delta < min_swap_delta:
                    break
                rep_idx += 1
            sig = sig_map.get(pos.code)
            price = _ref_price(sig, pos) if sig is not None else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
            current_weight = post_sell_weights.get(pos.code, 0.0)
            can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
            reason_text = f"全池排名跌出缓冲线(第{rank}名 > Top{exit_rank_top_k})，执行排名轮出"
            sell_shares = pos.available_shares if can_sell else 0
            sold_weight = _emit_deleverage_sell(
                pos=pos,
                sig=sig,
                sell_shares=sell_shares,
                can_sell=can_sell and sell_shares > 0,
                price=price,
                current_weight=current_weight,
                reason_text=reason_text,
            )
            if can_sell and sell_shares > 0:
                sell_weight_used += sold_weight
                _record_risk_event(
                    risk_events,
                    trade_date=(sig.trade_date if sig is not None else "") or event_trade_date,
                    code=pos.code,
                    rule_name="RANK_EXIT",
                    action_taken="FORCE_SELL",
                    ref_price=price,
                    notional_amount=round(sell_shares * price, 2),
                    detail=reason_text,
                )

    # ---------- Step 1.5: Style Bucket & Primary Regime De-leveraging ----------
    deleverage_freed_weight = 0.0
    if style_by_bm:
        bucket_groups: dict[str, list[Position]] = {}
        bucket_regimes: dict[str, RegimeStatus] = {}
        for pos in summary.positions:
            if pos.code in handled_codes or pos.total_shares <= 0:
                continue
            if not post_sell_use_regime.get(pos.code, True):
                continue
            sig = sig_map.get(pos.code)
            bm_code, st_reg = _resolve_style_regime(
                pos.code, pos.asset_type, pos.name, sig, style_by_bm, config
            )
            if st_reg is None:
                continue
            bucket_groups.setdefault(bm_code, []).append(pos)
            bucket_regimes[bm_code] = st_reg

        for bm_code in sorted(bucket_groups):
            st_reg = bucket_regimes[bm_code]
            group_positions = bucket_groups[bm_code]
            is_style_crash = (st_reg.regime == MarketRegime.CRASH) or (st_reg.max_total_exposure <= 1e-9)
            if not config.strategy.enable_style_bucket_caps and not (
                is_style_crash and st_reg.max_total_exposure <= 1e-9
            ):
                continue

            bucket_cap = max(0.0, float(st_reg.max_total_exposure))
            bucket_weight = sum(post_sell_weights.get(p.code, 0.0) for p in group_positions)
            bucket_excess = bucket_weight - bucket_cap
            eff_deadband = (
                config.strategy.deleverage_deadband
                if is_rebalance_day
                else max(config.strategy.deleverage_deadband, 0.15)
            )
            should_trim_bucket = (is_style_crash and bucket_excess > 1e-6) or (
                bucket_excess > eff_deadband
            )
            if not should_trim_bucket or bucket_excess <= 1e-6:
                continue

            group_positions.sort(
                key=lambda p: (sig_map[p.code].score if p.code in sig_map else 0.0, p.code)
            )
            for pos in group_positions:
                if bucket_excess <= 1e-6:
                    break
                sig = sig_map.get(pos.code)
                price = (
                    _ref_price(sig, pos)
                    if sig is not None
                    else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
                )
                current_weight = post_sell_weights.get(pos.code, 0.0)
                can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
                if is_style_crash:
                    reason_text = (
                        f"风格基准({bm_code})处于极端下跌(CRASH，上限 {bucket_cap:.0%})，主动降仓控风险"
                    )
                else:
                    reason_text = (
                        f"风格基准({bm_code})仓位超限(上限 {bucket_cap:.0%})，主动减仓控风险"
                    )

                if not can_sell:
                    _emit_deleverage_sell(
                        pos=pos,
                        sig=sig,
                        sell_shares=0,
                        can_sell=False,
                        price=price,
                        current_weight=current_weight,
                        reason_text=reason_text,
                    )
                    continue

                if price <= 0.0 or total_equity <= 0.0:
                    continue

                if bucket_cap <= 1e-9:
                    sell_shares = pos.available_shares
                else:
                    desired_sell_value = bucket_excess * total_equity
                    sell_shares = _calc_trim_sell_shares(
                        desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
                    )

                if sell_shares <= 0:
                    continue

                sold_weight = _emit_deleverage_sell(
                    pos=pos,
                    sig=sig,
                    sell_shares=sell_shares,
                    can_sell=True,
                    price=price,
                    current_weight=current_weight,
                    reason_text=reason_text,
                )
                bucket_excess = max(0.0, bucket_excess - sold_weight)
                sell_weight_used += sold_weight
                deleverage_freed_weight += sold_weight
                _record_risk_event(
                    risk_events,
                    trade_date=(sig.trade_date if sig is not None else "") or event_trade_date,
                    code=pos.code,
                    rule_name="STYLE_CRASH_DELEVERAGE" if is_style_crash else "STYLE_BUCKET_DELEVERAGE",
                    action_taken="DELEVERAGE",
                    ref_price=price,
                    notional_amount=round(sell_shares * price, 2),
                    detail=reason_text,
                )

    held_regime_weight = sum(
        w for code, w in post_sell_weights.items() if post_sell_use_regime.get(code, True)
    )
    regime_cap = max(0.0, float(regime.max_total_exposure))
    excess = held_regime_weight - regime_cap
    is_main_crash = (regime.regime == MarketRegime.CRASH) or (regime_cap <= 1e-9)
    eff_main_deadband = (
        config.strategy.deleverage_deadband
        if is_rebalance_day
        else max(config.strategy.deleverage_deadband, 0.15)
    )
    should_deleverage = (is_main_crash and excess > 1e-6) or (
        excess > eff_main_deadband
    )

    if should_deleverage and excess > 1e-6:
        eligible_held = [
            pos
            for pos in summary.positions
            if pos.code not in handled_codes
            and pos.total_shares > 0
            and post_sell_use_regime.get(pos.code, True)
        ]
        eligible_held.sort(
            key=lambda p: (sig_map[p.code].score if p.code in sig_map else 0.0, p.code)
        )
        for pos in eligible_held:
            if excess <= 1e-6:
                break
            sig = sig_map.get(pos.code)
            price = (
                _ref_price(sig, pos)
                if sig is not None
                else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
            )
            current_weight = post_sell_weights.get(pos.code, 0.0)
            can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
            reason_text = f"大盘处于{regime.regime.value}（总仓上限 {regime_cap:.0%}），主动减仓控制风险"

            if not can_sell:
                _emit_deleverage_sell(
                    pos=pos,
                    sig=sig,
                    sell_shares=0,
                    can_sell=False,
                    price=price,
                    current_weight=current_weight,
                    reason_text=reason_text,
                )
                continue

            if price <= 0.0 or total_equity <= 0.0:
                continue

            if regime_cap <= 1e-9:
                sell_shares = pos.available_shares
            else:
                desired_sell_value = excess * total_equity
                sell_shares = _calc_trim_sell_shares(
                    desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
                )

            if sell_shares <= 0:
                continue

            sold_weight = _emit_deleverage_sell(
                pos=pos,
                sig=sig,
                sell_shares=sell_shares,
                can_sell=True,
                price=price,
                current_weight=current_weight,
                reason_text=reason_text,
            )
            excess = max(0.0, excess - sold_weight)
            sell_weight_used += sold_weight
            deleverage_freed_weight += sold_weight
            _record_risk_event(
                risk_events,
                trade_date=(sig.trade_date if sig is not None else "") or event_trade_date,
                code=pos.code,
                rule_name="REGIME_DELEVERAGE",
                action_taken="DELEVERAGE",
                ref_price=price,
                notional_amount=round(sell_shares * price, 2),
                detail=reason_text,
            )

    # ---------- Step 1.52: Active volatility-targeting de-leveraging for held equity ----------
    if (
        config.strategy.enable_vol_targeting
        and bool(getattr(config.strategy, "vol_targeting_active_deleverage", True))
        and cov_matrix is not None
        and not cov_matrix.empty
        and total_equity > 0.0
    ):
        held_eq_weights = {
            c: w
            for c, w in post_sell_weights.items()
            if w > 1e-9 and post_sell_use_regime.get(c, True)
        }
        if held_eq_weights:
            held_vol_scale, held_port_ann_vol = compute_effective_vol_cap(
                weights=held_eq_weights,
                cov_matrix=cov_matrix,
                target_annual_vol=active_profile.target_annual_vol,
                annual_days=252,
                normalize_weights=False,
            )
            held_eq_total = sum(held_eq_weights.values())
            held_vol_cap = held_eq_total * held_vol_scale
            vol_excess = held_eq_total - held_vol_cap
            eff_vol_deadband = (
                config.strategy.deleverage_deadband
                if is_rebalance_day
                else max(config.strategy.deleverage_deadband, 0.15)
            )
            if held_vol_scale < 0.9999 and vol_excess > eff_vol_deadband and vol_excess > 1e-6:
                vol_held = [
                    pos
                    for pos in summary.positions
                    if pos.code not in handled_codes
                    and pos.total_shares > 0
                    and post_sell_use_regime.get(pos.code, True)
                ]
                vol_held.sort(
                    key=lambda p: (sig_map[p.code].score if p.code in sig_map else 0.0, p.code)
                )
                for pos in vol_held:
                    if vol_excess <= 1e-6:
                        break
                    sig = sig_map.get(pos.code)
                    price = (
                        _ref_price(sig, pos)
                        if sig is not None
                        else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
                    )
                    current_weight = post_sell_weights.get(pos.code, 0.0)
                    can_sell = (
                        bool(sig.risk.can_sell_today) if sig is not None else True
                    ) and pos.available_shares > 0
                    reason_text = (
                        f"持仓预期年化波动率 {held_port_ann_vol:.1%} > 目标 {active_profile.target_annual_vol:.1%}，"
                        f"主动降仓至 {held_vol_cap:.1%}"
                    )
                    if not can_sell:
                        _emit_deleverage_sell(
                            pos=pos,
                            sig=sig,
                            sell_shares=0,
                            can_sell=False,
                            price=price,
                            current_weight=current_weight,
                            reason_text=reason_text,
                        )
                        continue
                    if price <= 0.0:
                        continue
                    desired_sell_value = vol_excess * total_equity
                    sell_shares = _calc_trim_sell_shares(
                        desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
                    )
                    if sell_shares <= 0:
                        continue
                    sold_weight = _emit_deleverage_sell(
                        pos=pos,
                        sig=sig,
                        sell_shares=sell_shares,
                        can_sell=True,
                        price=price,
                        current_weight=current_weight,
                        reason_text=reason_text,
                    )
                    vol_excess = max(0.0, vol_excess - sold_weight)
                    sell_weight_used += sold_weight
                    deleverage_freed_weight += sold_weight
                    _record_risk_event(
                        risk_events,
                        trade_date=(sig.trade_date if sig is not None else "") or event_trade_date,
                        code=pos.code,
                        rule_name="VOL_TARGET_DELEVERAGE",
                        action_taken="DELEVERAGE",
                        ref_price=price,
                        notional_amount=round(sell_shares * price, 2),
                        detail=reason_text,
                    )

    # ---------- Step 1.55: Symmetric defensive sleeve rebalance trim ----------
    allow_equity_buy = bool(is_rebalance_day or early_refill_triggered)
    same_day_def_active = (
        (not allow_equity_buy)
        and bool(getattr(config.strategy, "enable_same_day_defensive_takeover", False))
        and (deleverage_freed_weight >= float(getattr(config.strategy, "same_day_defensive_min_freed_weight", 0.15)))
    )
    allow_defensive_buy = bool(allow_equity_buy or same_day_def_active)
    has_equity_signals = (
        bool(has_equity_signals_override)
        if has_equity_signals_override is not None
        else any(s.use_market_regime for s in signals)
    )
    if (
        allow_equity_buy
        and has_equity_signals
        and not (drawdown_guard is not None and drawdown_guard.halt_new_buys)
        and total_equity > 0.0
    ):
        held_defensive_weight = sum(
            w for c, w in post_sell_weights.items() if not post_sell_use_regime.get(c, True)
        )
        target_def_cap = min(def_max_total, max(0.0, 1.0 - regime_cap))
        def_excess = held_defensive_weight - target_def_cap
        eff_def_trim_deadband = max(float(config.strategy.deleverage_deadband), 0.18)
        if def_excess > eff_def_trim_deadband and def_excess > 1e-6:
            def_held = [
                pos
                for pos in summary.positions
                if pos.code not in handled_codes
                and pos.total_shares > 0
                and not post_sell_use_regime.get(pos.code, True)
            ]
            def_held.sort(
                key=lambda p: (sig_map[p.code].score if p.code in sig_map else 0.0, p.code)
            )
            for pos in def_held:
                if def_excess <= 1e-6:
                    break
                sig = sig_map.get(pos.code)
                # Preserve trending defensive ETFs (gold/bond/US equity) unless their own trend weakens
                # or defensive sleeve massively exceeds target in a confirmed BULL market.
                if sig is not None and float(sig.score) >= 55.0:
                    if regime.regime != MarketRegime.BULL or def_excess <= 0.30:
                        continue
                price = (
                    _ref_price(sig, pos)
                    if sig is not None
                    else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
                )
                current_weight = post_sell_weights.get(pos.code, 0.0)
                can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
                reason_text = f"权益风险敞口回升（避险袖珍上限 {target_def_cap:.0%}），再平衡释放避险仓位"
                if not can_sell:
                    _emit_deleverage_sell(
                        pos=pos,
                        sig=sig,
                        sell_shares=0,
                        can_sell=False,
                        price=price,
                        current_weight=current_weight,
                        reason_text=reason_text,
                    )
                    continue
                if price <= 0.0:
                    continue
                if target_def_cap <= 1e-9:
                    sell_shares = pos.available_shares
                else:
                    desired_sell_value = def_excess * total_equity
                    sell_shares = _calc_trim_sell_shares(
                        desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
                    )
                if sell_shares <= 0:
                    continue
                sold_weight = _emit_deleverage_sell(
                    pos=pos,
                    sig=sig,
                    sell_shares=sell_shares,
                    can_sell=True,
                    price=price,
                    current_weight=current_weight,
                    reason_text=reason_text,
                )
                def_excess = max(0.0, def_excess - sold_weight)
                sell_weight_used += sold_weight
                _record_risk_event(
                    risk_events,
                    trade_date=(sig.trade_date if sig is not None else "") or event_trade_date,
                    code=pos.code,
                    rule_name="DEFENSIVE_REBALANCE_TRIM",
                    action_taken="DELEVERAGE",
                    ref_price=price,
                    notional_amount=round(sell_shares * price, 2),
                    detail=reason_text,
                )

    # ---------- Step 1.6: Single-weight active trim (rebalance days only) ----------
    if is_rebalance_day and config.strategy.enable_single_weight_trim and total_equity > 0.0:
        trim_candidates = sorted(
            [
                pos
                for pos in summary.positions
                if pos.code not in handled_codes and pos.total_shares > 0
            ],
            key=lambda p: p.code,
        )
        for pos in trim_candidates:
            current_weight = post_sell_weights.get(pos.code, 0.0)
            if post_sell_use_regime.get(pos.code, True):
                pos_single_cap = active_profile.max_single_weight
            elif enable_def_rollover and regime.regime in (MarketRegime.BEAR, MarketRegime.CRASH):
                bear_def_cap = min(def_max_total, max(0.0, 1.0 - regime_cap))
                pos_single_cap = max(def_max_single, min(def_rollover_max_single, bear_def_cap))
            else:
                pos_single_cap = def_max_single
            if current_weight <= pos_single_cap + config.strategy.trim_deadband:
                continue

            sig = sig_map.get(pos.code)
            price = (
                _ref_price(sig, pos)
                if sig is not None
                else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
            )
            can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
            reason_text = (
                f"单标持仓权重({current_weight:.1%})超过上限"
                f"({pos_single_cap:.0%}+{config.strategy.trim_deadband:.0%})，主动修剪至上限以内"
            )
            if not can_sell:
                _emit_deleverage_sell(
                    pos=pos,
                    sig=sig,
                    sell_shares=0,
                    can_sell=False,
                    price=price,
                    current_weight=current_weight,
                    reason_text=reason_text,
                )
                continue

            if price <= 0.0:
                continue

            desired_sell_value = (current_weight - pos_single_cap) * total_equity
            sell_shares = _calc_trim_sell_shares(
                desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
            )
            if sell_shares <= 0:
                continue

            sold_weight = _emit_deleverage_sell(
                pos=pos,
                sig=sig,
                sell_shares=sell_shares,
                can_sell=True,
                price=price,
                current_weight=current_weight,
                reason_text=reason_text,
            )
            sell_weight_used += sold_weight
            _record_risk_event(
                risk_events,
                trade_date=(sig.trade_date if sig is not None else "") or event_trade_date,
                code=pos.code,
                rule_name="SINGLE_WEIGHT_TRIM",
                action_taken="TRIM",
                ref_price=price,
                notional_amount=round(sell_shares * price, 2),
                detail=reason_text,
            )

    # ---------- Step 2: Classify remaining signals & block filters ----------
    buy_candidates: list[SignalResult] = []
    candidate_current_weights: dict[str, float] = {}

    for sig in signals:
        if sig.code in handled_codes:
            continue

        pos = pos_map.get(sig.code)
        price = _ref_price(sig, pos)
        current_shares = pos.total_shares if pos else 0
        available_shares = pos.available_shares if pos else 0
        current_mv = current_shares * price
        current_weight = (current_mv / total_equity) if total_equity > 0 else 0.0

        if pos is not None:
            post_sell_weights[sig.code] = current_weight
            post_sell_use_regime[sig.code] = bool(sig.use_market_regime)

        if (
            ((sig.use_market_regime and allow_equity_buy) or ((not sig.use_market_regime) and allow_defensive_buy))
            and sig.action == SignalAction.BUY
            and sig.risk.can_buy_today
        ):
            if sig.code in protected_set:
                prot_msg = "脱池保护态持仓：禁止新增买入或加仓，仅允许风控止损/减仓退出"
                if not fast_mode:
                    plans.append(
                        OrderPlan(
                            code=sig.code,
                            name=sig.name,
                            asset_type=sig.asset_type,
                            action=SignalAction.HOLD if pos is not None else SignalAction.WAIT,
                            side=None,
                            score=sig.score,
                            current_shares=current_shares,
                            available_shares=available_shares,
                            target_shares=current_shares,
                            delta_shares=0,
                            ref_price=price,
                            est_gross_amount=0.0,
                            est_fee=0.0,
                            est_net_cash=0.0,
                            current_weight=current_weight,
                            target_weight=current_weight,
                            executable=False,
                            reasons=_dedupe([*sig.breakdown.reasons, prot_msg]),
                            warnings=_dedupe([*sig.risk.warnings, prot_msg]),
                            hard_stop_price=sig.risk.hard_stop_price,
                            trailing_stop_price=sig.risk.trailing_stop_price,
                            next_buy_trigger_price=sig.next_buy_trigger_price,
                            next_sell_trigger_price=sig.next_sell_trigger_price,
                        )
                    )
                _record_risk_event(
                    risk_events,
                    trade_date=sig.trade_date or event_trade_date,
                    code=sig.code,
                    rule_name="PROTECTED_HOLDING_NO_BUY",
                    action_taken="BLOCK_BUY",
                    ref_price=price,
                    notional_amount=0.0,
                    detail="" if fast_mode else prot_msg,
                    fast_construct=fast_mode,
                )
                handled_codes.add(sig.code)
                continue

            if sig.use_market_regime and drawdown_guard is not None and drawdown_guard.halt_new_buys:
                guard_msg = drawdown_guard.message or "触发账户回撤熔断，暂停新开仓"
                if not fast_mode:
                    plans.append(
                        OrderPlan(
                            code=sig.code,
                            name=sig.name,
                            asset_type=sig.asset_type,
                            action=SignalAction.HOLD if pos is not None else SignalAction.WAIT,
                            side=None,
                            score=sig.score,
                            current_shares=current_shares,
                            available_shares=available_shares,
                            target_shares=current_shares,
                            delta_shares=0,
                            ref_price=price,
                            est_gross_amount=0.0,
                            est_fee=0.0,
                            est_net_cash=0.0,
                            current_weight=current_weight,
                            target_weight=current_weight,
                            executable=False,
                            reasons=_dedupe([*sig.breakdown.reasons, guard_msg]),
                            warnings=_dedupe([*sig.risk.warnings, guard_msg]),
                            hard_stop_price=sig.risk.hard_stop_price,
                            trailing_stop_price=sig.risk.trailing_stop_price,
                            next_buy_trigger_price=sig.next_buy_trigger_price,
                            next_sell_trigger_price=sig.next_sell_trigger_price,
                        )
                    )
                _record_risk_event(
                    risk_events,
                    trade_date=sig.trade_date or event_trade_date,
                    code=sig.code,
                    rule_name="DRAWDOWN_HALT",
                    action_taken="BLOCK_BUY",
                    ref_price=price,
                    notional_amount=round(active_profile.max_single_weight * total_equity, 2),
                    detail="" if fast_mode else guard_msg,
                    fast_construct=fast_mode,
                )
                handled_codes.add(sig.code)
                continue

            if sig.use_market_regime and style_by_bm:
                bm_code, st_reg = _resolve_style_regime(
                    sig.code, sig.asset_type, sig.name, sig, style_by_bm, config
                )
                if st_reg is not None and (
                    st_reg.regime == MarketRegime.CRASH or st_reg.max_total_exposure <= 1e-9
                ):
                    crash_msg = f"风格基准({bm_code})处于极端下跌(CRASH)，暂停新开仓"
                    if not fast_mode:
                        plans.append(
                            OrderPlan(
                                code=sig.code,
                                name=sig.name,
                                asset_type=sig.asset_type,
                                action=SignalAction.HOLD if pos is not None else SignalAction.WAIT,
                                side=None,
                                score=sig.score,
                                current_shares=current_shares,
                                available_shares=available_shares,
                                target_shares=current_shares,
                                delta_shares=0,
                                ref_price=price,
                                est_gross_amount=0.0,
                                est_fee=0.0,
                                est_net_cash=0.0,
                                current_weight=current_weight,
                                target_weight=current_weight,
                                executable=False,
                                reasons=_dedupe([*sig.breakdown.reasons, crash_msg]),
                                warnings=_dedupe([*sig.risk.warnings, crash_msg]),
                                hard_stop_price=sig.risk.hard_stop_price,
                                trailing_stop_price=sig.risk.trailing_stop_price,
                                next_buy_trigger_price=sig.next_buy_trigger_price,
                                next_sell_trigger_price=sig.next_sell_trigger_price,
                            )
                        )
                    _record_risk_event(
                        risk_events,
                        trade_date=sig.trade_date or event_trade_date,
                        code=sig.code,
                        rule_name="STYLE_CRASH_BLOCK",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(active_profile.max_single_weight * total_equity, 2),
                        detail="" if fast_mode else crash_msg,
                        fast_construct=fast_mode,
                    )
                    handled_codes.add(sig.code)
                    continue

            if pos is not None:
                pnl_pct = _position_pnl_pct(pos, price)
                if pnl_pct < config.strategy.no_average_down_pnl:
                    if not fast_mode:
                        plans.append(
                            OrderPlan(
                                code=sig.code,
                                name=sig.name,
                                asset_type=sig.asset_type,
                                action=SignalAction.HOLD,
                                side=None,
                                score=sig.score,
                                current_shares=current_shares,
                                available_shares=available_shares,
                                target_shares=current_shares,
                                delta_shares=0,
                                ref_price=price,
                                est_gross_amount=0.0,
                                est_fee=0.0,
                                est_net_cash=0.0,
                                current_weight=current_weight,
                                target_weight=current_weight,
                                executable=False,
                                reasons=_dedupe([*sig.breakdown.reasons, _NO_AVG_DOWN_REASON]),
                                warnings=_dedupe(list(sig.risk.warnings)),
                                hard_stop_price=sig.risk.hard_stop_price,
                                trailing_stop_price=sig.risk.trailing_stop_price,
                                next_buy_trigger_price=sig.next_buy_trigger_price,
                                next_sell_trigger_price=sig.next_sell_trigger_price,
                            )
                        )
                    # Only record a risk event when portfolio actually has spare cash, exposure budget,
                    # and headroom exceeding deadband + 1 minimum lot (avoids phantom attribution drag).
                    eff_single_cap_nad = (
                        active_profile.max_single_weight if sig.use_market_regime else def_max_single
                    )
                    single_headroom = max(0.0, eff_single_cap_nad - current_weight)
                    if sig.use_market_regime:
                        cur_sleeve_w = sum(
                            w for c, w in post_sell_weights.items() if post_sell_use_regime.get(c, True)
                        )
                        budget_headroom = max(0.0, regime_cap - cur_sleeve_w)
                    else:
                        cur_sleeve_w = sum(
                            w for c, w in post_sell_weights.items() if not post_sell_use_regime.get(c, True)
                        )
                        def_cap_nad = min(def_max_total, max(0.0, 1.0 - regime_cap))
                        budget_headroom = max(0.0, def_cap_nad - cur_sleeve_w)
                    cash_headroom = (projected_cash / total_equity) if total_equity > 0.0 else 0.0
                    actual_add_w = min(single_headroom, budget_headroom, cash_headroom)
                    eff_db_nad = _effective_rebalance_deadband(sig, config)
                    lot_rule_nad = resolve_lot_rule(sig.code, sig.asset_type)
                    min_lot_notional_nad = float(lot_rule_nad.min_buy_shares) * price
                    actual_notional_nad = round(actual_add_w * total_equity, 2)
                    if (
                        actual_add_w >= eff_db_nad
                        and actual_notional_nad >= min_lot_notional_nad
                        and min_lot_notional_nad > 0.0
                    ):
                        _record_risk_event(
                            risk_events,
                            trade_date=sig.trade_date or event_trade_date,
                            code=sig.code,
                            rule_name="NO_AVERAGE_DOWN",
                            action_taken="BLOCK_BUY",
                            ref_price=price,
                            notional_amount=actual_notional_nad,
                            detail="" if fast_mode else _NO_AVG_DOWN_REASON,
                            fast_construct=fast_mode,
                        )
                    handled_codes.add(sig.code)
                    continue

            buy_candidates.append(sig)
            candidate_current_weights[sig.code] = current_weight
            continue

        if sig.risk.pretrade_blocked:
            _record_risk_event(
                risk_events,
                trade_date=sig.trade_date or event_trade_date,
                code=sig.code,
                rule_name="PRETRADE_GATE",
                action_taken="BLOCK_BUY",
                ref_price=price,
                notional_amount=round(
                    max(0.0, active_profile.max_single_weight - current_weight) * total_equity,
                    2,
                ),
                detail="" if fast_mode else "；".join(sig.risk.block_reasons[:2]),
                fast_construct=fast_mode,
            )

        # Held non-BUY (or buy blocked by risk) -> HOLD; non-held -> WAIT.
        if not fast_mode:
            if pos is not None:
                warnings = _dedupe([*sig.risk.block_reasons, *sig.risk.warnings])
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.HOLD,
                        side=None,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=current_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=_dedupe(list(sig.breakdown.reasons)),
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            else:
                warnings = _dedupe([*sig.risk.block_reasons, *sig.risk.warnings])
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.WAIT,
                        side=None,
                        score=sig.score,
                        current_shares=0,
                        available_shares=0,
                        target_shares=0,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=False,
                        reasons=_dedupe(list(sig.breakdown.reasons)),
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
        handled_codes.add(sig.code)

    # ---------- Step 2.5: Rank Entry Filter & Top-K Slot Pre-Sizing ----------
    active_held_codes = {code for code, w in post_sell_weights.items() if w > 1e-9}
    active_equity_held_codes = {
        code
        for code, w in post_sell_weights.items()
        if w > 1e-9 and post_sell_use_regime.get(code, True)
    }
    held_industry_counts: dict[str, int] = {}
    if industries:
        for code in active_held_codes:
            ind_val = str(industries.get(code, "") or "").strip()
            if ind_val:
                held_industry_counts[ind_val] = held_industry_counts.get(ind_val, 0) + 1

    held_buy_candidates: list[SignalResult] = []
    new_buy_candidates: list[SignalResult] = []
    defensive_buy_candidates: list[SignalResult] = []
    raw_new_equity_candidates: list[SignalResult] = []
    for sig in sorted(buy_candidates, key=lambda s: (-s.score, s.code)):
        if not sig.use_market_regime:
            defensive_buy_candidates.append(sig)
            continue
        if sig.code in active_held_codes:
            held_buy_candidates.append(sig)
            continue
        raw_new_equity_candidates.append(sig)

    def _emit_step25_wait(sig: SignalResult, price: float, msg: str, rule_name: str, notional: float) -> None:
        if not fast_mode:
            plans.append(
                OrderPlan(
                    code=sig.code,
                    name=sig.name,
                    asset_type=sig.asset_type,
                    action=SignalAction.WAIT,
                    side=None,
                    score=sig.score,
                    current_shares=0,
                    available_shares=0,
                    target_shares=0,
                    delta_shares=0,
                    ref_price=price,
                    est_gross_amount=0.0,
                    est_fee=0.0,
                    est_net_cash=0.0,
                    current_weight=0.0,
                    target_weight=0.0,
                    executable=False,
                    reasons=_dedupe([*sig.breakdown.reasons, msg]),
                    warnings=_dedupe([*sig.risk.warnings, msg]),
                    hard_stop_price=sig.risk.hard_stop_price,
                    trailing_stop_price=sig.risk.trailing_stop_price,
                    next_buy_trigger_price=sig.next_buy_trigger_price,
                    next_sell_trigger_price=sig.next_sell_trigger_price,
                )
            )
        _record_risk_event(
            risk_events,
            trade_date=sig.trade_date or event_trade_date,
            code=sig.code,
            rule_name=rule_name,
            action_taken="BLOCK_BUY",
            ref_price=price,
            notional_amount=round(notional, 2),
            detail="" if fast_mode else msg,
            fast_construct=fast_mode,
        )
        handled_codes.add(sig.code)

    if filter_tradable_entry:
        # Section 3.2: Entry-only structural filter (1-lot cap, industry count cap, safety floor) before Top-K
        struct_tradable_new: list[SignalResult] = []
        for sig in raw_new_equity_candidates:
            price = _ref_price(sig, None)
            rule_s = resolve_lot_rule(sig.code, sig.asset_type)
            min_lot_notional = float(rule_s.min_buy_shares) * price
            one_lot_w = (min_lot_notional / total_equity) if (price > 0.0 and total_equity > 0.0) else 0.0
            if one_lot_w > active_profile.max_single_weight + 1e-9:
                msg = (
                    f"1手金额超出单标的/组合仓位上限"
                    f"（起买{rule_s.min_buy_shares}股¥{min_lot_notional:,.0f}，占比{one_lot_w:.1%} > 单标上限{active_profile.max_single_weight:.0%}），暂不开仓"
                )
                _emit_step25_wait(sig, price, msg, "ONE_LOT_EXCEEDS_CAP", min_lot_notional)
                continue
            ind_val = str(industries.get(sig.code, "") or "").strip() if industries else ""
            if max_ind_pos > 0 and ind_val and held_industry_counts.get(ind_val, 0) >= max_ind_pos:
                msg = f"同行业({ind_val})持仓只数已达上限({max_ind_pos}只)，暂不开新仓"
                _emit_step25_wait(sig, price, msg, "INDUSTRY_COUNT_CAP", min_lot_notional)
                continue
            raw_rank = rank_map.get(sig.code, 999999)
            if use_rank_hyst and exit_rank_top_k > 0 and raw_rank > exit_rank_top_k:
                msg = f"全池排名第{raw_rank}名，超出入场安全底线(Top{exit_rank_top_k})，暂不开仓"
                _emit_step25_wait(
                    sig, price, msg, "RANK_ENTER_FILTER", active_profile.max_single_weight * total_equity
                )
                continue
            struct_tradable_new.append(sig)

        for t_rank, sig in enumerate(struct_tradable_new, start=1):
            price = _ref_price(sig, None)
            if use_rank_hyst and enter_rank_top_k > 0 and t_rank > enter_rank_top_k:
                msg = f"可买池排名第{t_rank}名，超出新开仓门槛(Top{enter_rank_top_k})，暂不开仓"
                _emit_step25_wait(
                    sig, price, msg, "RANK_ENTER_FILTER", active_profile.max_single_weight * total_equity
                )
                continue
            if max_pos > 0 and len(active_equity_held_codes) >= max_pos:
                msg = f"当前持仓已达上限({max_pos}只)，暂不开新仓"
                _emit_step25_wait(
                    sig, price, msg, "MAX_POSITIONS_CAP", active_profile.max_single_weight * total_equity
                )
                continue
            new_buy_candidates.append(sig)
    else:
        for sig in raw_new_equity_candidates:
            rank = rank_map.get(sig.code, 999999)
            price = _ref_price(sig, None)
            if use_rank_hyst and enter_rank_top_k > 0 and rank > enter_rank_top_k:
                msg = f"全池排名第{rank}名，超出新开仓门槛(Top{enter_rank_top_k})，暂不开仓"
                _emit_step25_wait(
                    sig, price, msg, "RANK_ENTER_FILTER", active_profile.max_single_weight * total_equity
                )
                continue
            if max_pos > 0 and len(active_equity_held_codes) >= max_pos:
                msg = f"当前持仓已达上限({max_pos}只)，暂不开新仓"
                _emit_step25_wait(
                    sig, price, msg, "MAX_POSITIONS_CAP", active_profile.max_single_weight * total_equity
                )
                continue
            new_buy_candidates.append(sig)

    buy_candidates = [*held_buy_candidates, *new_buy_candidates, *defensive_buy_candidates]
    if max_pos > 0 and new_buy_candidates:
        open_slots = max(0, max_pos - len(active_equity_held_codes))
        tentative_ind_counts = dict(held_industry_counts)
        waterfill_new: list[SignalResult] = []
        for sig in new_buy_candidates:
            if len(waterfill_new) >= open_slots:
                break
            ind_val = str(industries.get(sig.code, "") or "").strip() if industries else ""
            if max_ind_pos > 0 and ind_val and tentative_ind_counts.get(ind_val, 0) >= max_ind_pos:
                continue
            px = _ref_price(sig, None)
            rule_w = resolve_lot_rule(sig.code, sig.asset_type)
            one_lot_w = (float(rule_w.min_buy_shares) * px / total_equity) if (px > 0 and total_equity > 0) else 0.0
            if one_lot_w > active_profile.max_single_weight + 1e-9:
                continue
            waterfill_new.append(sig)
            if ind_val:
                tentative_ind_counts[ind_val] = tentative_ind_counts.get(ind_val, 0) + 1
        waterfill_candidates = [*held_buy_candidates, *waterfill_new, *defensive_buy_candidates]
    else:
        waterfill_candidates = [*held_buy_candidates, *new_buy_candidates, *defensive_buy_candidates]

    current_total_held_weight = sum(post_sell_weights.values())
    current_regime_held_weight = sum(
        w for code, w in post_sell_weights.items() if post_sell_use_regime.get(code, True)
    )
    equity_waterfill = [s for s in waterfill_candidates if s.use_market_regime]
    defensive_waterfill = [s for s in waterfill_candidates if not s.use_market_regime]

    # ---------- Step 1.7: Volatility targeting budget scaling (equity risk only when equity exists) ----------
    effective_overall_cap = 1.0
    has_equity_vol_inputs = (
        any(w > 1e-9 and post_sell_use_regime.get(c, True) for c, w in post_sell_weights.items())
        or bool(equity_waterfill)
    )
    if (
        config.strategy.enable_vol_targeting
        and cov_matrix is not None
        and not cov_matrix.empty
        and (any(w > 1e-9 for w in post_sell_weights.values()) or waterfill_candidates)
    ):
        if has_equity_vol_inputs:
            vol_weights = {
                c: w
                for c, w in post_sell_weights.items()
                if w > 1e-9 and post_sell_use_regime.get(c, True)
            }
            vol_cands = equity_waterfill
        else:
            vol_weights = {c: w for c, w in post_sell_weights.items() if w > 1e-9}
            vol_cands = waterfill_candidates
        cand_slot = min(
            active_profile.max_single_weight,
            1.0 / max(1, len(vol_cands) + len(vol_weights)),
        )
        for sig in vol_cands:
            vol_weights[sig.code] = max(vol_weights.get(sig.code, 0.0), cand_slot)

        vol_scale, port_ann_vol = compute_effective_vol_cap(
            weights=vol_weights,
            cov_matrix=cov_matrix,
            target_annual_vol=active_profile.target_annual_vol,
            annual_days=252,
            normalize_weights=True,
        )
        effective_overall_cap = vol_scale
        if vol_scale < 0.9999:
            _record_risk_event(
                risk_events,
                trade_date=event_trade_date,
                code="PORTFOLIO",
                rule_name="VOL_TARGETING",
                action_taken="VOL_SCALE",
                ref_price=port_ann_vol,
                notional_amount=round(max(0.0, 1.0 - effective_overall_cap) * total_equity, 2),
                detail=(
                    f"组合预期年化波动率 {port_ann_vol:.1%} > 目标 {active_profile.target_annual_vol:.1%}，"
                    f"权益预算上限缩放至 {effective_overall_cap:.1%}"
                ),
            )

    max_equity_exposure = max(0.0, float(regime.max_total_exposure))
    current_defensive_held_weight = max(0.0, current_total_held_weight - current_regime_held_weight)
    equity_exposure_cap = min(max_equity_exposure, effective_overall_cap)
    if has_equity_signals:
        defensive_sleeve_cap = min(
            def_max_total,
            max(0.0, 1.0 - equity_exposure_cap),
        )
        total_portfolio_cap = min(1.0, equity_exposure_cap + defensive_sleeve_cap)
    else:
        defensive_sleeve_cap = min(def_max_total, effective_overall_cap)
        total_portfolio_cap = defensive_sleeve_cap
    defensive_add_budget = max(0.0, defensive_sleeve_cap - current_defensive_held_weight)
    overall_add_budget = max(0.0, total_portfolio_cap - current_total_held_weight)
    regime_add_budget = max(0.0, equity_exposure_cap - current_regime_held_weight)

    corr_discounts: dict[str, float] = {}
    corr_notes: dict[str, str] = {}
    if (
        config.strategy.enable_correlation_penalty
        and corr_matrix is not None
        and not corr_matrix.empty
        and buy_candidates
    ):
        held_codes_after_sells = {
            code for code, w in post_sell_weights.items() if w > 1e-9
        }
        corr_discounts, corr_notes = compute_correlation_discounts(
            candidates=buy_candidates,
            held_codes=held_codes_after_sells,
            corr_matrix=corr_matrix,
            threshold=config.strategy.correlation_threshold,
            min_discount=config.strategy.correlation_discount_min,
        )

    target_additions = _allocate_target_additions(
        candidates=equity_waterfill,
        current_weights={s.code: candidate_current_weights.get(s.code, 0.0) for s in equity_waterfill},
        max_single_weight=active_profile.max_single_weight,
        regime_add_budget=regime_add_budget,
        overall_add_budget=overall_add_budget,
        corr_discounts=corr_discounts,
    )
    if (
        enable_def_rollover
        and regime.regime in (MarketRegime.BEAR, MarketRegime.CRASH)
        and defensive_waterfill
        and (len(defensive_waterfill) * def_max_single < defensive_sleeve_cap - 1e-6)
    ):
        eff_def_max_single = max(def_max_single, min(def_rollover_max_single, defensive_sleeve_cap))

    if defensive_waterfill and defensive_add_budget > 1e-9:
        def_alloc = _allocate_target_additions(
            candidates=defensive_waterfill,
            current_weights={s.code: candidate_current_weights.get(s.code, 0.0) for s in defensive_waterfill},
            max_single_weight=eff_def_max_single,
            regime_add_budget=defensive_add_budget,
            overall_add_budget=min(overall_add_budget, defensive_add_budget),
            corr_discounts=corr_discounts,
        )
        target_additions.update(def_alloc)

    # Pre-filter held candidates suppressed by deadband, then reflow freed budget (2nd pass).
    active_buy_candidates: list[SignalResult] = []
    waterfill_codes = {s.code for s in waterfill_candidates}
    for sig in buy_candidates:
        pos = pos_map.get(sig.code)
        price = _ref_price(sig, pos)
        current_shares = pos.total_shares if pos else 0
        available_shares = pos.available_shares if pos else 0
        current_weight = candidate_current_weights.get(sig.code, 0.0)
        planned_add = target_additions.get(sig.code, 0.0)
        eff_single_cap_prefilter = (
            active_profile.max_single_weight if sig.use_market_regime else eff_def_max_single
        )
        tentative_target = min(eff_single_cap_prefilter, current_weight + planned_add)
        eff_deadband = _effective_rebalance_deadband(sig, config)

        if (
            current_shares > 0
            and sig.code in waterfill_codes
            and abs(tentative_target - current_weight) < eff_deadband
        ):
            if not fast_mode:
                reasons = _dedupe([*sig.breakdown.reasons, _format_deadband_reason(eff_deadband)])
                warnings = _dedupe(
                    [*sig.risk.warnings, corr_notes[sig.code]]
                    if sig.code in corr_notes
                    else list(sig.risk.warnings)
                )
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.HOLD,
                        side=None,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=current_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=reasons,
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            handled_codes.add(sig.code)
        else:
            active_buy_candidates.append(sig)

    active_codes = {s.code for s in active_buy_candidates}
    active_waterfill = [s for s in waterfill_candidates if s.code in active_codes]
    if len(active_waterfill) < len(waterfill_candidates):
        if active_waterfill:
            act_eq = [s for s in active_waterfill if s.use_market_regime]
            act_def = [s for s in active_waterfill if not s.use_market_regime]
            target_additions = _allocate_target_additions(
                candidates=act_eq,
                current_weights={s.code: candidate_current_weights.get(s.code, 0.0) for s in act_eq},
                max_single_weight=active_profile.max_single_weight,
                regime_add_budget=regime_add_budget,
                overall_add_budget=overall_add_budget,
                corr_discounts=corr_discounts,
            )
            if act_def and defensive_add_budget > 1e-9:
                target_additions.update(
                    _allocate_target_additions(
                        candidates=act_def,
                        current_weights={s.code: candidate_current_weights.get(s.code, 0.0) for s in act_def},
                        max_single_weight=eff_def_max_single,
                        regime_add_budget=defensive_add_budget,
                        overall_add_budget=min(overall_add_budget, defensive_add_budget),
                        corr_discounts=corr_discounts,
                    )
                )
        else:
            target_additions = {}

    # ---------- Step 3: Dynamic anchor greedy placement by score descending ----------
    remaining_overall_budget = overall_add_budget
    remaining_regime_budget = min(regime_add_budget, overall_add_budget)
    remaining_defensive_budget = min(defensive_add_budget, overall_add_budget)
    max_daily_turnover = max(0.0, float(config.strategy.max_daily_turnover))
    # Enforce strict two-sided daily turnover cap: sell_weight_used + buy_weight_used <= max_daily_turnover
    remaining_buy_turnover = max(0.0, max_daily_turnover - sell_weight_used)
    if same_day_def_active:
        remaining_buy_turnover = max(
            remaining_buy_turnover,
            min(deleverage_freed_weight, remaining_defensive_budget),
        )

    active_weights: dict[str, float] = {
        code: w for code, w in post_sell_weights.items() if w > 1e-9
    }
    equity_active_codes: set[str] = {
        code for code, w in active_weights.items() if post_sell_use_regime.get(code, True)
    }
    industry_weights: dict[str, float] = {}
    industry_counts: dict[str, int] = {}
    if industries:
        for code, w in active_weights.items():
            ind = str(industries.get(code, "") or "").strip()
            if ind:
                industry_weights[ind] = industry_weights.get(ind, 0.0) + w
                industry_counts[ind] = industry_counts.get(ind, 0) + 1

    cluster_limit = (
        active_profile.max_single_weight * float(config.strategy.max_correlated_cluster_mult)
    )

    for sig in sorted(active_buy_candidates, key=lambda s: (-s.score, s.code)):
        pos = pos_map.get(sig.code)
        price = _ref_price(sig, pos)
        current_shares = pos.total_shares if pos else 0
        available_shares = pos.available_shares if pos else 0
        current_mv = current_shares * price
        current_weight = (current_mv / total_equity) if total_equity > 0 else 0.0

        reasons = [] if fast_mode else _dedupe(list(sig.breakdown.reasons))
        warnings = (
            []
            if fast_mode
            else _dedupe(
                [*sig.risk.warnings, corr_notes[sig.code]]
                if sig.code in corr_notes
                else list(sig.risk.warnings)
            )
        )
        ind = str(industries.get(sig.code, "") or "").strip() if industries else ""
        is_new_entry = (sig.code not in active_weights) and (current_shares == 0)

        if sig.use_market_regime and is_new_entry and max_pos > 0 and len(equity_active_codes) >= max_pos:
            cap_msg = f"当前持仓已达上限({max_pos}只)，暂不开新仓"
            if not fast_mode:
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.WAIT,
                        side=None,
                        score=sig.score,
                        current_shares=0,
                        available_shares=0,
                        target_shares=0,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=False,
                        reasons=reasons,
                        warnings=_dedupe([*warnings, cap_msg]),
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            _record_risk_event(
                risk_events,
                trade_date=sig.trade_date or event_trade_date,
                code=sig.code,
                rule_name="MAX_POSITIONS_CAP",
                action_taken="BLOCK_BUY",
                ref_price=price,
                notional_amount=round(100.0 * price, 2),
                detail="" if fast_mode else cap_msg,
                fast_construct=fast_mode,
            )
            continue

        if is_new_entry and max_ind_pos > 0 and ind and industry_counts.get(ind, 0) >= max_ind_pos:
            ind_msg = f"同行业({ind})持仓只数已达上限({max_ind_pos}只)，暂不开新仓"
            if not fast_mode:
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.WAIT,
                        side=None,
                        score=sig.score,
                        current_shares=0,
                        available_shares=0,
                        target_shares=0,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=False,
                        reasons=reasons,
                        warnings=_dedupe([*warnings, ind_msg]),
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            _record_risk_event(
                risk_events,
                trade_date=sig.trade_date or event_trade_date,
                code=sig.code,
                rule_name="INDUSTRY_COUNT_CAP",
                action_taken="BLOCK_BUY",
                ref_price=price,
                notional_amount=round(100.0 * price, 2),
                detail="" if fast_mode else ind_msg,
                fast_construct=fast_mode,
            )
            continue

        effective_add_budget = (
            min(remaining_overall_budget, remaining_regime_budget)
            if sig.use_market_regime
            else min(remaining_overall_budget, remaining_defensive_budget)
        )
        eff_single_cap_limit = (
            active_profile.max_single_weight
            if sig.use_market_regime
            else eff_def_max_single
        )

        single_cap = max(0.0, eff_single_cap_limit - current_weight)
        budget_cap = max(0.0, effective_add_budget)

        if (
            corr_matrix is not None
            and not corr_matrix.empty
            and float(config.strategy.max_correlated_cluster_mult) > 0.0
        ):
            cluster_weight = compute_correlated_cluster_weight(
                code=sig.code,
                active_weights=active_weights,
                corr_matrix=corr_matrix,
                threshold=config.strategy.correlation_threshold,
            )
            cluster_cap = max(0.0, cluster_limit - cluster_weight)
        else:
            cluster_cap = float("inf")

        if ind:
            industry_cap = max(
                0.0,
                float(config.strategy.max_industry_weight) - industry_weights.get(ind, 0.0),
            )
        else:
            industry_cap = float("inf")

        if (
            max_order_notionals
            and sig.code in max_order_notionals
            and float(max_order_notionals[sig.code]) > 0.0
            and total_equity > 0.0
        ):
            adv_cap = max(0.0, float(max_order_notionals[sig.code]) / total_equity)
        else:
            adv_cap = float("inf")

        turnover_cap = max(0.0, remaining_buy_turnover)

        # Correlation discount `disc` was already applied in `_allocate_target_additions`;
        # do NOT multiply `disc` a second time here.
        max_add_by_caps = min(
            single_cap,
            budget_cap,
            cluster_cap,
            industry_cap,
            adv_cap,
            turnover_cap,
        )
        raw_target_add = (
            target_additions[sig.code]
            if sig.code in target_additions
            else max_add_by_caps
        )
        planned_addition = min(raw_target_add, max_add_by_caps)
        target_weight = min(
            eff_single_cap_limit,
            current_weight + planned_addition,
        )

        eff_deadband = _effective_rebalance_deadband(sig, config)
        if current_shares > 0 and abs(target_weight - current_weight) < eff_deadband:
            if not fast_mode:
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.HOLD,
                        side=None,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=current_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=_dedupe([*reasons, _format_deadband_reason(eff_deadband)]),
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            continue

        lot_rule = resolve_lot_rule(sig.code, sig.asset_type)
        min_lot_shares = int(lot_rule.min_buy_shares)
        min_lot_notional = float(min_lot_shares) * price
        desired_delta_value = target_weight * total_equity - current_mv
        buy_shares = 0
        max_shares_by_target = 0
        max_shares_by_cash = 0
        one_lot_weight = (min_lot_notional / total_equity) if (price > 0 and total_equity > 0) else 0.0

        if price > 0 and total_equity > 0:
            if desired_delta_value > 0:
                max_shares_by_target = round_buy_shares((desired_delta_value + 1e-6) / price, lot_rule)

            # Promote a top-scoring new entry just below min_lot_shares if hard caps still allow 1 min lot.
            if (
                current_shares == 0
                and max_shares_by_target < min_lot_shares
                and planned_addition > 1e-9
                and one_lot_weight <= max_add_by_caps + 1e-9
            ):
                max_shares_by_target = min_lot_shares

            max_shares_by_cash = max_affordable_shares(
                available_cash=projected_cash,
                price=price,
                asset_type=sig.asset_type,
                fee_config=fee_config,
                buffer_ratio=config.strategy.cash_buffer_ratio,
                lot_rule=lot_rule,
            )
            buy_shares = round_buy_shares(min(max_shares_by_target, max_shares_by_cash), lot_rule)

        if buy_shares >= min_lot_shares:
            est_gross = round(buy_shares * price, 2)
            est_fee = calculate_fees(sig.asset_type, OrderSide.BUY, est_gross, fee_config).total_fee
            est_net_cash = -round(est_gross + est_fee, 2)
            projected_cash = max(0.0, round(projected_cash - (est_gross + est_fee), 2))
            added_weight = (buy_shares * price / total_equity) if total_equity > 0 else 0.0
            remaining_overall_budget = max(0.0, remaining_overall_budget - added_weight)
            if sig.use_market_regime:
                remaining_regime_budget = max(0.0, remaining_regime_budget - added_weight)
            else:
                remaining_defensive_budget = max(0.0, remaining_defensive_budget - added_weight)
            remaining_buy_turnover = max(0.0, remaining_buy_turnover - added_weight)

            target_shares = current_shares + buy_shares
            actual_target_weight = (target_shares * price / total_equity) if total_equity > 0 else 0.0
            # Only executed buys (>= 100 shares) enter dynamic anchor weights.
            active_weights[sig.code] = actual_target_weight
            if sig.use_market_regime:
                equity_active_codes.add(sig.code)
            if ind:
                industry_weights[ind] = industry_weights.get(ind, 0.0) + added_weight
                if is_new_entry:
                    industry_counts[ind] = industry_counts.get(ind, 0) + 1

            if fast_mode:
                plans.append(
                    _make_exec_plan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.BUY,
                        side=OrderSide.BUY,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=target_shares,
                        delta_shares=buy_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=actual_target_weight,
                        executable=True,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            else:
                if buy_shares < max_shares_by_target:
                    warnings = _dedupe([*warnings, "可用现金受限，已按可用资金缩减买入股数"])

                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.BUY,
                        side=OrderSide.BUY,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=target_shares,
                        delta_shares=buy_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=actual_target_weight,
                        executable=True,
                        reasons=reasons,
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
        elif current_shares > 0:
            if not fast_mode:
                if max_shares_by_target >= min_lot_shares and max_shares_by_cash < min_lot_shares:
                    warnings = _dedupe([*warnings, _INSUFFICIENT_LOT_CASH_WARNING if min_lot_shares == 100 else f"可用现金不足买入最小起买单位({min_lot_shares}股)"])
                elif max_add_by_caps < one_lot_weight - 1e-9:
                    warnings = _dedupe([*warnings, _CAP_EXCEEDED_WAIT_WARNING])
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.HOLD,
                        side=None,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=current_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=reasons,
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
        else:
            if one_lot_weight > eff_single_cap_limit + 1e-9:
                wait_warn = (
                    f"1手金额超出单标的/组合仓位上限"
                    f"（1手¥{min_lot_notional:,.0f}，占比{one_lot_weight:.1%} > 单标上限{eff_single_cap_limit:.0%}），暂不开仓"
                )
                _record_risk_event(
                    risk_events,
                    trade_date=sig.trade_date or event_trade_date,
                    code=sig.code,
                    rule_name="ONE_LOT_EXCEEDS_CAP",
                    action_taken="BLOCK_BUY",
                    ref_price=price,
                    notional_amount=round(min_lot_notional, 2),
                    detail="" if fast_mode else wait_warn,
                    fast_construct=fast_mode,
                )
            elif budget_cap <= 1e-9 or (
                target_additions.get(sig.code, 0.0) <= 1e-9 and budget_cap < one_lot_weight - 1e-9
            ):
                wait_warn = _REGIME_FULL_WAIT_WARNING
            elif max_add_by_caps < one_lot_weight - 1e-9 or max_shares_by_target < min_lot_shares:
                wait_warn = _CAP_EXCEEDED_WAIT_WARNING
                if cluster_cap < one_lot_weight - 1e-9 and cluster_cap <= min(
                    single_cap, budget_cap, industry_cap, adv_cap, turnover_cap
                ):
                    _record_risk_event(
                        risk_events,
                        trade_date=sig.trade_date or event_trade_date,
                        code=sig.code,
                        rule_name="CORR_CLUSTER_CAP",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(100.0 * price, 2),
                        detail="" if fast_mode else f"高相关簇累计权重达上限({cluster_limit:.1%})",
                        fast_construct=fast_mode,
                    )
                elif industry_cap < one_lot_weight - 1e-9 and industry_cap <= min(
                    single_cap, budget_cap, cluster_cap, adv_cap, turnover_cap
                ):
                    _record_risk_event(
                        risk_events,
                        trade_date=sig.trade_date or event_trade_date,
                        code=sig.code,
                        rule_name="INDUSTRY_CAP",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(100.0 * price, 2),
                        detail="" if fast_mode else f"行业({ind})集中度达上限({config.strategy.max_industry_weight:.0%})",
                        fast_construct=fast_mode,
                    )
                elif adv_cap < one_lot_weight - 1e-9 and adv_cap <= min(
                    single_cap, budget_cap, cluster_cap, industry_cap, turnover_cap
                ):
                    _record_risk_event(
                        risk_events,
                        trade_date=sig.trade_date or event_trade_date,
                        code=sig.code,
                        rule_name="ADV_CAP",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(100.0 * price, 2),
                        detail="" if fast_mode else "1手金额超出近20日日均成交额限额",
                        fast_construct=fast_mode,
                    )
                elif turnover_cap < one_lot_weight - 1e-9 and turnover_cap <= min(
                    single_cap, budget_cap, cluster_cap, industry_cap, adv_cap
                ):
                    _record_risk_event(
                        risk_events,
                        trade_date=sig.trade_date or event_trade_date,
                        code=sig.code,
                        rule_name="TURNOVER_CAP",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(100.0 * price, 2),
                        detail="" if fast_mode else f"触发单日最大换手率上限({config.strategy.max_daily_turnover:.0%})",
                        fast_construct=fast_mode,
                    )
            else:
                wait_warn = _INSUFFICIENT_LOT_CASH_WARNING

            if not fast_mode:
                plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.WAIT,
                        side=None,
                        score=sig.score,
                        current_shares=0,
                        available_shares=0,
                        target_shares=0,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=False,
                        reasons=reasons,
                        warnings=_dedupe([*warnings, wait_warn]),
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )

    if quotes:
        ticks_buf = int(getattr(config.strategy, "limit_price_ticks", 1))
        max_sp_bps = float(getattr(config.strategy, "max_spread_bps", 30.0))
        enriched: list[OrderPlan] = []
        for plan in plans:
            q = quotes.get(plan.code)
            if q is None:
                enriched.append(plan)
                continue
            updates: dict[str, object] = {
                "bid1_price": q.bid1_price,
                "ask1_price": q.ask1_price,
                "spread_bps": q.spread_bps,
            }
            if plan.executable and plan.side is not None and plan.delta_shares != 0:
                lim_px, lim_note, lim_warns = compute_suggested_limit_price(
                    side=plan.side,
                    quote=q,
                    ref_price=plan.ref_price,
                    asset_type=plan.asset_type,
                    limit_pct=default_limit_pct(plan.code, plan.asset_type, plan.name),
                    ticks_buffer=ticks_buf,
                    max_spread_bps=max_sp_bps,
                )
                updates["suggested_limit_price"] = lim_px
                updates["limit_price_note"] = lim_note
                if lim_warns:
                    updates["warnings"] = _dedupe([*plan.warnings, *lim_warns])
            enriched.append(plan.model_copy(update=updates))
        plans = enriched

    plans.sort(key=_order_sort_key)
    return plans
