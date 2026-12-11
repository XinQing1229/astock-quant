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


_ASYMMETRIC_DEFENSIVE_CAPS: dict[str, float] = {
    "tail_stability": 1.0,
}


@register_alpha_model(
    AlphaModelSpec(
        name="alpha_static_pit",
        label="PIT多头Alpha+非对称防御合成",
        description=(
            "5大家族纯多头稳健增强版：以正IC量价稳健趋势(qlib_neg_wvma60)替代负IC动量族，"
            "保留低滑点衰减的量价背离+PIT基本面主干，并对尾部稳健做上界封顶(<=1.0σ)防死股拥挤"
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
                "tail_stability": 0.20,
                "volume_price_alpha": 0.30,
                "pullback_control": 0.14,
                "fundamental_quality": 0.20,
            },
            "active_factors": {
                "trend_quality": ["qlib_neg_wvma60"],
                "volume_price_alpha": [
                    "wq012_s20",
                    "qlib_neg_cord20",
                    "gtja_neg_hl_vol20",
                ],
                "pullback_control": ["rev_10d", "wq_tp_bias20"],
                "tail_stability": ["neg_skew_60d", "neg_idio_vol60"],
                "fundamental_quality": ["cfo_to_ni_ttm", "ep_ttm", "div_yield_ttm"],
            },
        },
    )
)
class StaticPitAlphaModel(StaticAlphaModel):
    """Long-only head-calibrated 5-family PIT alpha with upper-capped defensive/quality families."""

    def compute_equity_z(self, ctx: AlphaContext) -> EquityAlphaResult:
        comp = pd.DataFrame(0.0, index=ctx.dates, columns=ctx.equity_codes, dtype=float)
        for fam, weight in ctx.prior_weights.items():
            fz = ctx.equity_family_z.get(fam)
            if fz is None:
                continue
            vals = fz.fillna(0.0)
            cap = _ASYMMETRIC_DEFENSIVE_CAPS.get(fam)
            if cap is not None:
                vals = vals.clip(upper=cap)
            comp = comp + vals * float(weight)

        weights_by_date = {dt: dict(ctx.prior_weights) for dt in ctx.dates}
        return EquityAlphaResult(
            raw_composite_z=comp,
            weights_by_date=weights_by_date,
            component_z=dict(ctx.equity_family_z),
            component_labels=dict(STATIC_FAMILY_LABELS),
        )
