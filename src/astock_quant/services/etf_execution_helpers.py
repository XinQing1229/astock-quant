"""Shared ETF order-sizing, price-rounding, and combiner-warmup helpers."""

from __future__ import annotations

from typing import Any

from astock_quant.models import AssetType, FeeBreakdown, OrderSide
from astock_quant.portfolio.fees import calculate_fees
from etf_quant.config import EtfStrategyConfig
from etf_quant.data import MarketDataBundle
from etf_quant.engines import DualEngineCombiner, create_etf_combiner


def round_etf_price(px: float) -> float:
    """Round ETF price to standard 3-decimal tick."""
    return round(float(px), 3)


def create_warmed_combiner(
    etf_cfg: EtfStrategyConfig,
    bundle: MarketDataBundle,
    target_idx: int,
) -> DualEngineCombiner:
    """Instantiate, reset, and warm up DualEngineCombiner up to (but excluding) target_idx."""
    combiner = create_etf_combiner(etf_cfg)
    combiner.reset()
    warmup_bars = max(etf_cfg.portfolio.dynamic_vol_window + 10, 65)
    warm_start = max(0, target_idx - warmup_bars)
    for w_idx in range(warm_start, target_idx):
        combiner.step(bundle, date_idx=w_idx, current_weights={}, current_drawdown=0.0, force=False)
    return combiner


def compute_sell_shares(
    *,
    cur_sh: int,
    avail_sh: int,
    tgt_w: float,
    delta_val: float,
    px: float,
    lot: int,
    min_amt: float,
    allow_zero_avail_fallback: bool = False,
) -> int:
    """Compute lot-aligned sell shares when liquidating or trimming an ETF position."""
    if cur_sh <= 0 or px <= 0.0:
        return 0
    effective_avail = avail_sh if (not allow_zero_avail_fallback or avail_sh > 0) else cur_sh
    if tgt_w <= 1e-8:
        return min(cur_sh, effective_avail)
    if delta_val < -min_amt:
        sell_sh = min(effective_avail, int((-delta_val) // (px * lot)) * lot)
        if sell_sh > 0 and sell_sh * px >= min_amt:
            return sell_sh
    return 0


def calc_affordable_buy_shares(
    *,
    budget: float,
    fill_px: float,
    lot: int,
    min_amt: float,
    projected_cash: float,
    fees_cfg: Any,
) -> tuple[int, float, FeeBreakdown] | None:
    """Return (buy_shares, gross_amount, fee_breakdown) fitting within projected_cash and min_amt."""
    if fill_px <= 0.0 or budget < min_amt:
        return None
    buy_sh = int(budget // (fill_px * lot)) * lot
    while buy_sh >= lot:
        gross = round(buy_sh * fill_px, 2)
        fee_bd = calculate_fees(AssetType.ETF, OrderSide.BUY, gross, fees_cfg)
        if gross + fee_bd.total_fee <= projected_cash + 1e-6:
            if gross < min_amt:
                return None
            return buy_sh, gross, fee_bd
        buy_sh -= lot
    return None
