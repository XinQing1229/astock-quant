from __future__ import annotations

import csv
from datetime import date, timedelta
import io

from astock_quant.config import AppConfig, RiskProfile
from astock_quant.data.symbol import calc_limit_prices, default_limit_pct, infer_price_tick
from astock_quant.models import (
    AccountSummary,
    AssetType,
    ConditionalOrderSpec,
    OrderPlan,
    OrderSide,
    RegimeStatus,
    SignalAction,
    SignalResult,
)


def _round_to_tick(
    price: float,
    asset_type: AssetType,
    tick: float | None = None,
    digits: int | None = None,
) -> float:
    eff_tick = tick if (tick is not None and tick > 0.0) else infer_price_tick(asset_type)
    eff_digits = digits if digits is not None else (3 if asset_type == AssetType.ETF else 2)
    rounded = round(round(float(price) / eff_tick) * eff_tick, eff_digits)
    return max(eff_tick, rounded)


def _next_trading_weekday(as_of_date: str) -> str:
    s = str(as_of_date or "").strip()
    if len(s) < 10:
        return ""
    try:
        dt = date.fromisoformat(s[:10])
    except ValueError:
        return ""
    nxt = dt + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt.isoformat()


def _resolve_next_trading_date(
    as_of_date: str,
    trading_dates: list[str] | None = None,
) -> str:
    base = str(as_of_date or "").strip()[:10]
    if base and trading_dates:
        later = sorted(d for d in trading_dates if d and d[:10] > base)
        if later:
            return later[0][:10]
    return _next_trading_weekday(as_of_date)


def _sell_limit_price(
    trigger_price: float,
    current_price: float,
    limit_pct: float,
    asset_type: AssetType,
    tick: float,
    digits: int,
) -> float:
    _, ref_down = (
        calc_limit_prices(current_price, limit_pct, asset_type)
        if current_price > 0.0
        else (0.0, 0.0)
    )
    _, trig_down = calc_limit_prices(trigger_price, limit_pct, asset_type)
    floor_px = ref_down if (ref_down > 0.0 and ref_down <= trigger_price) else trig_down
    raw_limit = trigger_price * 0.99
    target_limit = max(floor_px, raw_limit) if floor_px > 0.0 else raw_limit
    lim = _round_to_tick(target_limit, asset_type, tick, digits)
    return min(lim, trigger_price)


def _buy_limit_price(
    trigger_price: float,
    current_price: float,
    limit_pct: float,
    asset_type: AssetType,
    tick: float,
    digits: int,
) -> float:
    ref_up, _ = (
        calc_limit_prices(current_price, limit_pct, asset_type)
        if current_price > 0.0
        else (0.0, 0.0)
    )
    raw_limit = trigger_price * 1.01
    target_limit = min(ref_up, raw_limit) if (ref_up > 0.0 and ref_up >= trigger_price) else raw_limit
    lim = _round_to_tick(target_limit, asset_type, tick, digits)
    return max(lim, trigger_price)


def build_conditional_orders(
    signals: list[SignalResult],
    summary: AccountSummary,
    orders: list[OrderPlan],
    as_of_date: str,
    config: AppConfig,
    profile: RiskProfile | None = None,
    *,
    trading_dates: list[str] | None = None,
    regime: RegimeStatus | None = None,
    style_regimes: dict[str, RegimeStatus] | None = None,
) -> list[ConditionalOrderSpec]:
    """Generate broker-ready conditional stop-loss, trailing-stop, and watch-buy orders."""
    active_profile = profile or config.active_risk_profile
    pos_map = {p.code: p for p in summary.positions if p.total_shares > 0}
    order_map = {o.code: o for o in orders}
    valid_until = _resolve_next_trading_date(as_of_date, trading_dates)
    total_equity = (
        float(summary.total_equity)
        if summary.total_equity > 0.0
        else max(0.0, float(summary.cash))
    )

    # Track post-order exposure and cash so WATCH_BUY respects both regime max_total_exposure and available cash.
    cash_buf = max(0.0, total_equity * float(getattr(config.strategy, "cash_buffer_ratio", 0.005)))
    effective_cash = max(0.0, float(summary.cash) - cash_buf)
    effective_used_mv = max(0.0, float(summary.market_value))
    for ord_plan in orders:
        if ord_plan.executable and ord_plan.delta_shares != 0:
            effective_cash = max(0.0, effective_cash + float(ord_plan.est_net_cash))
            if ord_plan.delta_shares > 0:
                effective_used_mv += float(ord_plan.est_gross_amount)
            else:
                effective_used_mv = max(0.0, effective_used_mv - float(ord_plan.est_gross_amount))

    specs: list[ConditionalOrderSpec] = []

    for sig in signals:
        pos = pos_map.get(sig.code)
        ord_plan = order_map.get(sig.code)
        tick = infer_price_tick(sig.asset_type)
        digits = 3 if sig.asset_type == AssetType.ETF else 2
        curr_px = (
            float(sig.price)
            if sig.price > 0.0
            else (
                float(pos.last_price)
                if (pos is not None and pos.last_price > 0.0)
                else (float(pos.avg_cost) if pos is not None else 0.0)
            )
        )
        limit_pct = default_limit_pct(sig.code, sig.asset_type, sig.name)

        if pos is not None:
            if (
                ord_plan is not None
                and ord_plan.action == SignalAction.SELL
                and ord_plan.executable
                and ord_plan.target_shares <= 0
            ):
                continue

            stop_shares = (
                ord_plan.target_shares
                if (
                    ord_plan is not None
                    and ord_plan.action == SignalAction.SELL
                    and ord_plan.executable
                    and ord_plan.target_shares > 0
                )
                else pos.total_shares
            )
            if stop_shares <= 0:
                continue

            if sig.risk.hard_stop_price is not None and sig.risk.hard_stop_price > 0.0:
                trig = _round_to_tick(float(sig.risk.hard_stop_price), sig.asset_type, tick, digits)
                lim = _sell_limit_price(trig, curr_px, limit_pct, sig.asset_type, tick, digits)
                dist_pct = round((trig - curr_px) / curr_px, 6) if curr_px > 0.0 else 0.0
                specs.append(
                    ConditionalOrderSpec(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        order_kind="HARD_STOP",
                        side=OrderSide.SELL,
                        trigger_price=trig,
                        limit_price=lim,
                        shares=int(stop_shares),
                        current_price=round(curr_px, digits),
                        distance_pct=dist_pct,
                        valid_until=valid_until,
                        reason=f"持仓硬止损条件单（触发 {trig:.{digits}f}，限价 {lim:.{digits}f}）",
                    )
                )

            if sig.risk.trailing_stop_price is not None and sig.risk.trailing_stop_price > 0.0:
                trig = _round_to_tick(
                    float(sig.risk.trailing_stop_price), sig.asset_type, tick, digits
                )
                lim = _sell_limit_price(trig, curr_px, limit_pct, sig.asset_type, tick, digits)
                dist_pct = round((trig - curr_px) / curr_px, 6) if curr_px > 0.0 else 0.0
                specs.append(
                    ConditionalOrderSpec(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        order_kind="TRAILING_STOP",
                        side=OrderSide.SELL,
                        trigger_price=trig,
                        limit_price=lim,
                        shares=int(stop_shares),
                        current_price=round(curr_px, digits),
                        distance_pct=dist_pct,
                        valid_until=valid_until,
                        reason=f"持仓移动止盈条件单（触发 {trig:.{digits}f}，限价 {lim:.{digits}f}）",
                    )
                )
            continue

        # Non-held watch-buy conditional order
        if (
            sig.next_buy_trigger_price is not None
            and sig.next_buy_trigger_price > 0.0
            and sig.action != SignalAction.SELL
            and not sig.risk.pretrade_blocked
        ):
            if ord_plan is not None and ord_plan.action == SignalAction.BUY and ord_plan.executable:
                continue

            trig = _round_to_tick(float(sig.next_buy_trigger_price), sig.asset_type, tick, digits)
            lim = _buy_limit_price(trig, curr_px, limit_pct, sig.asset_type, tick, digits)
            max_exposure = 1.0
            if sig.use_market_regime:
                if style_regimes and sig.benchmark_code and sig.benchmark_code in style_regimes:
                    max_exposure = float(style_regimes[sig.benchmark_code].max_total_exposure)
                elif regime is not None:
                    max_exposure = float(regime.max_total_exposure)
            remaining_exposure_notional = max(0.0, total_equity * max_exposure - effective_used_mv)
            trial_notional = total_equity * float(active_profile.max_single_weight) * 0.5
            alloc_notional = min(trial_notional, remaining_exposure_notional, effective_cash)
            lots = int(alloc_notional // (lim * 100.0)) if (lim > 0.0 and alloc_notional > 0.0) else 0
            if lots < 1:
                continue
            watch_shares = lots * 100
            dist_pct = round((trig - curr_px) / curr_px, 6) if curr_px > 0.0 else 0.0
            specs.append(
                ConditionalOrderSpec(
                    code=sig.code,
                    name=sig.name,
                    asset_type=sig.asset_type,
                    order_kind="WATCH_BUY",
                    side=OrderSide.BUY,
                    trigger_price=trig,
                    limit_price=lim,
                    shares=int(watch_shares),
                    current_price=round(curr_px, digits),
                    distance_pct=dist_pct,
                    valid_until=valid_until,
                    reason=(
                        f"高分观察突破买入单（评分 {sig.score:.1f}，"
                        f"触发 {trig:.{digits}f}，限价 {lim:.{digits}f}）"
                    ),
                )
            )

    kind_priority = {"HARD_STOP": 0, "TRAILING_STOP": 1, "WATCH_BUY": 2}
    specs.sort(key=lambda s: (kind_priority.get(s.order_kind, 9), abs(s.distance_pct), s.code))
    return specs


def export_conditional_orders_csv(orders: list[ConditionalOrderSpec]) -> str:
    """Export conditional order specifications as a UTF-8 CSV string with headers."""
    buf = io.StringIO(newline="")
    fieldnames = [
        "code",
        "name",
        "asset_type",
        "order_kind",
        "side",
        "trigger_price",
        "limit_price",
        "shares",
        "current_price",
        "distance_pct",
        "valid_until",
        "reason",
    ]
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for spec in orders:
        writer.writerow(
            {
                "code": spec.code,
                "name": spec.name,
                "asset_type": spec.asset_type.value,
                "order_kind": spec.order_kind,
                "side": spec.side.value,
                "trigger_price": spec.trigger_price,
                "limit_price": spec.limit_price,
                "shares": spec.shares,
                "current_price": spec.current_price,
                "distance_pct": spec.distance_pct,
                "valid_until": spec.valid_until,
                "reason": spec.reason,
            }
        )
    return buf.getvalue()


def export_conditional_orders_markdown(
    orders: list[ConditionalOrderSpec],
    as_of_date: str = "",
) -> str:
    """Export conditional order specifications as a Markdown table."""
    title_date = f" ({as_of_date})" if as_of_date else ""
    lines = [f"### 券商条件单清单{title_date}", ""]
    if not orders:
        lines.append("暂无有效条件单。")
        return "\n".join(lines)

    lines.extend(
        [
            "| 代码 | 名称 | 类型 | 方向 | 触发价 | 限价 | 股数 | 现价 | 距触发 | 有效期 | 说明 |",
            "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- |",
        ]
    )
    for spec in orders:
        digits = 3 if spec.asset_type == AssetType.ETF else 2
        lines.append(
            f"| {spec.code} | {spec.name} | {spec.order_kind} | {spec.side.value} | "
            f"{spec.trigger_price:.{digits}f} | {spec.limit_price:.{digits}f} | "
            f"{spec.shares} | {spec.current_price:.{digits}f} | "
            f"{spec.distance_pct:+.2%} | {spec.valid_until or '-'} | {spec.reason} |"
        )
    return "\n".join(lines)
