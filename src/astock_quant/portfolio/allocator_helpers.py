from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

import pandas as pd

from astock_quant.config import AppConfig, FeeConfig, RiskProfile
from astock_quant.core.limit_price import compute_suggested_limit_price
from astock_quant.data.symbol import (
    LotRule,
    default_limit_pct,
    default_style_benchmark,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    DrawdownGuardState,
    OrderPlan,
    OrderSide,
    Position,
    RealtimeQuote,
    RegimeStatus,
    RiskEventRecord,
    SignalAction,
    SignalResult,
)
from astock_quant.portfolio.fees import calculate_fees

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


@dataclass
class _AllocContext:
    signals: list[SignalResult]
    summary: AccountSummary
    regime: RegimeStatus
    config: AppConfig
    fee_config: FeeConfig
    active_profile: RiskProfile
    style_regimes: dict[str, RegimeStatus] | None
    style_by_bm: dict[str, RegimeStatus]
    corr_matrix: pd.DataFrame | None
    drawdown_guard: DrawdownGuardState | None
    cov_matrix: pd.DataFrame | None
    industries: dict[str, str] | None
    max_order_notionals: dict[str, float] | None
    risk_events: list[RiskEventRecord] | None
    quotes: dict[str, RealtimeQuote] | None
    fast_mode: bool
    is_rebalance_day: bool
    early_refill_triggered: bool
    position_held_days: dict[str, int] | None
    protected_set: set[str]
    pos_map: dict[str, Position]
    sig_map: dict[str, SignalResult]
    equity_ranked: list[SignalResult]
    rank_map: dict[str, int]
    equity_ranked_count: int
    max_pos: int
    max_ind_pos: int
    use_rank_hyst: bool
    enter_rank_top_k: int
    exit_rank_top_k: int
    min_hold_days: int
    def_max_total: float
    def_max_single: float
    enable_def_rollover: bool
    def_rollover_max_single: float
    eff_def_max_single: float
    event_trade_date: str
    total_equity: float
    regime_cap: float
    has_equity_signals: bool
    projected_cash: float
    plans: list[OrderPlan] = field(default_factory=list)
    handled_codes: set[str] = field(default_factory=set)
    sell_weight_used: float = 0.0
    post_sell_weights: dict[str, float] = field(default_factory=dict)
    post_sell_use_regime: dict[str, bool] = field(default_factory=dict)
    deleverage_freed_weight: float = 0.0
    allow_equity_buy: bool = True
    same_day_def_active: bool = False
    allow_defensive_buy: bool = True
    buy_candidates: list[SignalResult] = field(default_factory=list)
    candidate_current_weights: dict[str, float] = field(default_factory=dict)
    waterfill_candidates: list[SignalResult] = field(default_factory=list)
    equity_waterfill: list[SignalResult] = field(default_factory=list)
    defensive_waterfill: list[SignalResult] = field(default_factory=list)
    corr_discounts: dict[str, float] = field(default_factory=dict)
    corr_notes: dict[str, str] = field(default_factory=dict)
    target_additions: dict[str, float] = field(default_factory=dict)
    overall_add_budget: float = 0.0
    regime_add_budget: float = 0.0
    defensive_add_budget: float = 0.0
    active_buy_candidates: list[SignalResult] = field(default_factory=list)


def _make_exec_plan(fast_mode: bool, **kw: Any) -> OrderPlan:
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


def _emit_deleverage_sell(
    ctx: _AllocContext,
    pos: Position,
    sig: SignalResult | None,
    sell_shares: int,
    can_sell: bool,
    price: float,
    current_weight: float,
    reason_text: str,
) -> float:
    if can_sell and sell_shares > 0:
        target_shares = pos.total_shares - sell_shares
        delta_shares = -sell_shares
        est_gross = round(sell_shares * price, 2)
        est_fee = calculate_fees(pos.asset_type, OrderSide.SELL, est_gross, ctx.fee_config).total_fee
        est_net_cash = round(est_gross - est_fee, 2)
        ctx.projected_cash = round(ctx.projected_cash + est_net_cash, 2)
        target_weight = (target_shares * price / ctx.total_equity) if ctx.total_equity > 0 else 0.0

        if ctx.fast_mode:
            ctx.plans.append(
                _make_exec_plan(
                    True,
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
            ctx.plans.append(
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
        ctx.post_sell_weights[pos.code] = target_weight
        ctx.handled_codes.add(pos.code)
        return max(0.0, current_weight - target_weight)

    if not ctx.fast_mode:
        base_reasons = list(sig.breakdown.reasons) if sig is not None else []
        base_warnings = list(sig.risk.warnings) if sig is not None else []
        reasons = _dedupe([*base_reasons, reason_text])
        block_list = list(sig.risk.block_reasons) if sig is not None else []
        block_warnings = _dedupe([*block_list, *base_warnings])
        if pos.available_shares <= 0 and not any("T+1" in w for w in block_warnings):
            block_warnings.append("今日买入受T+1锁定，暂不可卖出")
        if not block_warnings:
            block_warnings.append("受跌停/停牌或风控限制，当前不可卖出")

        ctx.plans.append(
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
    ctx.post_sell_weights[pos.code] = current_weight
    ctx.handled_codes.add(pos.code)
    return 0.0


def _enrich_plans_with_quotes(
    plans: list[OrderPlan],
    quotes: dict[str, RealtimeQuote],
    config: AppConfig,
) -> list[OrderPlan]:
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
    return enriched
