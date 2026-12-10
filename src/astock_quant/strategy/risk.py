from __future__ import annotations

import math

import pandas as pd

from astock_quant.config import RiskProfile
from astock_quant.models import (
    AssetType,
    CorporateAction,
    OrderSide,
    Position,
    RealtimeQuote,
    RiskEvaluation,
    WatchlistItem,
)
from astock_quant.core.limit_price import (
    _parse_quote_seconds,
    compute_suggested_limit_price,
    is_closing_call_auction_window,
    is_preclose_valid_window,
)
from astock_quant.strategy.risk_rules import (
    evaluate_limit_tradability,
    evaluate_position_stops,
)
from astock_quant.core.utils import (
    parse_iso_date as _parse_iso_date,
    round_to_tick as _round_to_tick,
    safe_bool as _safe_bool,
    safe_float as _safe_float,
)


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

    # 2. Exact Limit-up / Limit-down check using shared risk_rules pure function
    if not is_suspended and raw_close > 0.0:
        ref_prev_close = 0.0
        if prev_row is not None:
            prev_raw_close = _safe_float(
                prev_row.get("raw_close"),
                _safe_float(prev_row.get("adj_close"), 0.0),
            )
            ref_prev_close = _calc_ex_ref_price(prev_raw_close, ex_action)
        hit_up, hit_down, _, _ = evaluate_limit_tradability(
            raw_close=raw_close,
            prev_ref_close=ref_prev_close,
            limit_pct=item.limit_pct,
            asset_type=item.asset_type,
            price_tick=price_tick,
            limit_up=limit_up,
            limit_down=limit_down,
        )
        if hit_up:
            can_buy_today = False
            block_reasons.append(f"触及涨停({item.limit_pct:.0%})，当日不可买入")

        if hit_down:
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

        if eff_position.available_shares <= 0:
            can_sell_today = False
            t1_msg = "T+1 锁定，当日买入次日可卖"
            warnings.append(t1_msg)
            block_reasons.append(t1_msg)

        trailing_activated = bool(getattr(eff_position, "trailing_activated", False))
        avg_cost = _safe_float(eff_position.avg_cost, 0.0)
        if avg_cost > 0.0 and raw_close > 0.0:
            if enable_time_stop:
                if holding_trading_days is not None:
                    held_days = int(holding_trading_days)
                else:
                    td_dt = _parse_iso_date(trade_date)
                    ed_dt = _parse_iso_date(eff_position.entry_date)
                    held_days = (td_dt - ed_dt).days if (td_dt is not None and ed_dt is not None) else 0
            else:
                held_days = 0

            (
                hard_stop_triggered,
                trailing_stop_triggered,
                time_stop_triggered,
                trailing_activated,
                hard_stop_price,
                trailing_stop_price,
            ) = evaluate_position_stops(
                avg_cost=avg_cost,
                peak_price=_safe_float(eff_position.peak_price, 0.0),
                current_price=raw_close,
                entry_atr=_safe_float(eff_position.entry_atr, 0.0),
                current_atr=safe_atr_raw,
                already_trailing_activated=trailing_activated,
                hard_stop_pct=float(profile.hard_stop_pct),
                hard_stop_min_pct=float(getattr(profile, "hard_stop_min_pct", 0.04)),
                hard_stop_atr_mult=float(profile.hard_stop_atr_mult),
                trailing_activate_pct=float(profile.trailing_activate_pct),
                trailing_drawdown_pct=float(profile.trailing_drawdown_pct),
                trailing_min_pct=float(getattr(profile, "trailing_min_pct", 0.035)),
                trailing_atr_mult=float(profile.trailing_atr_mult),
                enable_time_stop=enable_time_stop,
                held_days=held_days,
                time_stop_days=int(time_stop_days),
                time_stop_min_pnl=float(time_stop_min_pnl),
                time_stop_max_score=float(time_stop_max_score),
                current_score=current_score,
            )
            if hard_stop_triggered and hard_stop_price is not None:
                warnings.append(
                    f"触发硬止损（现价 {raw_close:.3f} <= 止损价 {hard_stop_price:.3f}）"
                )
            if trailing_stop_triggered and trailing_stop_price is not None:
                warnings.append(
                    f"触发移动止盈（现价 {raw_close:.3f} <= 止盈价 {trailing_stop_price:.3f}）"
                )
            if time_stop_triggered:
                curr_pnl = (raw_close - avg_cost) / avg_cost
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


__all__ = [
    "OrderSide",
    "_parse_quote_seconds",
    "_round_to_tick",
    "apply_pending_ex_actions",
    "compute_suggested_limit_price",
    "evaluate_risk",
    "is_closing_call_auction_window",
    "is_preclose_valid_window",
]
