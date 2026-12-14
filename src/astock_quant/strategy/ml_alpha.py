from __future__ import annotations

import logging
import math
import os
from concurrent.futures import ThreadPoolExecutor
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
    industry_map: dict[str, str] | pd.DataFrame | None = None,
    neutralize_strength: float = 0.85,
    vol_adjust_label: bool = False,
) -> pd.DataFrame:
    """Strictly causal label y_{i,t} = RankNorm(Neutralized(close[t+1+H] / close[t+1] - 1)).

    Start at t+1 (not t) to eliminate same-day close-to-close noise and execution leakage.
    When vol_adjust_label=True, scales forward returns by strictly causal trailing 20d volatility
    (computed using closes up to day t) before cross-sectional neutralization.
    """
    h = max(1, int(horizon_days))
    c_clean = close_df.replace(0.0, np.nan)
    fwd_ret = (c_clean.shift(-(h + 1)) / c_clean.shift(-1)) - 1.0
    if vol_adjust_label:
        vol20 = c_clean.pct_change(fill_method=None).rolling(20, min_periods=10).std().clip(lower=0.01)
        fwd_ret = fwd_ret / vol20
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
    """Zero-dependency closed-form Ridge regression fallback (with optional sample weights)."""

    def __init__(self, alpha: float = 300.0) -> None:
        self.alpha = float(alpha)
        self.coef_: np.ndarray = np.empty(0, dtype=float)
        self.intercept_: float = 0.0

    def fit(self, X: np.ndarray, y: np.ndarray, sample_weight: np.ndarray | None = None) -> _NumpyRidge:
        n, p = X.shape
        if sample_weight is not None and len(sample_weight) == n:
            w = np.asarray(sample_weight, dtype=float)
            w_sum = float(np.sum(w))
            if w_sum > 1e-12:
                w_norm = w * (float(n) / w_sum)
                x_mean = np.average(X, axis=0, weights=w_norm)
                y_mean = float(np.average(y, weights=w_norm))
                sw = np.sqrt(np.maximum(w_norm, 0.0))
                Xc = (X - x_mean) * sw[:, None]
                yc = (y - y_mean) * sw
            else:
                x_mean = np.mean(X, axis=0)
                y_mean = float(np.mean(y))
                Xc = X - x_mean
                yc = y - y_mean
        else:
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


def _select_causal_orthogonal_features(
    X_win: np.ndarray,
    y_win: np.ndarray,
    sub_mask: np.ndarray,
    *,
    max_features: int = 16,
    corr_threshold: float = 0.85,
) -> np.ndarray:
    """Strictly causal in-window |ICIR| ranking + greedy collinearity pruning."""
    W_t, _, F = X_win.shape
    if F <= max_features and corr_threshold >= 0.999:
        return np.arange(F, dtype=int)

    ic_mat = np.full((W_t, F), np.nan, dtype=float)
    for t in range(W_t):
        m = sub_mask[t]
        cnt = int(np.sum(m))
        if cnt < 12:
            continue
        yt = y_win[t, m]
        yc = yt - float(np.mean(yt))
        yn = float(np.sqrt(np.sum(yc * yc)))
        if yn <= 1e-12:
            continue
        Xt_clean = X_win[t, m, :]
        Xc = Xt_clean - np.mean(Xt_clean, axis=0, keepdims=True)
        xn = np.sqrt(np.sum(Xc * Xc, axis=0))
        valid_f = xn > 1e-12
        if np.any(valid_f):
            ic_mat[t, valid_f] = (Xc[:, valid_f].T @ yc) / (xn[valid_f] * yn)

    abs_icir = np.zeros(F, dtype=float)
    for f in range(F):
        col = ic_mat[:, f]
        fin = np.isfinite(col)
        if int(np.sum(fin)) >= 10:
            vals = col[fin]
            abs_icir[f] = abs(float(np.mean(vals))) / (float(np.std(vals)) + 1e-6)

    order = np.argsort(-abs_icir, kind="mergesort")

    X_flat = X_win[sub_mask]
    if X_flat.shape[0] > 40000:
        stride = max(1, X_flat.shape[0] // 40000)
        X_flat = X_flat[::stride]
    Xc_all = X_flat - np.mean(X_flat, axis=0, keepdims=True)
    norms = np.sqrt(np.sum(Xc_all * Xc_all, axis=0))
    norms = np.where(norms > 1e-12, norms, 1.0)
    X_unit = Xc_all / norms

    selected: list[int] = []
    for f_idx in order:
        if len(selected) >= max_features:
            break
        if not selected:
            selected.append(int(f_idx))
            continue
        corrs = np.abs(X_unit[:, int(f_idx)] @ X_unit[:, selected])
        if float(np.max(corrs)) <= corr_threshold:
            selected.append(int(f_idx))

    if not selected:
        selected = [int(order[0])]
    return np.asarray(selected, dtype=int)


def _to_ranker_relevance(
    y_win: np.ndarray,
    sub_mask: np.ndarray,
    *,
    head_focused: bool = False,
) -> tuple[np.ndarray, list[int]]:
    """Convert per-date continuous excess-return labels into 0..4 integer relevance grades + group sizes.

    When head_focused=True, allocates finer grades to the long-only top tail:
    bottom 60% -> 0, 60-80% -> 1, 80-90% -> 2, 90-97% -> 3, top 3% -> 4.
    """
    W_t = y_win.shape[0]
    rel_list: list[np.ndarray] = []
    groups: list[int] = []
    for t in range(W_t):
        m = sub_mask[t]
        cnt = int(np.sum(m))
        if cnt == 0:
            continue
        yt = y_win[t, m]
        order = np.argsort(yt, kind="mergesort")
        ranks = np.empty(cnt, dtype=float)
        ranks[order] = np.arange(cnt, dtype=float)
        pct = ranks / float(cnt)
        if head_focused:
            grades = np.zeros(cnt, dtype=int)
            grades[pct >= 0.60] = 1
            grades[pct >= 0.80] = 2
            grades[pct >= 0.90] = 3
            grades[pct >= 0.97] = 4
        else:
            grades = np.floor(pct * 5.0).astype(int)
            grades = np.clip(grades, 0, 4)
        rel_list.append(grades)
        groups.append(cnt)
    if not rel_list:
        return np.empty(0, dtype=int), []
    return np.concatenate(rel_list), groups


@dataclass
class MLAlphaOutput:
    pred_z: pd.DataFrame
    feature_importance: dict[str, float] = field(default_factory=dict)
    retrain_dates: list[str] = field(default_factory=list)
    backend: str = "numpy_ridge"


def _run_rolling_ml_horizons(
    *,
    X_clean: np.ndarray,
    mask_arr: np.ndarray,
    feat_names: list[str],
    dates: list[str],
    codes: list[str],
    close_df: pd.DataFrame,
    valid_mask: pd.DataFrame,
    horizons: list[int],
    retrain_interval_days: int,
    train_window_days: int,
    lgbm_weight: float,
    log_float_mv: pd.DataFrame | None,
    log_adv20: pd.DataFrame | None,
    industry_map: dict[str, str] | pd.DataFrame | None,
    neutralize_strength: float,
    min_train_rows: int,
    select_top_k_features: int | None,
    collinear_corr_threshold: float,
    time_decay_halflife: float | None,
    lgbm_objective: str,
    head_sample_weight_mult: float = 1.0,
    head_label_clip_lower: float | None = None,
    head_focused_ranker: bool = False,
    vol_adjust_label: bool = False,
    ridge_alpha_per_row: float | None = None,
    weight_ema_alpha: float = 1.0,
    n_jobs: int | None = None,
) -> list[MLAlphaOutput]:
    T, N, F = X_clean.shape

    lgb_reg_cls: Any = None
    lgb_rank_cls: Any = None
    ridge_cls: Any = None
    try:
        from lightgbm import LGBMRanker, LGBMRegressor  # type: ignore[import-untyped]

        lgb_reg_cls = LGBMRegressor
        lgb_rank_cls = LGBMRanker
    except Exception:
        lgb_reg_cls = None
        lgb_rank_cls = None
    try:
        from sklearn.linear_model import Ridge  # type: ignore[import-untyped]

        ridge_cls = Ridge
    except Exception:
        ridge_cls = None

    obj_norm = str(lgbm_objective or "regression").lower().strip()
    use_ranker = obj_norm == "lambdarank" and lgb_rank_cls is not None
    lgb_available = (lgb_rank_cls is not None) if use_ranker else (lgb_reg_cls is not None)
    step = max(5, int(retrain_interval_days))
    win = max(0, int(train_window_days))
    w_lgb = float(np.clip(lgbm_weight, 0.0, 1.0)) if lgb_available else 0.0
    lgb_active = lgb_available and w_lgb > 1e-6
    backend = (
        f"lgbm_{obj_norm}+ridge"
        if (lgb_active and ridge_cls is not None)
        else (
            f"lgbm_{obj_norm}+numpy_ridge"
            if lgb_active
            else ("sklearn_ridge" if ridge_cls is not None else "numpy_ridge")
        )
    )
    use_feat_sel = select_top_k_features is not None and select_top_k_features > 0

    horizon_specs: list[tuple[int, np.ndarray, list[int]]] = []
    tasks: list[tuple[int, int]] = []
    for h_idx, h_raw in enumerate(horizons):
        h = max(1, int(h_raw))
        embargo = h + 2
        label_df = compute_excess_return_label(
            close_df=close_df,
            valid_mask=valid_mask,
            horizon_days=h,
            log_float_mv=log_float_mv,
            log_adv20=log_adv20,
            industry_map=industry_map,
            neutralize_strength=max(0.5, neutralize_strength),
            vol_adjust_label=vol_adjust_label,
        )
        y_mat = label_df.to_numpy(dtype=float)
        min_start_idx = max(embargo + 40, 65)
        anchors = list(range(min_start_idx, T, step))
        horizon_specs.append((embargo, y_mat, anchors))
        for a in anchors:
            tasks.append((h_idx, a))

    cpu_cnt = max(1, int(os.cpu_count() or 1))
    total_threads = min(8, cpu_cnt) if (n_jobs is None or int(n_jobs) <= 0) else max(1, int(n_jobs))
    if len(tasks) >= 2 and total_threads >= 2:
        win_workers = min(len(tasks), min(4, total_threads))
        lgb_threads = max(1, total_threads // win_workers)
    else:
        win_workers = 1
        lgb_threads = total_threads

    def _fit_and_predict_task(
        task: tuple[int, int],
    ) -> tuple[int, int, str, list[tuple[int, np.ndarray]], np.ndarray | None] | None:
        h_idx, t_anchor = task
        embargo, y_mat, _ = horizon_specs[h_idx]
        train_end_excl = t_anchor - embargo + 1
        if train_end_excl <= 0:
            return None
        train_start = max(0, train_end_excl - win) if win > 0 else 0

        sub_mask = mask_arr[train_start:train_end_excl] & np.isfinite(y_mat[train_start:train_end_excl])
        if int(np.sum(sub_mask)) < min_train_rows:
            return None

        X_win = X_clean[train_start:train_end_excl]
        y_win = y_mat[train_start:train_end_excl]
        if use_feat_sel:
            sel_idx = _select_causal_orthogonal_features(
                X_win,
                y_win,
                sub_mask,
                max_features=int(select_top_k_features or F),
                corr_threshold=float(collinear_corr_threshold),
            )
            X_tr = X_win[sub_mask][:, sel_idx]
        else:
            sel_idx = None
            X_tr = X_win[sub_mask]
        y_tr = y_win[sub_mask]

        sample_w: np.ndarray | None = None
        if time_decay_halflife is not None and float(time_decay_halflife) > 0.0:
            hl = float(time_decay_halflife)
            W_t = train_end_excl - train_start
            ages = np.arange(W_t - 1, -1, -1, dtype=float)
            day_w = np.power(0.5, ages / hl)
            row_day_w = np.broadcast_to(day_w[:, None], sub_mask.shape)
            sample_w = row_day_w[sub_mask]
        y_tr_reg = (
            np.maximum(y_tr, float(head_label_clip_lower))
            if head_label_clip_lower is not None
            else y_tr
        )
        reg_sample_w: np.ndarray | None = sample_w
        if float(head_sample_weight_mult) > 1.0 + 1e-9:
            mult = float(head_sample_weight_mult)
            head_w = np.ones_like(y_tr, dtype=float)
            head_w[y_tr >= 0.8416] = 1.0 + 0.5 * (mult - 1.0)
            head_w[y_tr >= 1.2816] = mult
            reg_sample_w = head_w if sample_w is None else (sample_w * head_w)
        if reg_sample_w is not None:
            w_mean = float(np.mean(reg_sample_w))
            if w_mean > 1e-12:
                reg_sample_w = reg_sample_w / w_mean

        ridge_alpha = (
            max(1.0, float(ridge_alpha_per_row) * float(len(y_tr)))
            if (ridge_alpha_per_row is not None and float(ridge_alpha_per_row) > 0.0)
            else 300.0
        )
        if ridge_cls is not None:
            ridge_model = ridge_cls(alpha=ridge_alpha)
            if reg_sample_w is not None:
                ridge_model.fit(X_tr, y_tr_reg, sample_weight=reg_sample_w)
            else:
                ridge_model.fit(X_tr, y_tr_reg)
        else:
            ridge_model = _NumpyRidge(alpha=ridge_alpha)
            ridge_model.fit(X_tr, y_tr_reg, sample_weight=reg_sample_w)

        lgb_model: Any = None
        imp_vec: np.ndarray | None = None
        if lgb_available and w_lgb > 1e-6:
            min_leaf = max(20, min(300, len(y_tr) // 25))
            if use_ranker:
                y_rel, groups = _to_ranker_relevance(
                    y_win,
                    sub_mask,
                    head_focused=bool(head_focused_ranker),
                )
                lgb_model = lgb_rank_cls(
                    objective="lambdarank",
                    lambdarank_truncation_level=20,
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
                    deterministic=True,
                    n_jobs=lgb_threads,
                    verbose=-1,
                )
                try:
                    fit_kwargs: dict[str, Any] = {"group": groups}
                    if sample_w is not None:
                        fit_kwargs["sample_weight"] = sample_w
                    lgb_model.fit(X_tr, y_rel, **fit_kwargs)
                except Exception as exc:
                    logger.debug("LGBMRanker fit failed at %s, falling back to Ridge: %s", dates[t_anchor], exc)
                    lgb_model = None
            else:
                reg_obj = "huber" if obj_norm == "huber" else "regression"
                lgb_model = lgb_reg_cls(
                    objective=reg_obj,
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
                    deterministic=True,
                    n_jobs=lgb_threads,
                    verbose=-1,
                )
                try:
                    if reg_sample_w is not None:
                        lgb_model.fit(X_tr, y_tr_reg, sample_weight=reg_sample_w)
                    else:
                        lgb_model.fit(X_tr, y_tr_reg)
                except Exception as exc:
                    logger.debug("LightGBM fit failed at %s, falling back to Ridge: %s", dates[t_anchor], exc)
                    lgb_model = None

            if lgb_model is not None:
                fi = getattr(lgb_model, "feature_importances_", None)
                expected_len = F if sel_idx is None else len(sel_idx)
                if fi is not None and len(fi) == expected_len:
                    fi_arr = np.asarray(fi, dtype=float)
                    s_fi = float(np.sum(fi_arr))
                    if s_fi > 0:
                        if sel_idx is None:
                            imp_vec = fi_arr / s_fi
                        else:
                            imp_vec = np.zeros(F, dtype=float)
                            imp_vec[sel_idx] = fi_arr / s_fi

        if imp_vec is None:
            coef = getattr(ridge_model, "coef_", None)
            expected_len = F if sel_idx is None else len(sel_idx)
            if coef is not None and len(coef) == expected_len:
                c_abs = np.abs(np.asarray(coef, dtype=float))
                s_c = float(np.sum(c_abs))
                if s_c > 0:
                    if sel_idx is None:
                        imp_vec = c_abs / s_c
                    else:
                        imp_vec = np.zeros(F, dtype=float)
                        imp_vec[sel_idx] = c_abs / s_c

        ema_a = float(np.clip(weight_ema_alpha, 0.05, 1.0))
        use_coef_ema = (ema_a < 1.0 - 1e-9) and (sel_idx is None)
        ridge_coef_raw: np.ndarray | None = None
        if use_coef_ema:
            raw_c = getattr(ridge_model, "coef_", None)
            if raw_c is not None and len(raw_c) == F:
                ridge_coef_raw = np.asarray(raw_c, dtype=float).copy()

        pred_end = min(T, t_anchor + step)
        preds_out: list[tuple[int, np.ndarray]] = []
        lgb_preds_out: list[tuple[int, np.ndarray]] | None = [] if (use_coef_ema and lgb_model is not None) else None
        for t_p in range(t_anchor, pred_end):
            row_mask = mask_arr[t_p]
            if not np.any(row_mask):
                continue
            X_te = X_clean[t_p, row_mask, :] if sel_idx is None else X_clean[t_p, row_mask, :][:, sel_idx]

            if use_coef_ema and ridge_coef_raw is not None:
                if lgb_model is not None and lgb_preds_out is not None:
                    p_lgb_sub = np.asarray(lgb_model.predict(X_te), dtype=float)
                    p_lgb_full = np.full(N, np.nan, dtype=float)
                    p_lgb_full[row_mask] = p_lgb_sub
                    lgb_preds_out.append((t_p, _zscore_row(p_lgb_full, row_mask)))
                continue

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
                preds_out.append((t_p, _zscore_row(blended, row_mask)))
            else:
                preds_out.append((t_p, z_ridge))

        return (h_idx, t_anchor, dates[t_anchor], preds_out, imp_vec, ridge_coef_raw, lgb_preds_out)

    if win_workers > 1:
        with ThreadPoolExecutor(max_workers=win_workers) as pool:
            task_results = list(pool.map(_fit_and_predict_task, tasks))
    else:
        task_results = [_fit_and_predict_task(t) for t in tasks]

    n_horizons = len(horizons)
    pred_arrs = [np.full((T, N), np.nan, dtype=float) for _ in range(n_horizons)]
    retrain_dates_list: list[list[str]] = [[] for _ in range(n_horizons)]
    imp_accums = [np.zeros(F, dtype=float) for _ in range(n_horizons)]
    imp_counts = [0 for _ in range(n_horizons)]
    prev_smooth_coefs: list[np.ndarray | None] = [None for _ in range(n_horizons)]
    ema_a = float(np.clip(weight_ema_alpha, 0.05, 1.0))

    for item in task_results:
        if item is None:
            continue
        h_idx, t_anchor, dt_str, preds_out, imp_vec, ridge_coef_raw, lgb_preds_out = item
        retrain_dates_list[h_idx].append(dt_str)
        if ridge_coef_raw is not None:
            prev_c = prev_smooth_coefs[h_idx]
            smooth_c = ridge_coef_raw if prev_c is None else (ema_a * ridge_coef_raw + (1.0 - ema_a) * prev_c)
            prev_smooth_coefs[h_idx] = smooth_c
            if imp_vec is None:
                c_abs = np.abs(smooth_c)
                s_c = float(np.sum(c_abs))
                if s_c > 0:
                    imp_vec = c_abs / s_c
            lgb_map = dict(lgb_preds_out) if lgb_preds_out is not None else {}
            pred_end = min(T, t_anchor + step)
            for t_p in range(t_anchor, pred_end):
                row_mask = mask_arr[t_p]
                if not np.any(row_mask):
                    continue
                p_ridge_full = np.full(N, np.nan, dtype=float)
                p_ridge_full[row_mask] = X_clean[t_p, row_mask, :] @ smooth_c
                z_ridge = _zscore_row(p_ridge_full, row_mask)
                if t_p in lgb_map:
                    blended = w_lgb * lgb_map[t_p] + (1.0 - w_lgb) * z_ridge
                    pred_arrs[h_idx][t_p] = _zscore_row(blended, row_mask)
                else:
                    pred_arrs[h_idx][t_p] = z_ridge
        else:
            for t_p, row_pred in preds_out:
                pred_arrs[h_idx][t_p] = row_pred
        if imp_vec is not None:
            imp_accums[h_idx] += imp_vec
            imp_counts[h_idx] += 1

    outputs: list[MLAlphaOutput] = []
    for h_idx in range(n_horizons):
        feat_imp: dict[str, float] = {}
        if imp_counts[h_idx] > 0:
            avg_imp = imp_accums[h_idx] / float(imp_counts[h_idx])
            feat_imp = {
                fname: round(float(avg_imp[i]), 4)
                for i, fname in enumerate(feat_names)
            }
        outputs.append(
            MLAlphaOutput(
                pred_z=pd.DataFrame(pred_arrs[h_idx], index=dates, columns=codes),
                feature_importance=feat_imp,
                retrain_dates=retrain_dates_list[h_idx],
                backend=backend,
            )
        )
    return outputs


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
    industry_map: dict[str, str] | pd.DataFrame | None = None,
    neutralize_strength: float = 0.70,
    min_train_rows: int = 300,
    select_top_k_features: int | None = None,
    collinear_corr_threshold: float = 0.85,
    time_decay_halflife: float | None = None,
    lgbm_objective: str = "regression",
    secondary_horizon_days: int | None = None,
    head_sample_weight_mult: float = 1.0,
    head_label_clip_lower: float | None = None,
    head_focused_ranker: bool = False,
    vol_adjust_label: bool = False,
    ridge_alpha_per_row: float | None = None,
    weight_ema_alpha: float = 1.0,
    n_jobs: int | None = None,
) -> MLAlphaOutput:
    """Strictly causal rolling LightGBM + Ridge excess-return predictor with H+1 embargo."""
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
    X_clean = np.where(np.isfinite(X_cube), X_cube, 0.0)

    mask_arr = valid_mask.reindex(index=dates, columns=codes).fillna(False).to_numpy(dtype=bool)

    horizons = [int(horizon_days)]
    if secondary_horizon_days is not None and int(secondary_horizon_days) != int(horizon_days):
        horizons.append(int(secondary_horizon_days))

    outputs = _run_rolling_ml_horizons(
        X_clean=X_clean,
        mask_arr=mask_arr,
        feat_names=feat_names,
        dates=dates,
        codes=codes,
        close_df=close_df,
        valid_mask=valid_mask,
        horizons=horizons,
        retrain_interval_days=retrain_interval_days,
        train_window_days=train_window_days,
        lgbm_weight=lgbm_weight,
        log_float_mv=log_float_mv,
        log_adv20=log_adv20,
        industry_map=industry_map,
        neutralize_strength=neutralize_strength,
        min_train_rows=min_train_rows,
        select_top_k_features=select_top_k_features,
        collinear_corr_threshold=collinear_corr_threshold,
        time_decay_halflife=time_decay_halflife,
        lgbm_objective=lgbm_objective,
        head_sample_weight_mult=head_sample_weight_mult,
        head_label_clip_lower=head_label_clip_lower,
        head_focused_ranker=head_focused_ranker,
        vol_adjust_label=vol_adjust_label,
        ridge_alpha_per_row=ridge_alpha_per_row,
        weight_ema_alpha=weight_ema_alpha,
        n_jobs=n_jobs,
    )
    primary_out = outputs[0]
    if len(outputs) == 1:
        return primary_out
    sec_out = outputs[1]

    p1 = primary_out.pred_z
    p2 = sec_out.pred_z
    both = p1.notna() & p2.notna()
    blended = (0.5 * p1.fillna(0.0) + 0.5 * p2.fillna(0.0)).where(both, p1.combine_first(p2))
    merged_imp: dict[str, float] = {}
    all_f = set(primary_out.feature_importance) | set(sec_out.feature_importance)
    for f in all_f:
        merged_imp[f] = round(
            0.5 * primary_out.feature_importance.get(f, 0.0)
            + 0.5 * sec_out.feature_importance.get(f, 0.0),
            4,
        )
    return MLAlphaOutput(
        pred_z=blended,
        feature_importance=merged_imp,
        retrain_dates=primary_out.retrain_dates,
        backend=f"{primary_out.backend}(dual_h={horizon_days}+{secondary_horizon_days})",
    )
