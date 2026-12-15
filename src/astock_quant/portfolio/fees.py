from __future__ import annotations

from astock_quant.config import FeeConfig
from astock_quant.core.decimal_money import quantize_money, to_decimal
from astock_quant.models import AssetType, FeeBreakdown, OrderSide


def calculate_fees(
    asset_type: AssetType,
    side: OrderSide,
    gross_amount: float,
    fee_config: FeeConfig,
) -> FeeBreakdown:
    """Calculate A-share trading fees (commission, stamp duty, transfer fee) with Decimal precision."""
    if gross_amount <= 0:
        return FeeBreakdown(commission=0.0, stamp_duty=0.0, transfer_fee=0.0, total_fee=0.0)

    gross_d = to_decimal(gross_amount)
    if asset_type == AssetType.STOCK:
        raw_comm = gross_d * to_decimal(fee_config.stock_commission_rate)
        min_comm = to_decimal(fee_config.stock_min_commission)
        commission_d = quantize_money(max(raw_comm, min_comm))
        stamp_duty_d = (
            quantize_money(gross_d * to_decimal(fee_config.stock_stamp_duty_rate))
            if side == OrderSide.SELL
            else quantize_money(0)
        )
        transfer_fee_d = quantize_money(gross_d * to_decimal(fee_config.stock_transfer_fee_rate))
    elif asset_type == AssetType.ETF:
        raw_comm = gross_d * to_decimal(fee_config.etf_commission_rate)
        if fee_config.etf_exempt_min5:
            commission_d = quantize_money(raw_comm)
        else:
            commission_d = quantize_money(max(raw_comm, to_decimal(fee_config.etf_min_commission)))
        stamp_duty_d = quantize_money(0)
        transfer_fee_d = quantize_money(0)
    else:
        return FeeBreakdown(commission=0.0, stamp_duty=0.0, transfer_fee=0.0, total_fee=0.0)

    total_fee_d = quantize_money(commission_d + stamp_duty_d + transfer_fee_d)
    return FeeBreakdown(
        commission=float(commission_d),
        stamp_duty=float(stamp_duty_d),
        transfer_fee=float(transfer_fee_d),
        total_fee=float(total_fee_d),
    )


def max_affordable_shares(
    available_cash: float,
    price: float,
    asset_type: AssetType,
    fee_config: FeeConfig,
    buffer_ratio: float = 0.005,
    lot_rule: object | None = None,
) -> int:
    """Compute the largest board-valid share quantity affordable within available cash.

    Ensures: shares * price * (1 + buffer_ratio) + est_fee <= available_cash.
    Supports STAR board (min 200, step 1), BSE (min 100, step 1), and Main/ChiNext/ETF (100/100).
    """
    if available_cash <= 0 or price <= 0:
        return 0

    min_buy = max(1, int(getattr(lot_rule, "min_buy_shares", 100))) if lot_rule is not None else 100
    step = max(1, int(getattr(lot_rule, "buy_step", 100))) if lot_rule is not None else 100

    buf = max(0.0, float(buffer_ratio))
    unit_cost_buffered = price * (1.0 + buf)
    if unit_cost_buffered <= 0:
        return 0

    raw_max = int((available_cash + 1e-9) // unit_cost_buffered)
    if raw_max < min_buy:
        return 0

    shares = (
        raw_max
        if step <= 1
        else min_buy + ((raw_max - min_buy) // step) * step
    )
    while shares >= min_buy:
        gross = shares * price
        est_fee = calculate_fees(asset_type, OrderSide.BUY, gross, fee_config).total_fee
        required_cash = gross * (1.0 + buf) + est_fee
        if required_cash <= available_cash + 1e-9:
            return shares
        shares -= step

    return 0
