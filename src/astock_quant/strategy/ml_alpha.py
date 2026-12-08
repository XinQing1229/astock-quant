from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.strategy.factors.registry import normalize_cross_section_panel

logger = logging.getLogger(__name__)


def _norm_ppf_approx(p: np.ndarray) -> np.ndarray:
    """Fast Beasley-Springer-Moro inverse standard normal CDF (zero scipy dependency)."""
    p_clip = np.clip(p.astype(float), 1e-6, 1.0 - 1e-6)
    a = np.array(
        [-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
         1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00]
    )
    b = np.array(
        [-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
         6.680131188771972e01, -1.328068155288572e01]
    )
    c = np.array(
        [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
         -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00]
    )
    d = np.array(
        [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00,
         3.754408661907416e00]
    )
    plow = 0.02425
    phigh = 1.0 - plow
    out = np.empty_like(p_clip)

    low_m = p_clip < plow
    high_m = p_clip > phigh
    mid_m = (~low_m) & (~high_m)

    if np.any(low_m):
        q = np.sqrt(-2.0 * np.log(p_clip[low_m]))
        num = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
        den = ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        out[low_m] = num / den
    if np.any(mid_m):
        q = p_clip[mid_m] - 0.5
        r = q * q
        num = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
        den = (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        out[mid_m] = num / den
    if np.any(high_m):
        q = np.sqrt(-2.0 * np.log(1.0 - p_clip[high_m]))
        num = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
        den = ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        out[high_m] = -num / den
    return out


def compute_excess_return_label(
    close_df: pd.DataFrame,
    valid_mask: pd.DataFrame,
    *,
    horizon_days: int = 10,
    log_float_mv: pd.DataFrame | None = None,
    log_adv20: pd.DataFrame | None = None,
    industry_map: dict[str, str] | None = None,
    neutralize_strength: float = 0.85,
) -> pd.DataFrame:
    """Strictly causal label y_{i,t} = RankNorm(Neutralized(close[t+1+H] / close[t+1] - 1)).

    Start at t+1 (not t) to eliminate same-day close-to-close noise and execution leakage.
    """
    h = max(1, int(horizon_days))
    c_clean = close_df.replace(0.0, np.nan)
    fwd_ret = (c_clean.shift(-(h + 1)) / c_clean.shift(-1)) - 1.0
    fwd_ret = fwd_ret.replace([np.inf, -np.inf], np.nan)

    neut = normalize_cross_section_panel(
        fwd_ret,
        valid_mask=valid_mask,
        log_adv20=log_adv20,
        log_float_mv=log_float_mv,
        industry_map=industry_map,
        neutralize_strength=neutralize_strength,
    )

    arr = neut.to_numpy(dtype=float, copy=True)
    out = np.full_like(arr, np.nan)
    for t in range(arr.shape[0]):
        row = arr[t]
        fin = np.isfinite(row)
        cnt = int(np.sum(fin))
        if cnt < 3:
            continue
        vals = row[fin]
        order = np.argsort(vals, kind="mergesort")
        ranks = np.empty(cnt, dtype=float)
        ranks[order] = np.arange(1, cnt + 1, dtype=float)
        pct = (ranks - 0.5) / float(cnt)
        out[t, fin] = np.clip(_norm_ppf_approx(pct), -3.0, 3.0)
    return pd.DataFrame(out, index=close_df.index, columns=close_df.columns)


def _zscore_row(arr: np.ndarray, mask: np.ndarray) -> np.ndarray:
    out = np.full_like(arr, np.nan, dtype=float)
    fin = np.isfinite(arr) & mask
    if int(np.sum(fin)) < 2:
        out[fin] = 0.0
        return out
    vals = arr[fin]
    std = float(np.std(vals))
    if std <= 1e-12:
        out[fin] = 0.0
    else:
        out[fin] = np.clip((vals - float(np.mean(vals))) / std, -3.0, 3.0)
    return out


class _NumpyRidge:
    """Zero-dependency closed-form Ridge regression fallback."""

    def __init__(self, alpha: float = 300.0) -> None:
        self.alpha = float(alpha)
        self.coef_: np.ndarray = np.empty(0, dtype=float)
        self.intercept_: float = 0.0

    def fit(self, X: np.ndarray, y: np.ndarray) -> _NumpyRidge:
        n, p = X.shape
        x_mean = np.mean(X, axis=0)
        y_mean = float(np.mean(y))
        Xc = X - x_mean
        yc = y - y_mean
        gram = Xc.T @ Xc
        gram[np.diag_indices(p)] += self.alpha
        rhs = Xc.T @ yc
        try:
            self.coef_ = np.linalg.solve(gram, rhs)
        except np.linalg.LinAlgError:
            self.coef_ = np.linalg.lstsq(gram, rhs, rcond=None)[0]
        self.intercept_ = y_mean - float(x_mean @ self.coef_)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        return X @ self.coef_ + self.intercept_


@dataclass
class MLAlphaOutput:
    pred_z: pd.DataFrame
    feature_importance: dict[str, float] = field(default_factory=dict)
    retrain_dates: list[str] = field(default_factory=list)
    backend: str = "numpy_ridge"


def run_rolling_ml_alpha(
    feature_panels: dict[str, pd.DataFrame],
    close_df: pd.DataFrame,
    valid_mask: pd.DataFrame,
    *,
    horizon_days: int = 10,
    retrain_interval_days: int = 60,
    train_window_days: int = 500,
    lgbm_weight: float = 0.65,
    log_float_mv: pd.DataFrame | None = None,
    log_adv20: pd.DataFrame | None = None,
    industry_map: dict[str, str] | None = None,
    neutralize_strength: float = 0.70,
    min_train_rows: int = 300,
) -> MLAlphaOutput:
    """Strictly causal rolling LightGBM + Ridge excess-return predictor with H+1 embargo.

    At every retrain anchor index `t_idx`, training rows strictly satisfy:
      row_idx <= t_idx - (H + 2)
    because label at row `s` uses `close[s + H + 1]`, so requiring `s + H + 1 <= t_idx - 1`
    guarantees zero lookahead even at day `t_idx` open/preclose.
    """
    dates = list(close_df.index)
    codes = list(close_df.columns)
    T, N = len(dates), len(codes)
    if T == 0 or N == 0 or not feature_panels:
        return MLAlphaOutput(pred_z=pd.DataFrame(index=dates, columns=codes, dtype=float))

    feat_names = sorted(feature_panels.keys())
    F = len(feat_names)
    X_cube = np.full((T, N, F), np.nan, dtype=float)
    for f_idx, fname in enumerate(feat_names):
        panel = feature_panels[fname].reindex(index=dates, columns=codes)
        X_cube[:, :, f_idx] = panel.to_numpy(dtype=float)

    mask_arr = valid_mask.reindex(index=dates, columns=codes).fillna(False).to_numpy(dtype=bool)
    label_df = compute_excess_return_label(
        close_df=close_df,
        valid_mask=valid_mask,
        horizon_days=horizon_days,
        log_float_mv=log_float_mv,
        log_adv20=log_adv20,
        industry_map=industry_map,
        neutralize_strength=max(0.5, neutralize_strength),
    )
    y_mat = label_df.to_numpy(dtype=float)

    # Detect available ML backends cleanly
    lgb_cls: Any = None
    ridge_cls: Any = None
    try:
        from lightgbm import LGBMRegressor  # type: ignore[import-untyped]

        lgb_cls = LGBMRegressor
    except Exception:
        lgb_cls = None
    try:
        from sklearn.linear_model import Ridge  # type: ignore[import-untyped]

        ridge_cls = Ridge
    except Exception:
        ridge_cls = None

    backend = (
        "lgbm+ridge"
        if (lgb_cls is not None and ridge_cls is not None)
        else ("lgbm+numpy_ridge" if lgb_cls is not None else ("sklearn_ridge" if ridge_cls is not None else "numpy_ridge"))
    )

    h = max(1, int(horizon_days))
    embargo = h + 2  # s + h + 1 <= t - 1 => s <= t - (h + 2)
    step = max(5, int(retrain_interval_days))
    win = max(0, int(train_window_days))
    w_lgb = float(np.clip(lgbm_weight, 0.0, 1.0)) if lgb_cls is not None else 0.0

    pred_arr = np.full((T, N), np.nan, dtype=float)
    retrain_dates: list[str] = []
    imp_accum = np.zeros(F, dtype=float)
    imp_count = 0

    # Earliest index with enough history to attempt first fit
    min_start_idx = max(embargo + 40, 65)
    t_anchor = min_start_idx
    while t_anchor < T:
        train_end_excl = t_anchor - embargo + 1  # inclusive last row is t_anchor - embargo
        if train_end_excl <= 0:
            t_anchor += step
            continue
        train_start = max(0, train_end_excl - win) if win > 0 else 0

        # Flatten valid training samples
        sub_mask = mask_arr[train_start:train_end_excl] & np.isfinite(y_mat[train_start:train_end_excl])
        if int(np.sum(sub_mask)) < min_train_rows:
            t_anchor += step
            continue

        X_tr_raw = X_cube[train_start:train_end_excl][sub_mask]
        y_tr = y_mat[train_start:train_end_excl][sub_mask]

        # Impute missing standardized feature values with 0.0 (cross-sectional mean)
        X_tr = np.where(np.isfinite(X_tr_raw), X_tr_raw, 0.0)

        # Fit Ridge model
        if ridge_cls is not None:
            ridge_model = ridge_cls(alpha=300.0)
        else:
            ridge_model = _NumpyRidge(alpha=300.0)
        ridge_model.fit(X_tr, y_tr)

        # Fit shallow regularized LightGBM model when available
        lgb_model: Any = None
        if lgb_cls is not None and w_lgb > 1e-6:
            min_leaf = max(20, min(300, len(y_tr) // 25))
            lgb_model = lgb_cls(
                n_estimators=160,
                learning_rate=0.03,
                max_depth=4,
                num_leaves=12,
                min_child_samples=min_leaf,
                subsample=0.8,
                subsample_freq=1,
                colsample_bytree=0.7,
                reg_alpha=5.0,
                reg_lambda=10.0,
                random_state=42,
                n_jobs=1,
                verbose=-1,
            )
            try:
                lgb_model.fit(X_tr, y_tr)
                fi = getattr(lgb_model, "feature_importances_", None)
                if fi is not None and len(fi) == F:
                    fi_arr = np.asarray(fi, dtype=float)
                    s_fi = float(np.sum(fi_arr))
                    if s_fi > 0:
                        imp_accum += fi_arr / s_fi
                        imp_count += 1
            except Exception as exc:
                logger.debug("LightGBM fit failed at %s, falling back to Ridge: %s", dates[t_anchor], exc)
                lgb_model = None

        retrain_dates.append(dates[t_anchor])

        pred_end = min(T, t_anchor + step)
        for t_p in range(t_anchor, pred_end):
            row_mask = mask_arr[t_p]
            if not np.any(row_mask):
                continue
            X_te_raw = X_cube[t_p, row_mask, :]
            X_te = np.where(np.isfinite(X_te_raw), X_te_raw, 0.0)

            p_ridge_sub = np.asarray(ridge_model.predict(X_te), dtype=float)
            p_ridge_full = np.full(N, np.nan, dtype=float)
            p_ridge_full[row_mask] = p_ridge_sub
            z_ridge = _zscore_row(p_ridge_full, row_mask)

            if lgb_model is not None:
                p_lgb_sub = np.asarray(lgb_model.predict(X_te), dtype=float)
                p_lgb_full = np.full(N, np.nan, dtype=float)
                p_lgb_full[row_mask] = p_lgb_sub
                z_lgb = _zscore_row(p_lgb_full, row_mask)
                blended = w_lgb * z_lgb + (1.0 - w_lgb) * z_ridge
                pred_arr[t_p] = _zscore_row(blended, row_mask)
            else:
                pred_arr[t_p] = z_ridge

        t_anchor = pred_end

    feat_imp: dict[str, float] = {}
    if imp_count > 0:
        avg_imp = imp_accum / float(imp_count)
        feat_imp = {
            fname: round(float(avg_imp[i]), 4)
            for i, fname in enumerate(feat_names)
        }

    return MLAlphaOutput(
        pred_z=pd.DataFrame(pred_arr, index=dates, columns=codes),
        feature_importance=feat_imp,
        retrain_dates=retrain_dates,
        backend=backend,
    )
