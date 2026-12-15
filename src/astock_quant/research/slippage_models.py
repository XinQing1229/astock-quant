"""Pluggable slippage & market impact models (inspired by Lean VolumeShareSlippageModel)."""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel


class SlippageModel(Protocol):
    def estimate_bps(self, *, order_notional: float, adv20: float) -> float: ...


class ConstantSlippageModel:
    def __init__(self, fixed_bps: float = 5.0) -> None:
        self.fixed_bps = max(0.0, float(fixed_bps))

    def estimate_bps(self, *, order_notional: float, adv20: float) -> float:
        return self.fixed_bps


class VolumeShareSlippageModel:
    """Quadratic volume-share impact model: `base_bps + impact_coeff * (order_notional / ADV20)^2`."""

    def __init__(
        self,
        *,
        base_bps: float = 3.0,
        impact_coeff_bps: float = 2500.0,
        max_slippage_bps: float = 200.0,
    ) -> None:
        self.base_bps = max(0.0, float(base_bps))
        self.impact_coeff_bps = max(0.0, float(impact_coeff_bps))
        self.max_slippage_bps = max(self.base_bps, float(max_slippage_bps))

    def estimate_bps(self, *, order_notional: float, adv20: float) -> float:
        if order_notional <= 0.0:
            return 0.0
        if adv20 <= 0.0:
            return self.max_slippage_bps
        participation = max(0.0, float(order_notional) / float(adv20))
        bps = self.base_bps + self.impact_coeff_bps * (participation ** 2)
        return round(min(self.max_slippage_bps, bps), 4)


class CapacityTierPoint(BaseModel):
    aum: float
    avg_order_notional: float
    avg_slippage_bps: float
    annual_drag_pct: float
    net_sharpe: float


def estimate_capacity_sharpe_decay(
    *,
    gross_annual_return: float,
    annual_volatility: float,
    annual_one_way_turnover: float,
    avg_positions: int,
    median_adv20: float,
    aum_tiers: tuple[float, ...] = (500_000.0, 2_000_000.0, 10_000_000.0),
    slippage_model: SlippageModel | None = None,
    risk_free_rate: float = 0.015,
) -> list[CapacityTierPoint]:
    """Estimate nonlinear net Sharpe decay across AUM tiers using `VolumeShareSlippageModel`."""
    model = slippage_model or VolumeShareSlippageModel()
    n_pos = max(1, int(avg_positions))
    vol = max(1e-6, float(annual_volatility))
    out: list[CapacityTierPoint] = []
    for aum in aum_tiers:
        order_notional = float(aum) / n_pos
        bps = model.estimate_bps(order_notional=order_notional, adv20=median_adv20)
        # Round-trip turnover drag = 2 * one_way_turnover * (bps / 10000)
        annual_drag = 2.0 * max(0.0, float(annual_one_way_turnover)) * (bps / 1e4)
        net_ret = float(gross_annual_return) - annual_drag
        net_sharpe = (net_ret - float(risk_free_rate)) / vol
        out.append(
            CapacityTierPoint(
                aum=float(aum),
                avg_order_notional=round(order_notional, 2),
                avg_slippage_bps=round(bps, 4),
                annual_drag_pct=round(annual_drag, 6),
                net_sharpe=round(net_sharpe, 4),
            )
        )
    return out
