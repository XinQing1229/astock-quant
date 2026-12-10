from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class FactorInputs:
    """Aligned (T x N) panel inputs for strictly causal vectorized factor computation."""

    open_: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    typical_price: pd.DataFrame
    volume: pd.DataFrame
    amount: pd.DataFrame
    ret1: pd.DataFrame
    bench_ret1: pd.Series | None = None
    fundamentals: dict[str, pd.DataFrame] | None = None


@dataclass(frozen=True)
class FactorSpec:
    name: str
    source: str  # "Core" | "Qlib158" | "WQ101" | "GTJA191" | "BarraCNE5"
    family: str  # "trend_quality" | "tail_stability" | "volume_price_alpha" | "pullback_control" | "barra_style"
    status: str  # "active" | "reserve" | "risk_style"
    min_bars: int
    description: str
    compute_fn: Callable[[FactorInputs], pd.DataFrame]


class FactorRegistry:
    """Central registry for curated classic and active price-volume alpha factors."""

    def __init__(self) -> None:
        self._specs: dict[str, FactorSpec] = {}

    def register(self, spec: FactorSpec) -> FactorSpec:
        self._specs[spec.name] = spec
        return spec

    def get(self, name: str) -> FactorSpec:
        if name not in self._specs:
            raise KeyError(f"Unknown factor in registry: {name}")
        return self._specs[name]

    def has(self, name: str) -> bool:
        return name in self._specs

    def list_specs(
        self,
        *,
        source: str | None = None,
        family: str | None = None,
        status: str | None = None,
    ) -> list[FactorSpec]:
        specs = list(self._specs.values())
        if source is not None:
            specs = [s for s in specs if s.source == source]
        if family is not None:
            specs = [s for s in specs if s.family == family]
        if status is not None:
            specs = [s for s in specs if s.status == status]
        return specs

    def all_names(self) -> list[str]:
        return list(self._specs.keys())


FACTOR_REGISTRY = FactorRegistry()


def register_factor(
    *,
    name: str,
    source: str,
    family: str,
    status: str,
    min_bars: int,
    description: str,
) -> Callable[[Callable[[FactorInputs], pd.DataFrame]], Callable[[FactorInputs], pd.DataFrame]]:
    def _decorator(fn: Callable[[FactorInputs], pd.DataFrame]) -> Callable[[FactorInputs], pd.DataFrame]:
        FACTOR_REGISTRY.register(
            FactorSpec(
                name=name,
                source=source,
                family=family,
                status=status,
                min_bars=min_bars,
                description=description,
                compute_fn=fn,
            )
        )
        return fn

    return _decorator


def build_factor_inputs(
    *,
    open_: pd.DataFrame,
    high: pd.DataFrame,
    low: pd.DataFrame,
    close: pd.DataFrame,
    volume: pd.DataFrame,
    amount: pd.DataFrame,
    bench_ret1: pd.Series | None = None,
    fundamentals: dict[str, pd.DataFrame] | None = None,
) -> FactorInputs:
    """Construct aligned FactorInputs with typical price VWAP proxy (clean against daily_bars quirks)."""
    tp = (high + low + close) / 3.0
    ret1 = close.pct_change(1, fill_method=None)
    return FactorInputs(
        open_=open_,
        high=high,
        low=low,
        close=close,
        typical_price=tp,
        volume=volume,
        amount=amount,
        ret1=ret1,
        bench_ret1=bench_ret1,
        fundamentals=fundamentals,
    )


def compute_factor_panels(
    inputs: FactorInputs,
    names: list[str] | None = None,
) -> dict[str, pd.DataFrame]:
    target_names = names if names is not None else FACTOR_REGISTRY.all_names()
    out: dict[str, pd.DataFrame] = {}
    for name in target_names:
        spec = FACTOR_REGISTRY.get(name)
        panel = spec.compute_fn(inputs)
        out[name] = panel.reindex(index=inputs.close.index, columns=inputs.close.columns)
    return out


def _winsorize_and_zscore(vals: np.ndarray) -> np.ndarray:
    if len(vals) == 0:
        return vals
    med = float(np.median(vals))
    mad = float(np.median(np.abs(vals - med)))
    if mad > 1e-12:
        lim = 3.0 * 1.4826 * mad
        vals = np.clip(vals, med - lim, med + lim)
    std = float(np.std(vals))
    if std <= 1e-12:
        return np.zeros_like(vals)
    return np.clip((vals - float(np.mean(vals))) / std, -3.0, 3.0)


def _build_industry_dummies(
    cols: list[str],
    industry_map: dict[str, str] | None,
) -> np.ndarray | None:
    if not industry_map:
        return None
    ind_series = pd.Series([str(industry_map.get(c, "") or "OTHER") for c in cols], index=cols)
    counts = ind_series.value_counts()
    valid_inds = set(counts[counts >= 5].index) - {"OTHER", ""}
    if not valid_inds:
        return None
    grouped = ind_series.where(ind_series.isin(valid_inds), "OTHER")
    dummies_df = pd.get_dummies(grouped, drop_first=True, dtype=float)
    if dummies_df.empty:
        return None
    return dummies_df.to_numpy(dtype=float)


def _compute_lazy_ts_z(raw_panel: pd.DataFrame) -> np.ndarray:
    ts_mean = raw_panel.rolling(window=60, min_periods=15).mean()
    ts_std = raw_panel.rolling(window=60, min_periods=15).std().replace(0.0, np.nan)
    return ((raw_panel - ts_mean) / ts_std).clip(-3.0, 3.0).to_numpy(dtype=float)


def _build_neutralize_design(
    t: int,
    idx: np.ndarray,
    k: int,
    mv_arr: np.ndarray | None,
    adv_arr: np.ndarray | None,
    ind_dummies: np.ndarray | None,
) -> np.ndarray | None:
    design_cols: list[np.ndarray] = [np.ones(k, dtype=float)]
    size_added = False
    if mv_arr is not None:
        mv_sub = mv_arr[t, idx]
        mv_ok = np.isfinite(mv_sub)
        if int(np.count_nonzero(mv_ok)) >= max(5, int(0.6 * k)):
            mv_fill = np.where(mv_ok, mv_sub, float(np.nanmedian(mv_sub)))
            mv_std = float(np.std(mv_fill))
            if mv_std > 1e-9:
                design_cols.append((mv_fill - float(np.mean(mv_fill))) / mv_std)
                size_added = True
    if not size_added and adv_arr is not None:
        adv_sub = adv_arr[t, idx]
        adv_ok = np.isfinite(adv_sub)
        if int(np.count_nonzero(adv_ok)) >= max(5, int(0.6 * k)):
            adv_fill = np.where(adv_ok, adv_sub, float(np.nanmedian(adv_sub)))
            adv_std = float(np.std(adv_fill))
            if adv_std > 1e-9:
                design_cols.append((adv_fill - float(np.mean(adv_fill))) / adv_std)
    if ind_dummies is not None:
        ind_sub = ind_dummies[idx]
        active_cols = np.sum(ind_sub, axis=0) >= 2.0
        if np.any(active_cols):
            design_cols.append(ind_sub[:, active_cols])

    if len(design_cols) == 1:
        return None
    X = np.column_stack(design_cols)
    if X.shape[1] >= k - 2:
        return None
    return X


def _solve_ols_multi(X: np.ndarray, Y: np.ndarray) -> np.ndarray:
    """Solve min ||X B - Y||_2 via Cholesky on normal equations with lstsq fallback."""
    try:
        xtx = X.T @ X
        L = np.linalg.cholesky(xtx)
        diag_L = np.diag(L)
        max_d = float(np.max(diag_L))
        min_d = float(np.min(diag_L))
        if max_d > 0.0 and min_d > 1e-6 * max_d:
            xty = X.T @ Y
            y_tmp = np.linalg.solve(L, xty)
            coef = np.linalg.solve(L.T, y_tmp)
            if np.all(np.isfinite(coef)):
                return coef
    except np.linalg.LinAlgError:
        pass
    coef, *_ = np.linalg.lstsq(X, Y, rcond=None)
    return coef


def normalize_cross_section_panel(
    raw_panel: pd.DataFrame,
    *,
    valid_mask: pd.DataFrame,
    log_adv20: pd.DataFrame | None = None,
    log_float_mv: pd.DataFrame | None = None,
    industry_map: dict[str, str] | None = None,
    neutralize_strength: float = 0.70,
    min_cross_section: int = 12,
) -> pd.DataFrame:
    """Strictly causal per-date MAD winsorization + hybrid Industry/Size neutralization + Z-score.

    Prefers `log_float_mv` (true float market cap) when available and sufficiently populated,
    gracefully falling back to `log_adv20` (liquidity proxy).
    When cross-section size < `min_cross_section` (e.g., small test pools), falls back gracefully
    to time-series rolling 60d z-score blended with cross-sectional z-score so single/small pools still work.
    """
    if raw_panel.empty:
        return raw_panel.copy()

    cols = list(raw_panel.columns)
    dates = list(raw_panel.index)
    arr = raw_panel.to_numpy(dtype=float, copy=True)
    mask_arr = valid_mask.reindex(index=dates, columns=cols).fillna(False).to_numpy(dtype=bool)
    strength = float(np.clip(neutralize_strength, 0.0, 1.0))

    adv_arr = (
        log_adv20.reindex(index=dates, columns=cols).to_numpy(dtype=float)
        if (strength > 1e-6 and log_adv20 is not None)
        else None
    )
    mv_arr = (
        log_float_mv.reindex(index=dates, columns=cols).to_numpy(dtype=float)
        if (strength > 1e-6 and log_float_mv is not None)
        else None
    )
    ind_dummies = _build_industry_dummies(cols, industry_map) if strength > 1e-6 else None

    finite_mask = np.isfinite(arr) & mask_arr
    row_counts = finite_mask.sum(axis=1)
    need_ts_z = bool(np.any((row_counts > 0) & (row_counts < min_cross_section)))
    ts_z_arr = _compute_lazy_ts_z(raw_panel) if need_ts_z else None

    T, N = arr.shape
    out = np.full((T, N), np.nan, dtype=float)

    for t in range(T):
        k = int(row_counts[t])
        if k == 0:
            continue
        idx = np.flatnonzero(finite_mask[t])
        if k == 1:
            j = idx[0]
            ts_val = ts_z_arr[t, j] if ts_z_arr is not None else np.nan
            out[t, j] = float(ts_val) if np.isfinite(ts_val) else 0.0
            continue

        y_raw = arr[t, idx].astype(float, copy=True)
        z_raw = _winsorize_and_zscore(y_raw)

        if k < min_cross_section:
            ts_vals = ts_z_arr[t, idx] if ts_z_arr is not None else np.full(k, np.nan)
            ts_ok = np.isfinite(ts_vals)
            blended = np.where(ts_ok, 0.5 * z_raw + 0.5 * ts_vals, z_raw)
            out[t, idx] = np.clip(blended, -3.0, 3.0)
            continue

        if strength <= 1e-6:
            out[t, idx] = z_raw
            continue

        X = _build_neutralize_design(t, idx, k, mv_arr, adv_arr, ind_dummies)
        if X is None:
            out[t, idx] = z_raw
            continue

        try:
            coef = _solve_ols_multi(X, z_raw)
            res = z_raw - X @ coef
            z_neut = _winsorize_and_zscore(res)
            mixed = strength * z_neut + (1.0 - strength) * z_raw
            out[t, idx] = _winsorize_and_zscore(mixed)
        except np.linalg.LinAlgError:
            out[t, idx] = z_raw

    return pd.DataFrame(out, index=dates, columns=cols)


def normalize_cross_section_panels_batch(
    raw_panels: dict[str, pd.DataFrame],
    *,
    valid_mask: pd.DataFrame,
    log_adv20: pd.DataFrame | None = None,
    log_float_mv: pd.DataFrame | None = None,
    industry_map: dict[str, str] | None = None,
    neutralize_strength: float = 0.70,
    min_cross_section: int = 12,
) -> dict[str, pd.DataFrame]:
    """Batch-normalize multiple factor panels sharing the same cross-sectional design matrix X_t.

    Mathematically equivalent to calling `normalize_cross_section_panel` per factor, while sharing
    alignment, industry dummies, design-matrix construction, and multi-RHS OLS solves across factors
    that share identical finite-column masks on each date.
    """
    if not raw_panels:
        return {}
    strength = float(np.clip(neutralize_strength, 0.0, 1.0))
    if len(raw_panels) == 1 or strength <= 1e-6:
        return {
            name: normalize_cross_section_panel(
                df,
                valid_mask=valid_mask,
                log_adv20=log_adv20,
                log_float_mv=log_float_mv,
                industry_map=industry_map,
                neutralize_strength=strength,
                min_cross_section=min_cross_section,
            )
            for name, df in raw_panels.items()
        }

    names = list(raw_panels.keys())
    first_df = next((df for df in raw_panels.values() if not df.empty), None)
    if first_df is None:
        return {name: df.copy() for name, df in raw_panels.items()}

    cols = list(first_df.columns)
    dates = list(first_df.index)
    T, N = len(dates), len(cols)
    mask_arr = valid_mask.reindex(index=dates, columns=cols).fillna(False).to_numpy(dtype=bool)
    adv_arr = (
        log_adv20.reindex(index=dates, columns=cols).to_numpy(dtype=float)
        if log_adv20 is not None
        else None
    )
    mv_arr = (
        log_float_mv.reindex(index=dates, columns=cols).to_numpy(dtype=float)
        if log_float_mv is not None
        else None
    )
    ind_dummies = _build_industry_dummies(cols, industry_map)

    M = len(names)
    arrs: list[np.ndarray] = []
    finite_masks: list[np.ndarray] = []
    row_counts_list: list[np.ndarray] = []
    ts_z_list: list[np.ndarray | None] = []
    outs: list[np.ndarray] = [np.full((T, N), np.nan, dtype=float) for _ in range(M)]

    for name in names:
        df = raw_panels[name]
        if df.empty:
            arr = np.full((T, N), np.nan, dtype=float)
            f_mask = np.zeros((T, N), dtype=bool)
            rc = np.zeros(T, dtype=np.int64)
            ts_z = None
        else:
            if list(df.index) == dates and list(df.columns) == cols:
                arr = df.to_numpy(dtype=float, copy=True)
                aligned_df = df
            else:
                aligned_df = df.reindex(index=dates, columns=cols)
                arr = aligned_df.to_numpy(dtype=float, copy=True)
            f_mask = np.isfinite(arr) & mask_arr
            rc = f_mask.sum(axis=1)
            need_ts = bool(np.any((rc > 0) & (rc < min_cross_section)))
            ts_z = _compute_lazy_ts_z(aligned_df) if need_ts else None
        arrs.append(arr)
        finite_masks.append(f_mask)
        row_counts_list.append(rc)
        ts_z_list.append(ts_z)

    for t in range(T):
        groups: dict[bytes, list[int]] = {}
        for m in range(M):
            k = int(row_counts_list[m][t])
            if k == 0:
                continue
            if k == 1:
                idx = np.flatnonzero(finite_masks[m][t])
                j = idx[0]
                ts_z = ts_z_list[m]
                ts_val = ts_z[t, j] if ts_z is not None else np.nan
                outs[m][t, j] = float(ts_val) if np.isfinite(ts_val) else 0.0
                continue
            if k < min_cross_section:
                idx = np.flatnonzero(finite_masks[m][t])
                z_raw = _winsorize_and_zscore(arrs[m][t, idx].astype(float, copy=True))
                ts_z = ts_z_list[m]
                ts_vals = ts_z[t, idx] if ts_z is not None else np.full(k, np.nan)
                ts_ok = np.isfinite(ts_vals)
                blended = np.where(ts_ok, 0.5 * z_raw + 0.5 * ts_vals, z_raw)
                outs[m][t, idx] = np.clip(blended, -3.0, 3.0)
                continue
            sig = finite_masks[m][t].tobytes()
            groups.setdefault(sig, []).append(m)

        for m_list in groups.values():
            m0 = m_list[0]
            idx = np.flatnonzero(finite_masks[m0][t])
            k = len(idx)
            G = len(m_list)
            Z_raw = np.empty((k, G), dtype=float)
            for g, m in enumerate(m_list):
                Z_raw[:, g] = _winsorize_and_zscore(arrs[m][t, idx].astype(float, copy=True))

            X = _build_neutralize_design(t, idx, k, mv_arr, adv_arr, ind_dummies)
            if X is None:
                for g, m in enumerate(m_list):
                    outs[m][t, idx] = Z_raw[:, g]
                continue

            try:
                coef = _solve_ols_multi(X, Z_raw)
                Res = Z_raw - X @ coef
                for g, m in enumerate(m_list):
                    z_neut = _winsorize_and_zscore(Res[:, g])
                    mixed = strength * z_neut + (1.0 - strength) * Z_raw[:, g]
                    outs[m][t, idx] = _winsorize_and_zscore(mixed)
            except np.linalg.LinAlgError:
                for g, m in enumerate(m_list):
                    outs[m][t, idx] = Z_raw[:, g]

    return {
        name: pd.DataFrame(outs[m], index=dates, columns=cols)
        for m, name in enumerate(names)
    }
