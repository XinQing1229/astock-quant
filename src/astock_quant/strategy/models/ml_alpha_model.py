from __future__ import annotations

import pandas as pd

from astock_quant.strategy.ml_alpha import run_rolling_ml_alpha
from astock_quant.strategy.models.base import (
    AlphaContext,
    AlphaModelSpec,
    BaseAlphaModel,
    EquityAlphaResult,
    register_alpha_model,
)
from astock_quant.strategy.models.static_alpha import STATIC_FAMILY_LABELS


@register_alpha_model(
    AlphaModelSpec(
        name="alpha_ml",
        label="ML超额收益预测",
        description="基于全量注册因子的滚动LightGBM+Ridge集成预测未来10日中性化超额收益",
        supports_factor_lab=True,
        needs_all_factors=True,
        calibration_method="logistic",
    )
)
class MLAlphaModel(BaseAlphaModel):
    """Strictly causal rolling LightGBM + Ridge excess-return model."""

    def compute_equity_z(self, ctx: AlphaContext) -> EquityAlphaResult:
        static_fallback = pd.DataFrame(0.0, index=ctx.dates, columns=ctx.equity_codes, dtype=float)
        for fam, w in ctx.prior_weights.items():
            fz = ctx.equity_family_z.get(fam)
            if fz is not None:
                static_fallback = static_fallback + fz.fillna(0.0) * float(w)

        weights_by_date = {dt: dict(ctx.prior_weights) for dt in ctx.dates}
        if len(ctx.equity_codes) < 10:
            return EquityAlphaResult(
                raw_composite_z=static_fallback,
                weights_by_date=weights_by_date,
                component_z=dict(ctx.equity_family_z),
                component_labels=dict(STATIC_FAMILY_LABELS),
            )

        ml_out = run_rolling_ml_alpha(
            feature_panels=ctx.equity_atomic_z,
            close_df=ctx.equity_close,
            valid_mask=ctx.equity_mask,
            horizon_days=int(getattr(ctx.config.strategy, "ml_horizon_days", 10)),
            retrain_interval_days=int(getattr(ctx.config.strategy, "ml_retrain_interval_days", 60)),
            train_window_days=int(getattr(ctx.config.strategy, "ml_train_window_days", 500)),
            lgbm_weight=float(getattr(ctx.config.strategy, "ml_lgbm_weight", 0.65)),
            log_float_mv=ctx.log_float_mv,
            log_adv20=ctx.log_adv20,
            industry_map=ctx.industry_map,
            neutralize_strength=ctx.neutralize_strength,
        )
        comp = ml_out.pred_z.where(ml_out.pred_z.notna(), static_fallback)
        return EquityAlphaResult(
            raw_composite_z=comp,
            weights_by_date=weights_by_date,
            component_z=dict(ctx.equity_family_z),
            component_labels=dict(STATIC_FAMILY_LABELS),
            feature_importance=dict(ml_out.feature_importance),
            metadata={
                "backend": ml_out.backend,
                "retrain_count": len(ml_out.retrain_dates),
            },
        )
