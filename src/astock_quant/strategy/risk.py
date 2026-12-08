from __future__ import annotations

from datetime import date
import math

import pandas as pd

from astock_quant.config import RiskProfile
from astock_quant.data.symbol import calc_limit_prices, infer_price_tick
from astock_quant.models import (
    AssetType,
    CorporateAction,
    OrderSide,
    Position,
    RealtimeQuote,
    RiskEvaluation,
    WatchlistItem,
)


def _safe_float(value: object, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _safe_bool(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, float) and math.isnan(value):
        return False
    return bool(value)


def _calc_ex_ref_price(
    prev_raw_close: float,
    ex_action: CorporateAction | None,
) -> float:
    if ex_action is None or prev_raw_close <= 0.0:
        return prev_raw_close
    try:
        from astock_quant.data.corporate_actions import calc_ex_reference_price

        return calc_ex_reference_price(prev_raw_close, ex_action)
    except ImportError:
        denom = max(1e-6, 1.0 + float(ex_action.bonus_shares_ratio))
        return max(
            0.001,
            (prev_raw_close - float(ex_action.cash_dividend_per_share)) / denom,
        )


def apply_pending_ex_actions(
    position: Position,
    pending_ex_actions: list[CorporateAction] | None,
    trade_date: str = "",
) -> tuple[Position, bool]:
    """Adjust position cost, peak_price, and entry_atr for pending unapplied corporate actions."""
    if not pending_ex_actions:
        return position, False

    entry_dt = str(position.entry_date or "")
    td_str = str(trade_date or "")
    applicable = [
        act
        for act in sorted(pending_ex_actions, key=lambda a: a.ex_date)
        if (not entry_dt or act.ex_date > entry_dt)
        and (not td_str or act.ex_date <= td_str)
    ]
    if not applicable:
        return position, False

    avg_cost = float(position.avg_cost)
    peak_price = float(position.peak_price) if float(position.peak_price) > 0.0 else avg_cost
    entry_atr = float(position.entry_atr)

    for act in applicable:
        factor = max(1e-6, 1.0 + float(act.bonus_shares_ratio))
        div = float(act.cash_dividend_per_share)
        if avg_cost > 0.0:
            avg_cost = max(0.001, (avg_cost - div) / factor)
        if peak_price > 0.0:
            peak_price = max(0.001, (peak_price - div) / factor)
        if entry_atr > 0.0:
            entry_atr = entry_atr / factor

    adjusted = position.model_copy(
        update={
            "avg_cost": avg_cost,
            "peak_price": peak_price,
            "entry_atr": entry_atr,
        }
    )
    return adjusted, True


def _parse_iso_date(raw: str) -> date | None:
    s = str(raw or "").strip()
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _parse_quote_seconds(quote_time: str) -> int | None:
    s = str(quote_time or "").strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 2:
            hh, mm, ss = int(parts[0]), int(parts[1]), 0
        elif len(parts) == 3:
            hh, mm, ss = int(parts[0]), int(parts[1]), int(parts[2])
        else:
            return None
    except ValueError:
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None
    return hh * 3600 + mm * 60 + ss


def is_closing_call_auction_window(
    code: str,
    quote_time: str,
    bid1_price: float | None = None,
    ask1_price: float | None = None,
) -> bool:
    """Return True during 14:57-15:00 closing call auction (always for SZ, or when orderbook is empty)."""
    sec = _parse_quote_seconds(quote_time)
    if sec is None or not (14 * 3600 + 57 * 60 <= sec < 15 * 3600):
        return False
    if str(code or "").strip().upper().startswith("SZ"):
        return True
    bid_empty = bid1_price is None or bid1_price <= 0.0
    ask_empty = ask1_price is None or ask1_price <= 0.0
    return bid_empty and ask_empty


def is_preclose_valid_window(quote_time: str) -> bool:
    """Return True during the valid 14:30:00 - 14:55:59 preclose execution window."""
    sec = _parse_quote_seconds(quote_time)
    if sec is None:
        return False
    return (14 * 3600 + 30 * 60) <= sec <= (14 * 3600 + 55 * 60 + 59)


def _round_to_tick(price: float, tick: float, digits: int) -> float:
    eff_tick = tick if tick > 0.0 else 0.01
    return max(eff_tick, round(round(float(price) / eff_tick) * eff_tick, digits))


def compute_suggested_limit_price(
    side: OrderSide,
    quote: RealtimeQuote | None,
    ref_price: float,
    asset_type: AssetType,
    limit_pct: float = 0.10,
    price_tick: float | None = None,
    ticks_buffer: int = 1,
    max_spread_bps: float = 30.0,
) -> tuple[float | None, str, list[str]]:
    """Compute actionable L1-based suggested limit price with closing-auction & seal guards."""
    if quote is None:
        return None, "", []

    eff_tick = (
        float(price_tick)
        if (price_tick is not None and math.isfinite(float(price_tick)) and float(price_tick) > 0.0)
        else infer_price_tick(asset_type)
    )
    digits = 3 if asset_type == AssetType.ETF else 2
    buf_ticks = max(0, int(ticks_buffer))

    up_px = float(quote.limit_up) if quote.limit_up > 0.0 else 0.0
    down_px = float(quote.limit_down) if quote.limit_down > 0.0 else 0.0
    if (up_px <= 0.0 or down_px <= 0.0) and quote.prev_close > 0.0:
        calc_up, calc_down = calc_limit_prices(quote.prev_close, limit_pct, asset_type=asset_type)
        if up_px <= 0.0:
            up_px = calc_up
        if down_px <= 0.0:
            down_px = calc_down

    def _clamp_round(px: float) -> float:
        bounded = float(px)
        if up_px > 0.0:
            bounded = min(bounded, up_px)
        if down_px > 0.0:
            bounded = max(bounded, down_px)
        return _round_to_tick(bounded, eff_tick, digits)

    if is_closing_call_auction_window(
        quote.code,
        quote.quote_time,
        quote.bid1_price,
        quote.ask1_price,
    ):
        base_px = quote.price if quote.price > 0.0 else ref_price
        fallback_px = _clamp_round(base_px) if base_px > 0.0 else None
        is_sz = str(quote.code or "").strip().upper().startswith("SZ")
        note = (
            "深市收盘集合竞价(14:57-15:00)盘口降级，回退最新成交价"
            if is_sz
            else "收盘集合竞价(14:57-15:00)盘口降级，回退最新成交价"
        )
        warns = [
            "14:57-15:00 收盘集合竞价时段，盘口可能失真/归零，限价已回退最新成交价，注意竞价风险"
        ]
        return fallback_px, note, warns

    warns: list[str] = []
    if side == OrderSide.BUY:
        if quote.is_limit_up_sealed:
            warns.append("涨停买一封死，当日难以买入")
        if quote.ask1_price is not None and quote.ask1_price > 0.0:
            raw_lim = float(quote.ask1_price) + buf_ticks * eff_tick
            suggested = _clamp_round(raw_lim)
            note = f"卖一 {quote.ask1_price:.{digits}f}+{buf_ticks}tick"
        else:
            base_px = quote.price if quote.price > 0.0 else ref_price
            suggested = _clamp_round(base_px) if base_px > 0.0 else None
            note = "卖一盘口缺失，限价按最新价估算"
    else:
        if quote.is_limit_down_sealed:
            warns.append("跌停卖一封死，当日可能无法卖出")
        if quote.bid1_price is not None and quote.bid1_price > 0.0:
            raw_lim = float(quote.bid1_price) - buf_ticks * eff_tick
            suggested = _clamp_round(raw_lim)
            note = f"买一 {quote.bid1_price:.{digits}f}-{buf_ticks}tick"
        else:
            base_px = quote.price if quote.price > 0.0 else ref_price
            suggested = _clamp_round(base_px) if base_px > 0.0 else None
            note = "买一盘口缺失，限价按最新价估算"

    if quote.spread_bps is not None and quote.spread_bps > float(max_spread_bps):
        warns.append(
            f"盘口点差偏宽({quote.spread_bps:.1f}bps > {float(max_spread_bps):.0f}bps)，注意限价滑点风险"
        )

    sec = _parse_quote_seconds(quote.quote_time)
    if sec is not None:
        if (14 * 3600 + 56 * 60) <= sec < (14 * 3600 + 57 * 60):
            note += "（临近14:57集合竞价）"
        elif (9 * 3600 + 30 * 60) <= sec < (14 * 3600 + 30 * 60):
            note += "（盘中预览参考）"

    return suggested, note, warns


def evaluate_risk(
    item: WatchlistItem,
    latest_row: pd.Series,
    prev_row: pd.Series | None,
    position: Position | None,
    profile: RiskProfile,
    atr_raw: float,
    ex_action: CorporateAction | None = None,
    etf_premium_rate: float | None = None,
    etf_max_premium_rate: float = 0.03,
    price_tick: float | None = None,
    limit_up: float | None = None,
    limit_down: float | None = None,
    pending_ex_actions: list[CorporateAction] | None = None,
    enable_time_stop: bool = False,
    time_stop_days: int = 25,
    time_stop_min_pnl: float = 0.02,
    time_stop_max_score: float = 60.0,
    current_score: float | None = None,
    holding_trading_days: int | None = None,
    quote: RealtimeQuote | None = None,
    max_spread_bps: float = 30.0,
) -> RiskEvaluation:
    """Evaluate A-share tradability constraints and position stop-loss / trailing-stop / time-stop rules."""
    raw_close = _safe_float(
        latest_row.get("raw_close"),
        _safe_float(latest_row.get("adj_close"), 0.0),
    )
    raw_high = _safe_float(latest_row.get("raw_high"), raw_close)
    raw_low = _safe_float(latest_row.get("raw_low"), raw_close)
    volume = _safe_float(latest_row.get("volume"), 0.0)
    trade_date = str(latest_row.get("trade_date", "") or "")
    safe_atr_raw = max(0.0, _safe_float(atr_raw, 0.0))

    can_buy_today = True
    can_sell_today = True
    block_reasons: list[str] = []
    warnings: list[str] = []

    # 1. Suspension check
    is_suspended = _safe_bool(latest_row.get("is_suspended", False)) or (
        volume <= 0.0 and raw_high == raw_low
    )
    if is_suspended:
        can_buy_today = False
        can_sell_today = False
        block_reasons.append("标的停牌，当日不可买卖")

    # 2. Exact Limit-up / Limit-down check using realtime limits or calc_limit_prices + 1 price_tick
    eff_tick = (
        float(price_tick)
        if (price_tick is not None and math.isfinite(float(price_tick)) and float(price_tick) > 0.0)
        else infer_price_tick(item.asset_type)
    )
    if not is_suspended and raw_close > 0.0:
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
        elif prev_row is not None:
            prev_raw_close = _safe_float(
                prev_row.get("raw_close"),
                _safe_float(prev_row.get("adj_close"), 0.0),
            )
            ref_prev_close = _calc_ex_ref_price(prev_raw_close, ex_action)
            if ref_prev_close > 0.0:
                up_px, down_px = calc_limit_prices(ref_prev_close, item.limit_pct, item.asset_type)

        if up_px > 0.0 and raw_close >= up_px - eff_tick - 1e-9:
            can_buy_today = False
            block_reasons.append(f"触及涨停({item.limit_pct:.0%})，当日不可买入")

        if down_px > 0.0 and raw_close <= down_px + eff_tick + 1e-9:
            can_sell_today = False
            msg = "触及跌停，当日可能无法卖出"
            block_reasons.append(msg)
            warnings.append(msg)

    # 2a. L1 orderbook seal, spread, and closing call auction checks
    if not is_suspended and quote is not None and item.asset_type != AssetType.INDEX:
        if is_closing_call_auction_window(
            quote.code,
            quote.quote_time,
            quote.bid1_price,
            quote.ask1_price,
        ):
            ca_msg = "处于14:57-15:00收盘集合竞价时段，盘口可能失真/归零，请以最新成交价参考并注意竞价风险"
            if ca_msg not in warnings:
                warnings.append(ca_msg)
        else:
            if quote.is_limit_up_sealed:
                can_buy_today = False
                lu_msg = "涨停买一封死，当日不可买入"
                if lu_msg not in block_reasons:
                    block_reasons.append(lu_msg)
                if lu_msg not in warnings:
                    warnings.append(lu_msg)
            if quote.is_limit_down_sealed:
                can_sell_today = False
                ld_msg = "跌停卖一封死，当日可能无法卖出"
                if ld_msg not in block_reasons:
                    block_reasons.append(ld_msg)
                if ld_msg not in warnings:
                    warnings.append(ld_msg)
            if quote.spread_bps is not None and quote.spread_bps > float(max_spread_bps):
                sp_msg = (
                    f"盘口点差偏宽({quote.spread_bps:.1f}bps > {float(max_spread_bps):.0f}bps)，注意限价滑点风险"
                )
                if sp_msg not in warnings:
                    warnings.append(sp_msg)

    # 2b. ETF intraday premium check
    if (
        item.asset_type == AssetType.ETF
        and etf_premium_rate is not None
        and math.isfinite(float(etf_premium_rate))
        and float(etf_premium_rate) > float(etf_max_premium_rate)
    ):
        can_buy_today = False
        prem_msg = (
            f"ETF溢价率过高({float(etf_premium_rate):.2%} > "
            f"{float(etf_max_premium_rate):.2%})，当日暂停买入"
        )
        block_reasons.append(prem_msg)
        warnings.append(prem_msg)

    # 3. Held position checks: T+1, Pending Ex-Actions, Hard Stop, Trailing Stop, Time Stop
    hard_stop_triggered = False
    trailing_stop_triggered = False
    time_stop_triggered = False
    trailing_activated = False
    pending_ex_adjusted = False
    hard_stop_price: float | None = None
    trailing_stop_price: float | None = None

    if position is not None and position.total_shares > 0:
        eff_position, pending_ex_adjusted = apply_pending_ex_actions(
            position=position,
            pending_ex_actions=pending_ex_actions,
            trade_date=trade_date,
        )
        if pending_ex_adjusted:
            warnings.append("检测到待确认除权除息，已按等效除权成本与峰值评估止损")

        # T+1 lock
        if eff_position.available_shares <= 0:
            can_sell_today = False
            t1_msg = "T+1 锁定，当日买入次日可卖"
            warnings.append(t1_msg)
            block_reasons.append(t1_msg)

        trailing_activated = bool(getattr(eff_position, "trailing_activated", False))
        avg_cost = _safe_float(eff_position.avg_cost, 0.0)
        if avg_cost > 0.0 and raw_close > 0.0:
            # Symmetric clamped Hard Stop
            entry_atr = (
                _safe_float(eff_position.entry_atr, 0.0)
                if _safe_float(eff_position.entry_atr, 0.0) > 0.0
                else safe_atr_raw
            )
            entry_atr_pct = (entry_atr / avg_cost) if entry_atr > 0.0 else 0.0
            if entry_atr_pct > 0.0:
                hard_min = float(getattr(profile, "hard_stop_min_pct", 0.04))
                hard_dist = min(
                    float(profile.hard_stop_pct),
                    max(hard_min, float(profile.hard_stop_atr_mult) * entry_atr_pct),
                )
            else:
                hard_dist = float(profile.hard_stop_pct)

            hard_stop_price = round(max(0.001, avg_cost * (1.0 - hard_dist)), 4)
            hard_stop_triggered = raw_close <= hard_stop_price
            if hard_stop_triggered:
                warnings.append(
                    f"触发硬止损（现价 {raw_close:.3f} <= 止损价 {hard_stop_price:.3f}）"
                )

            # Symmetric clamped Trailing Stop (permanently activated once reached)
            peak = max(_safe_float(eff_position.peak_price, 0.0), avg_cost, raw_close)
            peak_gain = (peak - avg_cost) / avg_cost
            trailing_activated = trailing_activated or (peak_gain >= profile.trailing_activate_pct)
            if trailing_activated:
                curr_atr_pct = (safe_atr_raw / peak) if (safe_atr_raw > 0.0 and peak > 0.0) else 0.0
                if curr_atr_pct > 0.0:
                    trail_min = float(getattr(profile, "trailing_min_pct", 0.035))
                    trail_dist = min(
                        float(profile.trailing_drawdown_pct),
                        max(trail_min, float(profile.trailing_atr_mult) * curr_atr_pct),
                    )
                else:
                    trail_dist = float(profile.trailing_drawdown_pct)

                # Lock minimum +0.5% profit once trailing stop activates
                trailing_stop_price = round(max(avg_cost * 1.005, peak * (1.0 - trail_dist)), 4)
                trailing_stop_triggered = raw_close <= trailing_stop_price
                if trailing_stop_triggered:
                    warnings.append(
                        f"触发移动止盈（现价 {raw_close:.3f} <= 止盈价 {trailing_stop_price:.3f}）"
                    )

            # Optional time stop (mutually exclusive with hard/trailing stop)
            if enable_time_stop and not hard_stop_triggered and not trailing_stop_triggered:
                if holding_trading_days is not None:
                    held_days = int(holding_trading_days)
                else:
                    td_dt = _parse_iso_date(trade_date)
                    ed_dt = _parse_iso_date(eff_position.entry_date)
                    held_days = (td_dt - ed_dt).days if (td_dt is not None and ed_dt is not None) else 0
                curr_pnl = (raw_close - avg_cost) / avg_cost
                if (
                    held_days >= int(time_stop_days)
                    and curr_pnl < float(time_stop_min_pnl)
                    and (current_score is None or float(current_score) < float(time_stop_max_score))
                ):
                    time_stop_triggered = True
                    warnings.append(
                        f"触发时间止损（持仓 {held_days} 天 >= {int(time_stop_days)} 天，"
                        f"浮盈 {curr_pnl:.1%} < {float(time_stop_min_pnl):.1%}）"
                    )

    return RiskEvaluation(
        hard_stop_triggered=hard_stop_triggered,
        trailing_stop_triggered=trailing_stop_triggered,
        time_stop_triggered=time_stop_triggered,
        trailing_activated=trailing_activated,
        pending_ex_adjusted=pending_ex_adjusted,
        hard_stop_price=hard_stop_price,
        trailing_stop_price=trailing_stop_price,
        can_buy_today=can_buy_today,
        can_sell_today=can_sell_today,
        block_reasons=block_reasons,
        warnings=warnings,
    )
