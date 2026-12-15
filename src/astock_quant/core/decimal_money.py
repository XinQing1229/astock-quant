"""Fixed-point Decimal quantization helpers for ledger & execution settlement boundaries.

Inspired by NautilusTrader immutable value types (`Price`, `Quantity`, `Money`).
Keeps NumPy `float64` vectorized research intact while eliminating binary floating-point
drift (e.g. `1e-9` residual cash or cost drift) at ledger settlement boundaries:
- Cash / fees / gross amount: 0.01 CNY (`ROUND_HALF_UP`)
- Stock price: 0.01 CNY; ETF price: 0.001 CNY (`ROUND_HALF_UP`)
- Shares: strict `int`
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

_CENT = Decimal("0.01")
_MILLI = Decimal("0.001")


def to_decimal(value: float | int | str | Decimal) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def quantize_money(value: float | int | str | Decimal) -> Decimal:
    return to_decimal(value).quantize(_CENT, rounding=ROUND_HALF_UP)


def round_money(value: float | int | str | Decimal) -> float:
    return float(quantize_money(value))


def quantize_price(value: float | int | str | Decimal, *, is_etf: bool = False) -> Decimal:
    tick = _MILLI if is_etf else _CENT
    return to_decimal(value).quantize(tick, rounding=ROUND_HALF_UP)


def round_price(value: float | int | str | Decimal, *, is_etf: bool = False) -> float:
    return float(quantize_price(value, is_etf=is_etf))


def quantize_shares(value: int | float | Decimal) -> int:
    return int(to_decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def compute_settlement_cash_flow(
    side: str,
    shares: int,
    price: float,
    total_fee: float,
    *,
    is_etf: bool = False,
) -> tuple[float, float]:
    """Compute exact Decimal-quantized `(gross_amount, net_cash_flow)` for a fill."""
    q_shares = Decimal(int(shares))
    q_price = quantize_price(price, is_etf=is_etf)
    gross = (q_shares * q_price).quantize(_CENT, rounding=ROUND_HALF_UP)
    fee = quantize_money(total_fee)
    s_up = str(side).upper()
    if s_up == "BUY":
        net = -(gross + fee)
    elif s_up == "SELL":
        net = gross - fee
    else:
        raise ValueError(f"不支持的买卖方向: {side!r}")
    return float(gross), float(net.quantize(_CENT, rounding=ROUND_HALF_UP))
