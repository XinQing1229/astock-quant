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
        description="基于全量注册因子的纯多头头部加权LightGBM+Ridge滚动集成预测未来10日中性化超额收益",
        supports_factor_lab=True,
        needs_all_factors=True,
        calibration_method="logistic",
    )
)
class MLAlphaModel(BaseAlphaModel):
    """Strictly causal rolling LightGBM + Ridge excess-return model."""

    def required_history_bars(self, config) -> int:
        strat = config.strategy
        ml_ov = (getattr(strat, "model_overrides", None) or {}).get("alpha_ml") or {}
        base_floor = int(getattr(strat, "min_history_bars", 65)) + 60
        train_win = int(ml_ov.get("ml_train_window_days", getattr(strat, "ml_train_window_days", 500)) or 750)
        horizon = max(1, int(ml_ov.get("ml_horizon_days", getattr(strat, "ml_horizon_days", 10))))
        return max(base_floor, train_win + horizon + 150)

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

        strat = ctx.config.strategy
        ml_ov = (getattr(strat, "model_overrides", None) or {}).get("alpha_ml") or {}
        feat_panels = dict(ctx.equity_atomic_z)
        feature_subset = str(ml_ov.get("ml_feature_subset", "all") or "all").strip().lower()
        if feature_subset == "core_active_pit":
            from astock_quant.strategy.factors import FACTOR_REGISTRY

            filtered = {
                k: v
                for k, v in feat_panels.items()
                if FACTOR_REGISTRY.has(k)
                and (
                    FACTOR_REGISTRY.get(k).status == "active"
                    or (
                        FACTOR_REGISTRY.get(k).family == "fundamental_quality"
                        and k != "earnings_surprise_pos"
                    )
                )
            }
            if filtered:
                feat_panels = filtered
        elif feature_subset == "no_risk_style" or bool(ml_ov.get("ml_exclude_risk_style", False)):
            from astock_quant.strategy.factors import FACTOR_REGISTRY

            filtered = {
                k: v
                for k, v in feat_panels.items()
                if not (FACTOR_REGISTRY.has(k) and FACTOR_REGISTRY.get(k).status == "risk_style")
            }
            if filtered:
                feat_panels = filtered

        ml_out = run_rolling_ml_alpha(
            feature_panels=feat_panels,
            close_df=ctx.equity_close,
            valid_mask=ctx.equity_mask,
            horizon_days=int(ml_ov.get("ml_horizon_days", getattr(strat, "ml_horizon_days", 10))),
            retrain_interval_days=int(
                ml_ov.get("ml_retrain_interval_days", getattr(strat, "ml_retrain_interval_days", 60))
            ),
            train_window_days=int(
                ml_ov.get("ml_train_window_days", getattr(strat, "ml_train_window_days", 500))
            ),
            lgbm_weight=float(ml_ov.get("ml_lgbm_weight", getattr(strat, "ml_lgbm_weight", 0.65))),
            log_float_mv=ctx.log_float_mv,
            log_adv20=ctx.log_adv20,
            industry_map=ctx.industry_map,
            neutralize_strength=ctx.neutralize_strength,
            select_top_k_features=ml_ov.get("ml_select_top_k_features"),
            collinear_corr_threshold=float(ml_ov.get("ml_collinear_corr_threshold", 0.85)),
            time_decay_halflife=ml_ov.get("ml_time_decay_halflife"),
            lgbm_objective=str(ml_ov.get("ml_lgbm_objective", "regression")),
            secondary_horizon_days=ml_ov.get("ml_secondary_horizon_days"),
            head_sample_weight_mult=float(
                ml_ov.get("ml_head_sample_weight_mult", getattr(strat, "ml_head_sample_weight_mult", 2.5))
            ),
            head_label_clip_lower=ml_ov.get(
                "ml_head_label_clip_lower", getattr(strat, "ml_head_label_clip_lower", -1.0)
            ),
            head_focused_ranker=bool(
                ml_ov.get("ml_head_focused_ranker", getattr(strat, "ml_head_focused_ranker", True))
            ),
            vol_adjust_label=bool(ml_ov.get("ml_vol_adjust_label", False)),
            ridge_alpha_per_row=ml_ov.get("ml_ridge_alpha_per_row"),
            weight_ema_alpha=float(ml_ov.get("ml_weight_ema_alpha", 1.0)),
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
