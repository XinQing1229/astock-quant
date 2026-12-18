from __future__ import annotations

import logging
import mmap
import os
import sys
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def _run_norm_batch_slice(
    t_start: int,
    t_end: int,
    out_all: np.ndarray,
    M: int,
    arrs: list[np.ndarray],
    finite_masks: list[np.ndarray],
    row_counts_list: list[np.ndarray],
    ts_z_list: list[np.ndarray | None],
    mv_arr: np.ndarray | None,
    adv_arr: np.ndarray | None,
    ind_codes: np.ndarray | None,
    n_ind_cols: int,
    min_cross_section: int,
    strength: float,
    one_minus_s: float,
) -> None:
    out_all[:, t_start:t_end, :] = np.nan
    for t in range(t_start, t_end):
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
                out_all[m, t, j] = float(ts_val) if np.isfinite(ts_val) else 0.0
                continue
            if k < min_cross_section:
                idx = np.flatnonzero(finite_masks[m][t])
                z_raw = _winsorize_and_zscore(arrs[m][t, idx])
                ts_z = ts_z_list[m]
                ts_vals = ts_z[t, idx] if ts_z is not None else np.full(k, np.nan)
                ts_ok = np.isfinite(ts_vals)
                blended = np.where(ts_ok, 0.5 * z_raw + 0.5 * ts_vals, z_raw)
                out_all[m, t, idx] = np.clip(blended, -3.0, 3.0)
                continue
            sig = finite_masks[m][t].tobytes()
            groups.setdefault(sig, []).append(m)

        for m_list in groups.values():
            m0 = m_list[0]
            idx = np.flatnonzero(finite_masks[m0][t])
            k = len(idx)
            G = len(m_list)
            if G == 1:
                Z_raw_rows = _winsorize_and_zscore(arrs[m0][t, idx])[None, :]
            else:
                Y_rows = np.empty((G, k), dtype=float)
                for g, m in enumerate(m_list):
                    Y_rows[g] = arrs[m][t, idx]
                Z_raw_rows = _winsorize_and_zscore_rows(Y_rows)

            if strength <= 1e-6:
                for g, m in enumerate(m_list):
                    out_all[m, t, idx] = Z_raw_rows[g]
                continue

            X = _build_neutralize_design(t, idx, k, mv_arr, adv_arr, ind_codes, n_ind_cols)
            if X is None:
                for g, m in enumerate(m_list):
                    out_all[m, t, idx] = Z_raw_rows[g]
                continue

            try:
                Z_raw_T = Z_raw_rows.T
                coef = _solve_ols_multi(X, Z_raw_T)
                Res_rows = np.ascontiguousarray((Z_raw_T - X @ coef).T)
                if G == 1:
                    z_neut = _winsorize_and_zscore(Res_rows[0])
                    mixed = strength * z_neut + one_minus_s * Z_raw_rows[0]
                    out_all[m0, t, idx] = _winsorize_and_zscore(mixed)
                else:
                    Z_neut_rows = _winsorize_and_zscore_rows(Res_rows)
                    Mixed_rows = strength * Z_neut_rows + one_minus_s * Z_raw_rows
                    Z_final_rows = _winsorize_and_zscore_rows(Mixed_rows)
                    for g, m in enumerate(m_list):
                        out_all[m, t, idx] = Z_final_rows[g]
            except np.linalg.LinAlgError:
                for g, m in enumerate(m_list):
                    out_all[m, t, idx] = Z_raw_rows[g]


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
    target_names = list(names) if names is not None else FACTOR_REGISTRY.all_names()
    M = len(target_names)
    T, N = inputs.close.shape
    use_fork = (
        os.name == "posix"
        and hasattr(os, "fork")
        and hasattr(mmap, "MAP_ANON")
        and M >= 2
        and T >= 200
        and N >= 20
        and threading.active_count() == 1
        and "lightgbm" not in sys.modules
        and os.environ.get("ASTOCK_DISABLE_FORK_NORM") != "1"
    )
    if use_fork:
        n_workers = min(8, M, max(2, (os.cpu_count() or 4) - 2))
        buf: mmap.mmap | None = None
        pids: list[int] = []
        try:
            buf = mmap.mmap(-1, M * T * N * 8, flags=mmap.MAP_SHARED | mmap.MAP_ANON)
            shm_arr = np.ndarray((M, T, N), dtype=np.float64, buffer=buf)
            buckets: list[list[int]] = [[] for _ in range(n_workers)]
            for idx_m in range(M):
                buckets[idx_m % n_workers].append(idx_m)
            buckets = [b for b in buckets if b]
            for b in buckets[:-1]:
                pid = os.fork()
                if pid == 0:
                    try:
                        for idx_m in b:
                            spec = FACTOR_REGISTRY.get(target_names[idx_m])
                            panel = spec.compute_fn(inputs)
                            if not (panel.index.equals(inputs.close.index) and panel.columns.equals(inputs.close.columns)):
                                panel = panel.reindex(index=inputs.close.index, columns=inputs.close.columns)
                            shm_arr[idx_m] = panel.to_numpy(dtype=np.float64, copy=False)
                        os._exit(0)
                    except BaseException:
                        os._exit(1)
                pids.append(pid)
            for idx_m in buckets[-1]:
                spec = FACTOR_REGISTRY.get(target_names[idx_m])
                panel = spec.compute_fn(inputs)
                if not (panel.index.equals(inputs.close.index) and panel.columns.equals(inputs.close.columns)):
                    panel = panel.reindex(index=inputs.close.index, columns=inputs.close.columns)
                shm_arr[idx_m] = panel.to_numpy(dtype=np.float64, copy=False)
            all_ok = True
            for pid in pids:
                _, st = os.waitpid(pid, 0)
                if st != 0:
                    all_ok = False
            pids.clear()
            if all_ok:
                idx_obj = inputs.close.index
                col_obj = inputs.close.columns
                res = {
                    target_names[idx_m]: pd.DataFrame(shm_arr[idx_m], index=idx_obj, columns=col_obj, copy=False)
                    for idx_m in range(M)
                }
                buf = None  # Owned by shm_arr views until GC
                return res
        except (OSError, ValueError, RuntimeError) as exc:
            logger.debug("Factor fork pool fell back to serial execution: %s", exc)
        finally:
            for pid in pids:
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            if buf is not None:
                buf.close()

    out: dict[str, pd.DataFrame] = {}
    for name in target_names:
        spec = FACTOR_REGISTRY.get(name)
        panel = spec.compute_fn(inputs)
        if panel.index.equals(inputs.close.index) and panel.columns.equals(inputs.close.columns):
            out[name] = panel
        else:
            out[name] = panel.reindex(index=inputs.close.index, columns=inputs.close.columns)
    return out


def _rolling_window_sum(arr: np.ndarray, window: int) -> np.ndarray:
    """Exact prefix-sum rolling sum along axis=0 for 2D float64 array (zeros for NaN already applied)."""
    T = arr.shape[0]
    cs = np.empty((T + 1, arr.shape[1]), dtype=np.float64)
    cs[0] = 0.0
    np.cumsum(arr, axis=0, out=cs[1:])
    out = cs[1:].copy()
    if T > window:
        out[window:] -= cs[1 : T - window + 1]
    return out


def fast_rolling_cov_series(
    df: pd.DataFrame,
    series: pd.Series,
    window: int,
    min_periods: int,
) -> pd.DataFrame:
    """Exact pairwise rolling sample covariance (ddof=1) of each column of `df` with 1D `series`."""
    X = df.to_numpy(dtype=np.float64, copy=False)
    y = series.reindex(df.index).to_numpy(dtype=np.float64, copy=False)[:, None]
    T, N = X.shape
    if T == 0 or N == 0:
        return pd.DataFrame(np.nan, index=df.index, columns=df.columns)
    ok = np.isfinite(X) & np.isfinite(y)
    # Center per column by global mean to avoid catastrophic cancellation on large magnitudes
    cnt_all = ok.sum(axis=0, keepdims=True)
    x_zero = np.where(ok, X, 0.0)
    mu_x = np.divide(x_zero.sum(axis=0, keepdims=True), cnt_all, out=np.zeros((1, N)), where=cnt_all > 0)
    y_ok = np.isfinite(y[:, 0])
    mu_y = float(np.mean(y[y_ok, 0])) if np.any(y_ok) else 0.0
    Xc = np.where(ok, X - mu_x, 0.0)
    Yc = np.where(ok, y - mu_y, 0.0)

    n = _rolling_window_sum(ok.astype(np.float64), window)
    sx = _rolling_window_sum(Xc, window)
    sy = _rolling_window_sum(Yc, window)
    sxy = _rolling_window_sum(Xc * Yc, window)

    valid = n >= max(2, min_periods)
    out = np.full((T, N), np.nan, dtype=np.float64)
    np.divide(sxy - (sx * sy) / np.where(valid, n, 1.0), np.where(valid, n - 1.0, 1.0), out=out, where=valid)
    return pd.DataFrame(out, index=df.index, columns=df.columns)


def fast_rolling_corr_df(
    df1: pd.DataFrame,
    df2: pd.DataFrame,
    window: int,
    min_periods: int,
) -> pd.DataFrame:
    """Exact pairwise rolling Pearson correlation of aligned DataFrames `df1` and `df2`."""
    X = df1.to_numpy(dtype=np.float64, copy=False)
    Y = (
        df2.to_numpy(dtype=np.float64, copy=False)
        if (df2.index.equals(df1.index) and df2.columns.equals(df1.columns))
        else df2.reindex(index=df1.index, columns=df1.columns).to_numpy(dtype=np.float64, copy=False)
    )
    T, N = X.shape
    if T == 0 or N == 0:
        return pd.DataFrame(np.nan, index=df1.index, columns=df1.columns)
    ok = np.isfinite(X) & np.isfinite(Y)
    cnt_all = ok.sum(axis=0, keepdims=True)
    x_zero = np.where(ok, X, 0.0)
    y_zero = np.where(ok, Y, 0.0)
    mu_x = np.divide(x_zero.sum(axis=0, keepdims=True), cnt_all, out=np.zeros((1, N)), where=cnt_all > 0)
    mu_y = np.divide(y_zero.sum(axis=0, keepdims=True), cnt_all, out=np.zeros((1, N)), where=cnt_all > 0)
    Xc = np.where(ok, X - mu_x, 0.0)
    Yc = np.where(ok, Y - mu_y, 0.0)
    # Scale per column by RMS so squares are O(1) and cumsum has full float64 precision
    sc_x = np.sqrt(np.divide((Xc * Xc).sum(axis=0, keepdims=True), cnt_all, out=np.ones((1, N)), where=cnt_all > 0))
    sc_y = np.sqrt(np.divide((Yc * Yc).sum(axis=0, keepdims=True), cnt_all, out=np.ones((1, N)), where=cnt_all > 0))
    sc_x = np.where(sc_x > 1e-12, sc_x, 1.0)
    sc_y = np.where(sc_y > 1e-12, sc_y, 1.0)
    Xc = Xc / sc_x
    Yc = Yc / sc_y

    n = _rolling_window_sum(ok.astype(np.float64), window)
    sx = _rolling_window_sum(Xc, window)
    sy = _rolling_window_sum(Yc, window)
    sxx = _rolling_window_sum(Xc * Xc, window)
    syy = _rolling_window_sum(Yc * Yc, window)
    sxy = _rolling_window_sum(Xc * Yc, window)

    valid_n = n >= max(2, min_periods)
    safe_n = np.where(valid_n, n, 1.0)
    num = sxy - (sx * sy) / safe_n
    vx = np.maximum(0.0, sxx - (sx * sx) / safe_n)
    vy = np.maximum(0.0, syy - (sy * sy) / safe_n)
    denom = np.sqrt(vx * vy)
    valid = valid_n & (denom > 1e-15)
    out = np.full((T, N), np.nan, dtype=np.float64)
    np.divide(num, denom, out=out, where=valid)
    np.clip(out, -1.0, 1.0, out=out, where=valid)
    return pd.DataFrame(out, index=df1.index, columns=df1.columns)


def _fast_median_1d(arr: np.ndarray) -> float:
    n = arr.shape[0]
    if n == 0:
        return 0.0
    mid = n // 2
    if n & 1:
        return float(np.partition(arr, mid)[mid])
    p = np.partition(arr, (mid - 1, mid))
    return 0.5 * (float(p[mid - 1]) + float(p[mid]))


def _fast_median_1d_inplace(arr: np.ndarray) -> float:
    n = arr.shape[0]
    if n == 0:
        return 0.0
    mid = n // 2
    if n & 1:
        arr.partition(mid)
        return float(arr[mid])
    arr.partition((mid - 1, mid))
    return 0.5 * (float(arr[mid - 1]) + float(arr[mid]))


def _fast_median_axis1_inplace(arr: np.ndarray) -> np.ndarray:
    """In-place row-wise median on C-contiguous (G, k) array (mutates arr)."""
    k = arr.shape[1]
    mid = k // 2
    if k & 1:
        arr.partition(mid, axis=1)
        return arr[:, mid].copy()
    arr.partition((mid - 1, mid), axis=1)
    return 0.5 * (arr[:, mid - 1] + arr[:, mid])


def _winsorize_and_zscore(vals: np.ndarray) -> np.ndarray:
    if len(vals) == 0:
        return vals
    med = _fast_median_1d(vals)
    diff = np.abs(vals - med)
    mad = _fast_median_1d_inplace(diff)
    if mad > 1e-12:
        lim = 3.0 * 1.4826 * mad
        vals = np.clip(vals, med - lim, med + lim)
    std = float(np.std(vals))
    if std <= 1e-12:
        return np.zeros_like(vals)
    return np.clip((vals - float(np.mean(vals))) / std, -3.0, 3.0)


def _winsorize_and_zscore_rows(vals: np.ndarray) -> np.ndarray:
    """Vectorized row-wise MAD winsorization + Z-score on C-contiguous (G, k) array."""
    G, k = vals.shape
    if G == 0 or k == 0:
        return vals
    scratch = vals.copy()
    med = _fast_median_axis1_inplace(scratch)
    np.subtract(vals, med[:, None], out=scratch)
    np.abs(scratch, out=scratch)
    mad = _fast_median_axis1_inplace(scratch)
    has_mad = mad > 1e-12
    if np.any(has_mad):
        lim = 3.0 * 1.4826 * mad
        if np.all(has_mad):
            np.clip(vals, (med - lim)[:, None], (med + lim)[:, None], out=scratch)
            vals = scratch
        else:
            np.copyto(scratch, vals)
            rows_m = np.flatnonzero(has_mad)
            scratch[rows_m] = np.clip(
                vals[rows_m],
                (med[rows_m] - lim[rows_m])[:, None],
                (med[rows_m] + lim[rows_m])[:, None],
            )
            vals = scratch
    mean = np.mean(vals, axis=1)
    std = np.std(vals, axis=1)
    out = np.zeros((G, k), dtype=np.float64)
    ok = std > 1e-12
    if np.all(ok):
        np.subtract(vals, mean[:, None], out=out)
        np.divide(out, std[:, None], out=out)
        np.clip(out, -3.0, 3.0, out=out)
    elif np.any(ok):
        rows_ok = np.flatnonzero(ok)
        out[rows_ok] = np.clip(
            (vals[rows_ok] - mean[rows_ok, None]) / std[rows_ok, None],
            -3.0,
            3.0,
        )
    return out


def _build_industry_codes(
    cols: list[str],
    industry_map: dict[str, str] | pd.DataFrame | None,
    *,
    dates: list[Any] | None = None,
) -> tuple[np.ndarray | None, int]:
    """Encode industry dummies compactly as int32 codes (-1 = dropped reference/OTHER, 0..P-1 = dummy col).

    Supports both static ``dict[code, industry]`` (returns 1D ``(N,)``) and time-varying
    PIT ``pd.DataFrame`` indexed by dates x codes (returns 2D ``(T, N)``).
    """
    if industry_map is None or (isinstance(industry_map, dict) and not industry_map):
        return None, 0
    if isinstance(industry_map, pd.DataFrame):
        if industry_map.empty:
            return None, 0
        df_ind = (
            industry_map
            if ((dates is None or list(industry_map.index) == dates) and list(industry_map.columns) == cols)
            else industry_map.reindex(index=dates, columns=cols)
        )
        mat = df_ind.fillna("OTHER").astype(str).to_numpy()
        uniq_vals = {str(v) for v in np.unique(mat)}
        valid_inds: set[str] = set()
        for v in uniq_vals:
            if v in ("OTHER", "", "nan", "None"):
                continue
            if int(np.max(np.count_nonzero(mat == v, axis=1))) >= 5:
                valid_inds.add(v)
        if not valid_inds:
            return None, 0
        cats = sorted({"OTHER"} | valid_inds)
        if len(cats) <= 1:
            return None, 0
        cat_to_id = {cat: idx - 1 for idx, cat in enumerate(cats)}
        codes = np.full(mat.shape, cat_to_id["OTHER"], dtype=np.int32)
        for v in valid_inds:
            codes[mat == v] = cat_to_id[v]
        return codes, len(cats) - 1

    raw = [str(industry_map.get(c, "") or "OTHER") for c in cols]
    counts: dict[str, int] = {}
    for v in raw:
        counts[v] = counts.get(v, 0) + 1
    valid_inds = {k for k, cnt in counts.items() if cnt >= 5 and k not in ("OTHER", "")}
    if not valid_inds:
        return None, 0
    grouped = [v if v in valid_inds else "OTHER" for v in raw]
    # Match pd.get_dummies(grouped, drop_first=True) alphabetical category ordering
    cats = sorted(set(grouped))
    if len(cats) <= 1:
        return None, 0
    cat_to_id = {cat: idx - 1 for idx, cat in enumerate(cats)}  # first cat -> -1 (dropped)
    codes = np.array([cat_to_id[v] for v in grouped], dtype=np.int32)
    return codes, len(cats) - 1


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
    ind_codes: np.ndarray | None,
    n_ind_cols: int,
) -> np.ndarray | None:
    size_col: np.ndarray | None = None
    min_req = max(5, int(0.6 * k))
    if mv_arr is not None:
        mv_sub = mv_arr[t, idx]
        mv_ok = np.isfinite(mv_sub)
        n_ok = int(np.count_nonzero(mv_ok))
        if n_ok >= min_req:
            mv_fill = mv_sub if n_ok == k else np.where(mv_ok, mv_sub, _fast_median_1d(mv_sub[mv_ok]))
            mv_std = float(np.std(mv_fill))
            if mv_std > 1e-9:
                size_col = (mv_fill - float(np.mean(mv_fill))) / mv_std
    if size_col is None and adv_arr is not None:
        adv_sub = adv_arr[t, idx]
        adv_ok = np.isfinite(adv_sub)
        n_ok = int(np.count_nonzero(adv_ok))
        if n_ok >= min_req:
            adv_fill = adv_sub if n_ok == k else np.where(adv_ok, adv_sub, _fast_median_1d(adv_sub[adv_ok]))
            adv_std = float(np.std(adv_fill))
            if adv_std > 1e-9:
                size_col = (adv_fill - float(np.mean(adv_fill))) / adv_std

    active_ind_ids: np.ndarray | None = None
    ic_sub: np.ndarray | None = None
    if ind_codes is not None and n_ind_cols > 0:
        ic_row = ind_codes[t] if ind_codes.ndim == 2 else ind_codes
        ic_sub = ic_row[idx]
        pos_mask = ic_sub >= 0
        if np.any(pos_mask):
            cnts = np.bincount(ic_sub[pos_mask], minlength=n_ind_cols)
            active_ind_ids = np.flatnonzero(cnts >= 2)
            if active_ind_ids.size == 0:
                active_ind_ids = None

    n_size = 1 if size_col is not None else 0
    n_act_ind = int(active_ind_ids.size) if active_ind_ids is not None else 0
    total_cols = 1 + n_size + n_act_ind
    if total_cols == 1 or total_cols >= k - 2:
        return None

    X = np.zeros((k, total_cols), dtype=np.float64)
    X[:, 0] = 1.0
    col_off = 1
    if size_col is not None:
        X[:, 1] = size_col
        col_off = 2
    if active_ind_ids is not None and ic_sub is not None:
        # Map active industry IDs to dense column positions in X
        remap = np.full(n_ind_cols, -1, dtype=np.int32)
        remap[active_ind_ids] = np.arange(col_off, col_off + n_act_ind, dtype=np.int32)
        pos_rows = np.flatnonzero(ic_sub >= 0)
        mapped = remap[ic_sub[pos_rows]]
        hit = mapped >= 0
        X[pos_rows[hit], mapped[hit]] = 1.0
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
            coef = np.linalg.solve(xtx, xty)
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
    industry_map: dict[str, str] | pd.DataFrame | None = None,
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
    arr = raw_panel.to_numpy(dtype=float, copy=False)
    mask_arr = (
        valid_mask.to_numpy(dtype=bool, copy=False)
        if (valid_mask.index.equals(raw_panel.index) and valid_mask.columns.equals(raw_panel.columns))
        else valid_mask.reindex(index=dates, columns=cols).fillna(False).to_numpy(dtype=bool)
    )
    strength = float(np.clip(neutralize_strength, 0.0, 1.0))

    adv_arr = None
    if strength > 1e-6 and log_adv20 is not None:
        adv_arr = (
            log_adv20.to_numpy(dtype=float, copy=False)
            if (log_adv20.index.equals(raw_panel.index) and log_adv20.columns.equals(raw_panel.columns))
            else log_adv20.reindex(index=dates, columns=cols).to_numpy(dtype=float)
        )
    mv_arr = None
    if strength > 1e-6 and log_float_mv is not None:
        mv_arr = (
            log_float_mv.to_numpy(dtype=float, copy=False)
            if (log_float_mv.index.equals(raw_panel.index) and log_float_mv.columns.equals(raw_panel.columns))
            else log_float_mv.reindex(index=dates, columns=cols).to_numpy(dtype=float)
        )
    ind_codes, n_ind_cols = _build_industry_codes(cols, industry_map, dates=dates) if strength > 1e-6 else (None, 0)

    finite_mask = np.isfinite(arr) & mask_arr
    row_counts = finite_mask.sum(axis=1)
    need_ts_z = bool(np.any((row_counts > 0) & (row_counts < min_cross_section)))
    ts_z_arr = _compute_lazy_ts_z(raw_panel) if need_ts_z else None

    T, N = arr.shape
    out = np.full((T, N), np.nan, dtype=float)
    one_minus_s = 1.0 - strength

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

        z_raw = _winsorize_and_zscore(arr[t, idx])

        if k < min_cross_section:
            ts_vals = ts_z_arr[t, idx] if ts_z_arr is not None else np.full(k, np.nan)
            ts_ok = np.isfinite(ts_vals)
            blended = np.where(ts_ok, 0.5 * z_raw + 0.5 * ts_vals, z_raw)
            out[t, idx] = np.clip(blended, -3.0, 3.0)
            continue

        if strength <= 1e-6:
            out[t, idx] = z_raw
            continue

        X = _build_neutralize_design(t, idx, k, mv_arr, adv_arr, ind_codes, n_ind_cols)
        if X is None:
            out[t, idx] = z_raw
            continue

        try:
            coef = _solve_ols_multi(X, z_raw)
            res = z_raw - X @ coef
            z_neut = _winsorize_and_zscore(res)
            mixed = strength * z_neut + one_minus_s * z_raw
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
    industry_map: dict[str, str] | pd.DataFrame | None = None,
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
    if len(raw_panels) == 1:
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
    mask_arr = (
        valid_mask.to_numpy(dtype=bool, copy=False)
        if (valid_mask.index.equals(first_df.index) and valid_mask.columns.equals(first_df.columns))
        else valid_mask.reindex(index=dates, columns=cols).fillna(False).to_numpy(dtype=bool)
    )
    if log_adv20 is not None:
        adv_arr = (
            log_adv20.to_numpy(dtype=float, copy=False)
            if (log_adv20.index.equals(first_df.index) and log_adv20.columns.equals(first_df.columns))
            else log_adv20.reindex(index=dates, columns=cols).to_numpy(dtype=float)
        )
    else:
        adv_arr = None
    if log_float_mv is not None:
        mv_arr = (
            log_float_mv.to_numpy(dtype=float, copy=False)
            if (log_float_mv.index.equals(first_df.index) and log_float_mv.columns.equals(first_df.columns))
            else log_float_mv.reindex(index=dates, columns=cols).to_numpy(dtype=float)
        )
    else:
        mv_arr = None
    ind_codes, n_ind_cols = _build_industry_codes(cols, industry_map, dates=dates)

    M = len(names)
    arrs: list[np.ndarray] = []
    finite_masks: list[np.ndarray] = []
    row_counts_list: list[np.ndarray] = []
    ts_z_list: list[np.ndarray | None] = []

    for name in names:
        df = raw_panels[name]
        if df.empty:
            arr = np.full((T, N), np.nan, dtype=float)
            f_mask = np.zeros((T, N), dtype=bool)
            rc = np.zeros(T, dtype=np.int64)
            ts_z = None
        else:
            if df.index.equals(first_df.index) and df.columns.equals(first_df.columns):
                arr = df.to_numpy(dtype=float, copy=False)
                aligned_df = df
            else:
                aligned_df = df.reindex(index=dates, columns=cols)
                arr = aligned_df.to_numpy(dtype=float, copy=False)
            f_mask = np.isfinite(arr) & mask_arr
            rc = f_mask.sum(axis=1)
            need_ts = bool(np.any((rc > 0) & (rc < min_cross_section)))
            ts_z = _compute_lazy_ts_z(aligned_df) if need_ts else None
        arrs.append(arr)
        finite_masks.append(f_mask)
        row_counts_list.append(rc)
        ts_z_list.append(ts_z)

    one_minus_s = 1.0 - strength
    use_fork = (
        os.name == "posix"
        and hasattr(os, "fork")
        and hasattr(mmap, "MAP_ANON")
        and T >= 200
        and M >= 2
        and threading.active_count() == 1
        and "lightgbm" not in sys.modules
        and os.environ.get("ASTOCK_DISABLE_FORK_NORM") != "1"
    )

    outs: list[np.ndarray] | None = None
    if use_fork:
        n_workers = min(8, max(2, (os.cpu_count() or 4) - 2))
        buf: mmap.mmap | None = None
        pids: list[int] = []
        try:
            buf = mmap.mmap(-1, M * T * N * 8, flags=mmap.MAP_SHARED | mmap.MAP_ANON)
            shm_arr = np.ndarray((M, T, N), dtype=np.float64, buffer=buf)
            chunk_bounds = np.linspace(0, T, n_workers + 1, dtype=int)
            chunks = [
                (int(chunk_bounds[w]), int(chunk_bounds[w + 1]))
                for w in range(n_workers)
                if int(chunk_bounds[w]) < int(chunk_bounds[w + 1])
            ]
            for t0, t1 in chunks[:-1]:
                pid = os.fork()
                if pid == 0:
                    try:
                        _run_norm_batch_slice(
                            t0, t1, shm_arr, M, arrs, finite_masks, row_counts_list,
                            ts_z_list, mv_arr, adv_arr, ind_codes, n_ind_cols,
                            min_cross_section, strength, one_minus_s,
                        )
                        os._exit(0)
                    except BaseException:
                        os._exit(1)
                pids.append(pid)
            p_t0, p_t1 = chunks[-1]
            _run_norm_batch_slice(
                p_t0, p_t1, shm_arr, M, arrs, finite_masks, row_counts_list,
                ts_z_list, mv_arr, adv_arr, ind_codes, n_ind_cols,
                min_cross_section, strength, one_minus_s,
            )
            all_ok = True
            for pid in pids:
                _, st = os.waitpid(pid, 0)
                if st != 0:
                    all_ok = False
            pids.clear()
            if all_ok:
                outs = [shm_arr[m] for m in range(M)]
                buf = None  # Owned by shm_arr views until GC
        except Exception:
            outs = None
        finally:
            for pid in pids:
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            if buf is not None:
                buf.close()

    if outs is None:
        outs = [np.full((T, N), np.nan, dtype=float) for _ in range(M)]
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
                    z_raw = _winsorize_and_zscore(arrs[m][t, idx])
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
                if G == 1:
                    Z_raw_rows = _winsorize_and_zscore(arrs[m0][t, idx])[None, :]
                else:
                    Y_rows = np.empty((G, k), dtype=float)
                    for g, m in enumerate(m_list):
                        Y_rows[g] = arrs[m][t, idx]
                    Z_raw_rows = _winsorize_and_zscore_rows(Y_rows)

                X = _build_neutralize_design(t, idx, k, mv_arr, adv_arr, ind_codes, n_ind_cols)
                if X is None:
                    for g, m in enumerate(m_list):
                        outs[m][t, idx] = Z_raw_rows[g]
                    continue

                try:
                    Z_raw_T = Z_raw_rows.T
                    coef = _solve_ols_multi(X, Z_raw_T)
                    Res_rows = np.ascontiguousarray((Z_raw_T - X @ coef).T)
                    if G == 1:
                        z_neut = _winsorize_and_zscore(Res_rows[0])
                        mixed = strength * z_neut + one_minus_s * Z_raw_rows[0]
                        outs[m0][t, idx] = _winsorize_and_zscore(mixed)
                    else:
                        Z_neut_rows = _winsorize_and_zscore_rows(Res_rows)
                        Mixed_rows = strength * Z_neut_rows + one_minus_s * Z_raw_rows
                        Z_final_rows = _winsorize_and_zscore_rows(Mixed_rows)
                        for g, m in enumerate(m_list):
                            outs[m][t, idx] = Z_final_rows[g]
                except np.linalg.LinAlgError:
                    for g, m in enumerate(m_list):
                        outs[m][t, idx] = Z_raw_rows[g]

    return {
        name: pd.DataFrame(outs[m], index=dates, columns=cols)
        for m, name in enumerate(names)
    }
