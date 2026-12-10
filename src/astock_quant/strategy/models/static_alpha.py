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
    "fundamental_quality": "基本面质量",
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

    def required_history_bars(self, config) -> int:
        return int(getattr(config.strategy, "min_history_bars", 65)) + 60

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


@register_alpha_model(
    AlphaModelSpec(
        name="alpha_static_pit",
        label="PIT基本面+低波合成",
        description=(
            "阶段3 9/9全门禁晋级候选（S3-Fund20-F3）：5大家族先验合成"
            "（20% PIT基本面质量 + 特质低波 neg_idio_vol60）+ 真实PIT市值中性化"
        ),
        supports_factor_lab=True,
        needs_all_factors=False,
        calibration_method="logistic",
        default_overrides={
            "universe": {
                "use_float_mv_neutralize": True,
            },
            "weights": {
                "trend_quality": 0.16,
                "tail_stability": 0.24,
                "volume_price_alpha": 0.28,
                "pullback_control": 0.12,
                "fundamental_quality": 0.20,
            },
            "active_factors": {
                "tail_stability": ["neg_skew_60d", "qlib_neg_wvma60", "neg_idio_vol60"],
                "fundamental_quality": ["cfo_to_ni_ttm", "ep_ttm", "div_yield_ttm"],
            },
        },
    )
)
class StaticPitAlphaModel(StaticAlphaModel):
    """Stage 3 promoted 5-family PIT fundamental + idiosyncratic low-vol static synthesis."""

