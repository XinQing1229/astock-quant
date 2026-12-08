from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.strategy.models.base import (
    AlphaContext,
    AlphaModelSpec,
    BaseAlphaModel,
    EquityAlphaResult,
    register_alpha_model,
)
from astock_quant.strategy.models.static_alpha import STATIC_FAMILY_LABELS


def spearman_row_ic(factor_df: pd.DataFrame, fwd_df: pd.DataFrame, min_valid: int = 12) -> pd.Series:
    mask = factor_df.notna() & fwd_df.notna()
    counts = mask.sum(axis=1)
    fr = factor_df.where(mask).rank(axis=1)
    rr = fwd_df.where(mask).rank(axis=1)
    ic = fr.corrwith(rr, axis=1)
    return ic.where(counts >= min_valid)


@register_alpha_model(
    AlphaModelSpec(
        name="alpha_icir",
        label="因果滚动IC-IR",
        description="基于过去120交易日严格H+1隔离滚动Spearman IC-IR动态调整4大家族权重",
        supports_factor_lab=True,
        needs_all_factors=False,
        calibration_method="logistic",
    )
)
class IcirAlphaModel(BaseAlphaModel):
    """Strictly causal rolling IC-IR dynamic family weighting with H+1 embargo."""

    def compute_weights_panel(self, ctx: AlphaContext) -> pd.DataFrame:
        families = list(ctx.prior_weights.keys())
        H = max(1, int(getattr(ctx.config.strategy, "icir_horizon_days", 10)))
        W = max(20, int(getattr(ctx.config.strategy, "icir_lookback_days", 120)))
        shrink = float(np.clip(getattr(ctx.config.strategy, "icir_shrinkage", 0.50), 0.0, 1.0))

        fwd_h = (ctx.equity_close.shift(-H) / ctx.equity_close.replace(0.0, np.nan)) - 1.0

        ic_series: dict[str, pd.Series] = {}
        for fam in families:
            fz = ctx.equity_family_z[fam].reindex(index=ctx.dates, columns=ctx.equity_close.columns)
            ic_series[fam] = spearman_row_ic(fz, fwd_h, min_valid=12)

        ic_df = pd.DataFrame(ic_series, index=ctx.dates)
        embargo = H + 1
        ic_embargoed = ic_df.shift(embargo)

        roll_mean = ic_embargoed.rolling(window=W, min_periods=max(20, W // 3)).mean()
        roll_std = ic_embargoed.rolling(window=W, min_periods=max(20, W // 3)).std().clip(lower=0.02)
        icir_raw = (roll_mean / roll_std).clip(lower=0.0)

        w_df = pd.DataFrame(index=ctx.dates, columns=families, dtype=float)
        prior_vec = np.array([ctx.prior_weights[f] for f in families], dtype=float)

        for dt in ctx.dates:
            row_vals = icir_raw.loc[dt].to_numpy(dtype=float)
            if not np.all(np.isfinite(row_vals)) or float(np.sum(row_vals)) <= 1e-9:
                w_df.loc[dt] = prior_vec
                continue
            icir_norm = row_vals / float(np.sum(row_vals))
            blended = (1.0 - shrink) * icir_norm + shrink * prior_vec
            blended = np.clip(blended, 0.05, 0.50)
            blended = blended / float(np.sum(blended))
            w_df.loc[dt] = blended

        return w_df

    def compute_equity_z(self, ctx: AlphaContext) -> EquityAlphaResult:
        families = list(ctx.prior_weights.keys())
        if len(ctx.equity_codes) < 15:
            comp = pd.DataFrame(0.0, index=ctx.dates, columns=ctx.equity_codes, dtype=float)
            for fam, w in ctx.prior_weights.items():
                fz = ctx.equity_family_z.get(fam)
                if fz is not None:
                    comp = comp + fz.fillna(0.0) * float(w)
            return EquityAlphaResult(
                raw_composite_z=comp,
                weights_by_date={dt: dict(ctx.prior_weights) for dt in ctx.dates},
                component_z=dict(ctx.equity_family_z),
                component_labels=dict(STATIC_FAMILY_LABELS),
            )

        w_df = self.compute_weights_panel(ctx)
        comp = pd.DataFrame(0.0, index=ctx.dates, columns=ctx.equity_codes, dtype=float)
        for fam in families:
            comp = comp + ctx.equity_family_z[fam].fillna(0.0).mul(w_df[fam], axis=0)

        weights_by_date = {
            dt: {fam: round(float(w_df.loc[dt, fam]), 4) for fam in families}
            for dt in ctx.dates
        }
        return EquityAlphaResult(
            raw_composite_z=comp,
            weights_by_date=weights_by_date,
            component_z=dict(ctx.equity_family_z),
            component_labels=dict(STATIC_FAMILY_LABELS),
        )
