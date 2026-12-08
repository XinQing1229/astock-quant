from __future__ import annotations

import pandas as pd

from astock_quant.strategy.models.base import (
    AlphaContext,
    AlphaModelSpec,
    BaseAlphaModel,
    EquityAlphaResult,
    register_alpha_model,
)

STATIC_FAMILY_LABELS: dict[str, str] = {
    "trend_quality": "趋势质量",
    "tail_stability": "尾部稳健",
    "volume_price_alpha": "量价Alpha",
    "pullback_control": "回踩控制",
}


@register_alpha_model(
    AlphaModelSpec(
        name="alpha_static",
        label="先验静态合成",
        description="4大因子家族截面中性化后按固定先验权重线性合成，低方差抗过拟合基线",
        supports_factor_lab=True,
        needs_all_factors=False,
        calibration_method="logistic",
    )
)
class StaticAlphaModel(BaseAlphaModel):
    """Prior-weighted cross-sectional multi-factor linear synthesis."""

    def compute_equity_z(self, ctx: AlphaContext) -> EquityAlphaResult:
        comp = pd.DataFrame(0.0, index=ctx.dates, columns=ctx.equity_codes, dtype=float)
        for fam, weight in ctx.prior_weights.items():
            fz = ctx.equity_family_z.get(fam)
            if fz is not None:
                comp = comp + fz.fillna(0.0) * float(weight)

        weights_by_date = {dt: dict(ctx.prior_weights) for dt in ctx.dates}
        return EquityAlphaResult(
            raw_composite_z=comp,
            weights_by_date=weights_by_date,
            component_z=dict(ctx.equity_family_z),
            component_labels=dict(STATIC_FAMILY_LABELS),
        )
