"""交易时点判断与 L1 盘口限价建议。

从 strategy/execution.py 下沉到基础设施层，供策略风控与组合分配共同依赖，
避免 portfolio → strategy 的反向依赖。
"""

from __future__ import annotations

import math

from astock_quant.data.symbol import calc_limit_prices, infer_price_tick
from astock_quant.models import AssetType, OrderSide, RealtimeQuote
from astock_quant.core.utils import round_to_tick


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
        return round_to_tick(bounded, eff_tick, digits)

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
