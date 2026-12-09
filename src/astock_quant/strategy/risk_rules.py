from __future__ import annotations

import math

from astock_quant.data.symbol import calc_limit_prices, infer_price_tick
from astock_quant.models import AssetType


def compute_hard_stop_price(
    avg_cost: float,
    entry_atr: float,
    current_atr: float,
    *,
    hard_stop_pct: float,
    hard_stop_min_pct: float = 0.04,
    hard_stop_atr_mult: float = 2.0,
) -> float | None:
    """Compute symmetric clamped ATR hard-stop price (shared by live risk and backtest)."""
    cost = float(avg_cost)
    if not math.isfinite(cost) or cost <= 0.0:
        return None
    eff_atr = float(entry_atr) if float(entry_atr) > 0.0 else float(current_atr)
    entry_atr_pct = (eff_atr / cost) if (math.isfinite(eff_atr) and eff_atr > 0.0) else 0.0
    if entry_atr_pct > 0.0:
        hard_dist = min(
            float(hard_stop_pct),
            max(float(hard_stop_min_pct), float(hard_stop_atr_mult) * entry_atr_pct),
        )
    else:
        hard_dist = float(hard_stop_pct)
    return round(max(0.001, cost * (1.0 - hard_dist)), 4)


def compute_trailing_stop_price(
    avg_cost: float,
    peak_price: float,
    current_price: float,
    current_atr: float,
    *,
    already_activated: bool,
    trailing_activate_pct: float,
    trailing_drawdown_pct: float,
    trailing_min_pct: float = 0.035,
    trailing_atr_mult: float = 2.5,
    min_profit_lock_mult: float = 1.005,
) -> tuple[bool, float | None]:
    """Compute trailing-stop activation state and stop price (shared by live risk and backtest)."""
    cost = float(avg_cost)
    if not math.isfinite(cost) or cost <= 0.0:
        return bool(already_activated), None
    peak = max(float(peak_price), cost, float(current_price))
    peak_gain = (peak - cost) / cost
    activated = bool(already_activated) or (peak_gain >= float(trailing_activate_pct))
    if not activated:
        return False, None

    atr_val = float(current_atr)
    curr_atr_pct = (atr_val / peak) if (math.isfinite(atr_val) and atr_val > 0.0 and peak > 0.0) else 0.0
    if curr_atr_pct > 0.0:
        trail_dist = min(
            float(trailing_drawdown_pct),
            max(float(trailing_min_pct), float(trailing_atr_mult) * curr_atr_pct),
        )
    else:
        trail_dist = float(trailing_drawdown_pct)

    stop_px = round(max(cost * float(min_profit_lock_mult), peak * (1.0 - trail_dist)), 4)
    return True, stop_px


def evaluate_position_stops(
    *,
    avg_cost: float,
    peak_price: float,
    current_price: float,
    entry_atr: float,
    current_atr: float,
    already_trailing_activated: bool,
    hard_stop_pct: float,
    hard_stop_min_pct: float,
    hard_stop_atr_mult: float,
    trailing_activate_pct: float,
    trailing_drawdown_pct: float,
    trailing_min_pct: float,
    trailing_atr_mult: float,
    enable_time_stop: bool = False,
    held_days: int = 0,
    time_stop_days: int = 25,
    time_stop_min_pnl: float = 0.02,
    time_stop_max_score: float = 60.0,
    current_score: float | None = None,
) -> tuple[bool, bool, bool, bool, float | None, float | None]:
    """Evaluate hard stop, trailing stop, and time stop with identical live/backtest rules.

    Returns:
        (hard_triggered, trailing_triggered, time_triggered, trailing_activated,
         hard_stop_price, trailing_stop_price)
    """
    cost = float(avg_cost)
    px = float(current_price)
    if not math.isfinite(cost) or cost <= 0.0 or not math.isfinite(px) or px <= 0.0:
        return False, False, False, bool(already_trailing_activated), None, None

    hard_stop_price = compute_hard_stop_price(
        avg_cost=cost,
        entry_atr=entry_atr,
        current_atr=current_atr,
        hard_stop_pct=hard_stop_pct,
        hard_stop_min_pct=hard_stop_min_pct,
        hard_stop_atr_mult=hard_stop_atr_mult,
    )
    hard_triggered = hard_stop_price is not None and px <= hard_stop_price

    trailing_activated, trailing_stop_price = compute_trailing_stop_price(
        avg_cost=cost,
        peak_price=peak_price,
        current_price=px,
        current_atr=current_atr,
        already_activated=already_trailing_activated,
        trailing_activate_pct=trailing_activate_pct,
        trailing_drawdown_pct=trailing_drawdown_pct,
        trailing_min_pct=trailing_min_pct,
        trailing_atr_mult=trailing_atr_mult,
    )
    trailing_triggered = (
        trailing_activated
        and trailing_stop_price is not None
        and px <= trailing_stop_price
    )

    time_triggered = False
    if enable_time_stop and not hard_triggered and not trailing_triggered:
        curr_pnl = (px - cost) / cost
        if (
            int(held_days) >= int(time_stop_days)
            and curr_pnl < float(time_stop_min_pnl)
            and (current_score is None or float(current_score) < float(time_stop_max_score))
        ):
            time_triggered = True

    return (
        hard_triggered,
        trailing_triggered,
        time_triggered,
        trailing_activated,
        hard_stop_price,
        trailing_stop_price,
    )


def evaluate_limit_tradability(
    raw_close: float,
    prev_ref_close: float,
    limit_pct: float,
    asset_type: AssetType,
    *,
    price_tick: float | None = None,
    limit_up: float | None = None,
    limit_down: float | None = None,
) -> tuple[bool, bool, float, float]:
    """Evaluate A-share limit-up / limit-down tradability using exact tick boundary.

    Returns:
        (is_limit_up, is_limit_down, up_px, down_px)
    """
    rc = float(raw_close)
    if not math.isfinite(rc) or rc <= 0.0:
        return False, False, 0.0, 0.0

    eff_tick = (
        float(price_tick)
        if (price_tick is not None and math.isfinite(float(price_tick)) and float(price_tick) > 0.0)
        else infer_price_tick(asset_type)
    )
    up_px = 0.0
    down_px = 0.0
    if (
        limit_up is not None
        and limit_down is not None
        and math.isfinite(float(limit_up))
        and math.isfinite(float(limit_down))
        and float(limit_up) > 0.0
        and float(limit_down) > 0.0
    ):
        up_px = float(limit_up)
        down_px = float(limit_down)
    elif math.isfinite(float(prev_ref_close)) and float(prev_ref_close) > 0.0:
        up_px, down_px = calc_limit_prices(float(prev_ref_close), float(limit_pct), asset_type)

    hit_up = up_px > 0.0 and rc >= up_px - eff_tick - 1e-9
    hit_down = down_px > 0.0 and rc <= down_px + eff_tick + 1e-9
    return hit_up, hit_down, up_px, down_px
