from __future__ import annotations

import math

import numpy as np
import pandas as pd

from astock_quant.config import AppConfig
from astock_quant.data.symbol import default_style_benchmark
from astock_quant.models import (
    DrawdownGuardState,
    PortfolioRiskSnapshot,
    Position,
    SignalResult,
    WatchlistItem,
)

_Z_95 = 1.6448536269514722
_CVAR_95_MULT = 2.0627128075074254

_DOWNGRADE_LADDER: dict[str, str] = {
    "aggressive": "balanced",
    "balanced": "defensive",
    "defensive": "defensive",
}


def resolve_local_cov_top_k(config: AppConfig, valid_eq_count: int) -> int:
    """Resolve local correlation/covariance focus pool size (risk scope ONLY, not stock selection).

    Parameters
    ----------
    config:
        Effective application config containing ``strategy`` rank parameters.
    valid_eq_count:
        Number of equity signals with ``use_market_regime == True`` and ``score > 0.0``.
    """
    n_valid = int(valid_eq_count)
    if n_valid <= 0:
        return 0
    if n_valid < 30:
        return n_valid

    strat = config.strategy
    enter_k = max(0, int(getattr(strat, "enter_rank_top_k", 12)))
    exit_k = max(0, int(getattr(strat, "exit_rank_top_k", 85)))
    enter_pct = getattr(strat, "enter_rank_pct", None)
    exit_pct = getattr(strat, "exit_rank_pct", None)
    if enter_pct is not None and float(enter_pct) > 0.0:
        enter_k = max(1, int(round(n_valid * float(enter_pct))))
    if exit_pct is not None and float(exit_pct) > 0.0:
        exit_k = max(enter_k + 1, int(round(n_valid * float(exit_pct))))
    return min(n_valid, 250, max(60, enter_k * 2, exit_k))


def compute_return_correlation_matrix(
    bars_by_code: dict[str, pd.DataFrame],
    as_of_date: str | None = None,
    lookback: int = 60,
) -> pd.DataFrame:
    """Compute strictly causal pairwise adj_close return correlation matrix over the last `lookback` rows."""
    if not bars_by_code or len(bars_by_code) < 2 or lookback <= 1:
        return pd.DataFrame()

    min_obs = max(5, min(15, lookback // 3))
    ret_series: dict[str, pd.Series] = {}

    for code, df in bars_by_code.items():
        if df is None or df.empty:
            continue
        if "trade_date" not in df.columns or "adj_close" not in df.columns:
            continue

        work = df[["trade_date", "adj_close"]].copy()
        work["trade_date"] = work["trade_date"].astype(str)
        if as_of_date is not None:
            work = work[work["trade_date"] <= str(as_of_date)]
        if len(work) <= 1:
            continue

        work = (
            work.sort_values("trade_date", kind="mergesort")
            .drop_duplicates(subset=["trade_date"], keep="last")
            .tail(lookback + 1)
        )
        prices = pd.to_numeric(work["adj_close"], errors="coerce").where(lambda s: s > 0.0)
        rets = prices.pct_change(fill_method=None)
        rets.index = work["trade_date"].values
        rets = rets.dropna()
        if not rets.empty:
            ret_series[code] = rets

    if len(ret_series) < 2:
        return pd.DataFrame()

    ret_df = pd.DataFrame(ret_series).sort_index().tail(lookback)
    valid_cols = [c for c in ret_df.columns if int(ret_df[c].notna().sum()) >= min_obs]
    if len(valid_cols) < 2:
        return pd.DataFrame()

    sub = ret_df[valid_cols]
    notna_mat = sub.notna().astype(int).to_numpy()
    overlap_mat = notna_mat.T @ notna_mat
    # Check off-diagonal overlap to reject disjoint/insufficiently overlapping series
    n_cols = len(valid_cols)
    has_sufficient_overlap = False
    for i in range(n_cols):
        for j in range(i + 1, n_cols):
            if int(overlap_mat[i, j]) >= min_obs:
                has_sufficient_overlap = True
                break
        if has_sufficient_overlap:
            break
    if not has_sufficient_overlap:
        return pd.DataFrame()

    corr = sub.corr(min_periods=min_obs)
    if corr.empty or len(corr.columns) < 2:
        return pd.DataFrame()
    return corr


def compute_correlation_discounts(
    candidates: list[SignalResult],
    held_codes: set[str],
    corr_matrix: pd.DataFrame | None,
    threshold: float = 0.75,
    min_discount: float = 0.35,
) -> tuple[dict[str, float], dict[str, str]]:
    """Compute soft allocation discount factors and warnings for highly correlated BUY candidates."""
    if not candidates:
        return {}, {}

    sorted_candidates = sorted(candidates, key=lambda s: (-s.score, s.code))
    anchor_codes: set[str] = set(held_codes)
    discounts: dict[str, float] = {}
    notes: dict[str, str] = {}

    has_corr = corr_matrix is not None and not corr_matrix.empty
    denom = max(1.0 - float(threshold), 1e-6)
    if has_corr:
        corr_arr = corr_matrix.to_numpy(dtype=float, copy=False)
        idx_map = {str(c): i for i, c in enumerate(corr_matrix.index)}
        col_map = {str(c): j for j, c in enumerate(corr_matrix.columns)}
    else:
        corr_arr = np.empty((0, 0), dtype=float)
        idx_map = {}
        col_map = {}

    for sig in sorted_candidates:
        disc = 1.0
        row_idx = idx_map.get(sig.code) if has_corr else None
        if row_idx is not None:
            max_corr: float | None = None
            max_peer = ""
            row_vals = corr_arr[row_idx]
            for peer in anchor_codes:
                if peer == sig.code:
                    continue
                col_idx = col_map.get(peer)
                if col_idx is None:
                    continue
                fval = float(row_vals[col_idx])
                if not math.isfinite(fval):
                    continue
                if max_corr is None or fval > max_corr:
                    max_corr = fval
                    max_peer = peer

            if max_corr is not None and max_corr > threshold:
                raw_disc = 1.0 - (max_corr - threshold) / denom
                disc = min(1.0, max(float(min_discount), raw_disc))
                notes[sig.code] = (
                    f"与持仓/高分标的 {max_peer} 近60日相关性 {max_corr:.2f}，"
                    f"新增配额折减至 {disc:.0%}"
                )

        discounts[sig.code] = disc
        anchor_codes.add(sig.code)

    return discounts, notes


def compute_corr_from_returns(
    ret_matrix: np.ndarray,
    codes: list[str],
    min_obs: int = 5,
) -> pd.DataFrame:
    """Compute pure-NumPy pairwise Pearson correlation matrix matching DataFrame.corr(min_periods)."""
    arr = np.asarray(ret_matrix, dtype=float)
    if arr.ndim != 2 or arr.shape[0] < 2 or arr.shape[1] < 2 or len(codes) != arr.shape[1]:
        return pd.DataFrame()

    eff_min_obs = max(2, int(min_obs))
    finite_mask = np.isfinite(arr)
    counts_per_col = np.sum(finite_mask, axis=0)
    valid_idx = [i for i, cnt in enumerate(counts_per_col) if int(cnt) >= eff_min_obs]
    if len(valid_idx) < 2:
        return pd.DataFrame()

    valid_codes = [codes[i] for i in valid_idx]
    x = arr[:, valid_idx]
    m = finite_mask[:, valid_idx]
    mf = m.astype(float)

    col_means = np.sum(np.where(m, x, 0.0), axis=0) / np.maximum(np.sum(mf, axis=0), 1.0)
    x_c = np.where(m, x - col_means, 0.0)

    n_mat = mf.T @ mf
    sx = x_c.T @ mf
    sx2 = (x_c * x_c).T @ mf
    sxy = x_c.T @ x_c

    num = n_mat * sxy - sx * sx.T
    vx = np.maximum(0.0, n_mat * sx2 - sx * sx)
    denom = np.sqrt(vx * vx.T)

    valid_pair = (n_mat >= eff_min_obs) & (vx > 1e-24) & (vx.T > 1e-24) & (denom > 1e-24)
    corr = np.full((len(valid_codes), len(valid_codes)), np.nan, dtype=float)
    np.divide(num, denom, out=corr, where=valid_pair)
    np.clip(corr, -1.0, 1.0, out=corr, where=valid_pair)
    diag_mask = np.diag(vx) > 1e-24
    for i, ok in enumerate(diag_mask):
        if ok:
            corr[i, i] = 1.0
    return pd.DataFrame(corr, index=valid_codes, columns=valid_codes)


def compute_shrunk_cov_from_returns(
    ret_matrix: np.ndarray,
    codes: list[str],
    min_obs: int = 5,
) -> tuple[pd.DataFrame, float]:
    """Compute pure-NumPy Ledoit-Wolf shrinkage covariance matrix toward scaled identity."""
    arr = np.asarray(ret_matrix, dtype=float)
    if arr.ndim != 2 or arr.shape[0] < 2 or arr.shape[1] == 0 or len(codes) != arr.shape[1]:
        return pd.DataFrame(), 0.0

    eff_min_obs = max(2, int(min_obs))
    finite_counts = np.sum(np.isfinite(arr), axis=0)
    valid_idx = np.flatnonzero(finite_counts >= eff_min_obs)
    if len(valid_idx) == 0:
        return pd.DataFrame(), 0.0

    valid_codes = [codes[int(i)] for i in valid_idx]
    sub = arr[:, valid_idx]

    # Keep rows where at least one valid column has a finite observation
    row_mask = np.any(np.isfinite(sub), axis=1)
    sub = sub[row_mask]
    if sub.shape[0] < 2:
        return pd.DataFrame(), 0.0

    # Fill remaining sparse NaNs with column means (demeaned x_{t,j} becomes 0)
    finite_sub = np.isfinite(sub)
    if not np.all(finite_sub):
        col_cnt = np.sum(finite_sub, axis=0)
        col_means = np.sum(np.where(finite_sub, sub, 0.0), axis=0) / np.maximum(col_cnt, 1)
        sub = np.where(finite_sub, sub, col_means[None, :])

    t_obs, p = sub.shape
    if p == 1:
        var = max(1e-10, float(np.var(sub[:, 0], ddof=1)))
        return pd.DataFrame([[var]], index=valid_codes, columns=valid_codes), 0.0

    x = sub - np.mean(sub, axis=0, keepdims=True)
    s_mat = (x.T @ x) / float(t_obs)
    mu = float(np.trace(s_mat)) / float(p)
    f_mat = mu * np.eye(p, dtype=float)

    diff = s_mat - f_mat
    d2 = float(np.sum(diff * diff))

    # Vectorized b^2 = min(d^2, (1/T^2) * sum_t ||x_t x_t^T - S||_F^2)
    # Identity: x_t^T S x_t = (1/T) * sum_s (x_s^T x_t)^2 via T x T Gram matrix G = x @ x.T
    gram = x @ x.T
    norm2_sq = np.diag(gram)
    gram_sq_row = np.sum(gram * gram, axis=1)
    inv_t = 1.0 / float(t_obs)
    x_s_x = gram_sq_row * inv_t
    s_fro_sq = float(np.sum(gram_sq_row)) * (inv_t * inv_t)
    b2_terms = (norm2_sq * norm2_sq) - 2.0 * x_s_x + s_fro_sq
    b2_raw = float(np.sum(b2_terms)) * (inv_t * inv_t)
    b2 = min(d2, max(0.0, b2_raw))

    delta = 1.0 if d2 <= 1e-18 else float(np.clip(b2 / d2, 0.0, 1.0))

    sigma = (1.0 - delta) * s_mat + delta * f_mat
    sigma = 0.5 * (sigma + sigma.T)
    np.fill_diagonal(sigma, np.maximum(np.diag(sigma), 1e-10))
    idx_obj = pd.Index(valid_codes)
    df_out = pd.DataFrame(sigma, index=idx_obj, columns=idx_obj, copy=False)
    df_out.attrs["_idx_map"] = {c: i for i, c in enumerate(valid_codes)}
    return df_out, float(delta)


def _extract_causal_return_series(
    df: pd.DataFrame | None,
    as_of_date: str | None = None,
    lookback: int = 60,
) -> pd.Series:
    if df is None or df.empty:
        return pd.Series(dtype=float)
    if "trade_date" not in df.columns or "adj_close" not in df.columns:
        return pd.Series(dtype=float)

    work = df[["trade_date", "adj_close"]].copy()
    work["trade_date"] = work["trade_date"].astype(str)
    if as_of_date:
        work = work[work["trade_date"] <= str(as_of_date)]
    if len(work) <= 1:
        return pd.Series(dtype=float)

    work = (
        work.sort_values("trade_date", kind="mergesort")
        .drop_duplicates(subset=["trade_date"], keep="last")
        .tail(lookback + 1)
    )
    prices = pd.to_numeric(work["adj_close"], errors="coerce").where(lambda s: s > 0.0)
    rets = prices.pct_change(fill_method=None)
    rets.index = work["trade_date"].values
    return rets.dropna()


def compute_shrunk_covariance_matrix(
    bars_by_code: dict[str, pd.DataFrame],
    as_of_date: str | None = None,
    lookback: int = 60,
) -> tuple[pd.DataFrame, float]:
    """Compute strictly causal Ledoit-Wolf shrunk covariance matrix from bars."""
    if not bars_by_code or lookback <= 1:
        return pd.DataFrame(), 0.0

    ret_series: dict[str, pd.Series] = {}
    for code, df in bars_by_code.items():
        rets = _extract_causal_return_series(df, as_of_date=as_of_date, lookback=lookback)
        if not rets.empty:
            ret_series[code] = rets

    if not ret_series:
        return pd.DataFrame(), 0.0

    ret_df = pd.DataFrame(ret_series).sort_index().tail(lookback)
    min_obs = max(5, min(15, lookback // 3))
    return compute_shrunk_cov_from_returns(
        ret_df.to_numpy(dtype=float),
        list(ret_df.columns),
        min_obs=min_obs,
    )


def compute_vol_target_scale(
    weights: dict[str, float],
    cov_matrix: pd.DataFrame | None,
    target_annual_vol: float,
    annual_days: int = 252,
    normalize_weights: bool = False,
) -> tuple[float, float]:
    """Compute portfolio annual volatility and volatility-targeting scale factor <= 1.0."""
    if not weights or cov_matrix is None or cov_matrix.empty or annual_days <= 0:
        return 1.0, 0.0

    cached_map = cov_matrix.attrs.get("_idx_map")
    if isinstance(cached_map, dict) and len(cached_map) == len(cov_matrix.index):
        idx_map = cached_map
        col_map = cached_map
    else:
        idx_map = {str(c): i for i, c in enumerate(cov_matrix.index)}
        col_map = {str(c): j for j, c in enumerate(cov_matrix.columns)}
    valid_indices: list[tuple[int, int, float]] = []
    for code, w in weights.items():
        ri = idx_map.get(code)
        ci = col_map.get(code)
        if ri is None or ci is None:
            continue
        fw = float(w)
        if math.isfinite(fw) and fw > 0.0:
            valid_indices.append((ri, ci, fw))

    if not valid_indices:
        return 1.0, 0.0

    r_idx = [x[0] for x in valid_indices]
    c_idx = [x[1] for x in valid_indices]
    w_vec = np.array([x[2] for x in valid_indices], dtype=float)
    if normalize_weights:
        w_sum = float(np.sum(w_vec))
        if w_sum <= 1e-12:
            return 1.0, 0.0
        w_vec = w_vec / w_sum

    cov_arr = cov_matrix.to_numpy(dtype=float, copy=False)
    sub_cov = cov_arr[np.ix_(r_idx, c_idx)]
    sub_cov = np.where(np.isfinite(sub_cov), sub_cov, 0.0)
    port_daily_var = float(w_vec @ sub_cov @ w_vec)
    sigma_annual = math.sqrt(max(0.0, port_daily_var * float(annual_days)))

    if sigma_annual <= 1e-8 or float(target_annual_vol) <= 0.0:
        return 1.0, float(sigma_annual)
    scale = min(1.0, float(target_annual_vol) / sigma_annual)
    return float(scale), float(sigma_annual)


def compute_effective_vol_cap(
    weights: dict[str, float],
    cov_matrix: pd.DataFrame | None,
    target_annual_vol: float,
    *,
    annual_days: int = 252,
    normalize_weights: bool = False,
) -> tuple[float, float]:
    """Shared volatility-targeting helper returning (vol_scale_cap <= 1.0, expected_annual_vol)."""
    scale, sigma_annual = compute_vol_target_scale(
        weights=weights,
        cov_matrix=cov_matrix,
        target_annual_vol=target_annual_vol,
        annual_days=annual_days,
        normalize_weights=normalize_weights,
    )
    return min(1.0, max(0.0, float(scale))), float(sigma_annual)


def compute_correlated_cluster_weight(
    code: str,
    active_weights: dict[str, float],
    corr_matrix: pd.DataFrame | None,
    threshold: float = 0.75,
) -> float:
    """Compute cumulative active weight of `code` and all peers correlated > `threshold`."""
    total = max(0.0, float(active_weights.get(code, 0.0)))
    if corr_matrix is None or corr_matrix.empty:
        return total

    idx_map = {str(c): i for i, c in enumerate(corr_matrix.index)}
    row_idx = idx_map.get(code)
    if row_idx is None:
        return total

    col_map = {str(c): j for j, c in enumerate(corr_matrix.columns)}
    row_vals = corr_matrix.to_numpy(dtype=float, copy=False)[row_idx]
    thr = float(threshold)
    for peer, raw_w in active_weights.items():
        if peer == code:
            continue
        col_idx = col_map.get(peer)
        if col_idx is None:
            continue
        fw = float(raw_w)
        if not math.isfinite(fw) or fw <= 0.0:
            continue
        fval = float(row_vals[col_idx])
        if math.isfinite(fval) and fval > thr:
            total += fw
    return float(total)


def build_portfolio_risk_snapshot(
    positions: list[Position],
    total_equity: float,
    as_of_date: str = "",
    target_annual_vol: float = 0.22,
    cov_matrix: pd.DataFrame | None = None,
    bars_by_code: dict[str, pd.DataFrame] | None = None,
    benchmark_df: pd.DataFrame | None = None,
    industries: dict[str, str] | None = None,
    style_benchmarks: dict[str, str] | None = None,
    items_by_code: dict[str, WatchlistItem] | None = None,
    lookback: int = 60,
) -> PortfolioRiskSnapshot:
    """Build portfolio concentration, style/industry exposure, VaR/CVaR, and stress snapshot."""
    eff_equity = max(0.0, float(total_equity))
    active_positions = [p for p in positions if p.total_shares > 0]

    mv_by_code: dict[str, float] = {}
    pos_by_code: dict[str, Position] = {}
    for pos in active_positions:
        mv = float(pos.market_value)
        if mv <= 0.0:
            px = float(pos.last_price) if pos.last_price > 0.0 else float(pos.avg_cost)
            mv = max(0.0, float(pos.total_shares) * px)
        if mv > 0.0:
            mv_by_code[pos.code] = mv_by_code.get(pos.code, 0.0) + mv
            pos_by_code[pos.code] = pos

    if not mv_by_code:
        return PortfolioRiskSnapshot(
            as_of_date=str(as_of_date or ""),
            position_count=0,
            target_annual_vol=round(float(target_annual_vol), 6),
            vol_scale_factor=1.0,
        )

    total_mv = sum(mv_by_code.values())
    norm_weights = {c: (mv / total_mv if total_mv > 0.0 else 0.0) for c, mv in mv_by_code.items()}
    eq_weights = {c: (mv / eff_equity if eff_equity > 0.0 else 0.0) for c, mv in mv_by_code.items()}

    hhi = sum(w * w for w in norm_weights.values())
    effective_n = (1.0 / hhi) if hhi > 0.0 else 0.0

    sorted_eq_weights = sorted(eq_weights.values(), reverse=True)
    top1_weight = sorted_eq_weights[0] if sorted_eq_weights else 0.0
    top3_weight = sum(sorted_eq_weights[:3])

    style_exposure: dict[str, float] = {}
    industry_exposure: dict[str, float] = {}
    for code, pos in pos_by_code.items():
        w_i = eq_weights.get(code, 0.0)
        item = items_by_code.get(code) if items_by_code else None
        bm = item.benchmark_code.strip() if (item is not None and item.benchmark_code) else ""
        if not bm:
            bm = default_style_benchmark(
                pos.code,
                pos.asset_type,
                pos.name,
                style_benchmarks=style_benchmarks,
            )
        style_exposure[bm] = style_exposure.get(bm, 0.0) + w_i

        if industries:
            ind = str(industries.get(code, "") or "").strip()
            if ind:
                industry_exposure[ind] = industry_exposure.get(ind, 0.0) + w_i

    style_exposure = {k: round(v, 6) for k, v in style_exposure.items()}
    industry_exposure = {k: round(v, 6) for k, v in industry_exposure.items()}

    eff_cov = cov_matrix
    if (eff_cov is None or eff_cov.empty) and bars_by_code:
        held_bars = {c: bars_by_code[c] for c in mv_by_code if c in bars_by_code}
        if held_bars:
            eff_cov, _ = compute_shrunk_covariance_matrix(
                held_bars,
                as_of_date=as_of_date or None,
                lookback=lookback,
            )

    vol_scale_factor, expected_annual_vol = compute_effective_vol_cap(
        weights=eq_weights,
        cov_matrix=eff_cov,
        target_annual_vol=target_annual_vol,
        annual_days=252,
        normalize_weights=False,
    )

    if expected_annual_vol <= 0.0 and bars_by_code:
        # Fallback diagonal daily std estimate when bar count is below min_obs
        var_sum = 0.0
        for code, w_i in eq_weights.items():
            rets = _extract_causal_return_series(
                bars_by_code.get(code),
                as_of_date=as_of_date or None,
                lookback=lookback,
            )
            if len(rets) >= 2:
                daily_var = float(np.var(rets.to_numpy(dtype=float), ddof=1))
                if math.isfinite(daily_var) and daily_var > 0.0:
                    var_sum += (w_i * w_i) * daily_var
        if var_sum > 0.0:
            expected_annual_vol = math.sqrt(var_sum * 252.0)
            if expected_annual_vol > 1e-8 and float(target_annual_vol) > 0.0:
                vol_scale_factor = min(1.0, float(target_annual_vol) / expected_annual_vol)

    daily_vol = (expected_annual_vol / math.sqrt(252.0)) if expected_annual_vol > 0.0 else 0.0
    var_95_1d_pct = _Z_95 * daily_vol
    cvar_95_1d_pct = _CVAR_95_MULT * daily_vol
    var_95_1d_amount = round(var_95_1d_pct * eff_equity, 2)
    cvar_95_1d_amount = round(cvar_95_1d_pct * eff_equity, 2)

    # Stress test: -5% benchmark drop using causal 60-day OLS beta (fallback beta = 1.0)
    bench_rets = _extract_causal_return_series(
        benchmark_df,
        as_of_date=as_of_date or None,
        lookback=lookback,
    )
    weighted_beta = 0.0
    if bars_by_code and not bench_rets.empty:
        sym_ret_map: dict[str, pd.Series] = {}
        for code in eq_weights:
            if code in bars_by_code:
                sr = _extract_causal_return_series(
                    bars_by_code.get(code),
                    as_of_date=as_of_date or None,
                    lookback=lookback,
                )
                if not sr.empty:
                    sym_ret_map[code] = sr
        if sym_ret_map:
            bench_aligned = bench_rets.tail(lookback)
            bench_idx = bench_aligned.index
            rm_full = bench_aligned.to_numpy(dtype=float)
            codes_list = list(sym_ret_map.keys())
            mat = np.column_stack(
                [sym_ret_map[c].reindex(bench_idx).to_numpy(dtype=float) for c in codes_list]
            )
            valid = np.isfinite(mat) & np.isfinite(rm_full)[:, None]
            counts = np.sum(valid, axis=0)
            rm_mat = np.where(valid, rm_full[:, None], 0.0)
            ri_mat = np.where(valid, mat, 0.0)
            safe_cnt = np.maximum(counts, 1).astype(float)
            mean_m = np.sum(rm_mat, axis=0) / safe_cnt
            mean_i = np.sum(ri_mat, axis=0) / safe_cnt
            dm = np.where(valid, rm_full[:, None] - mean_m[None, :], 0.0)
            di = np.where(valid, mat - mean_i[None, :], 0.0)
            ddof_den = np.maximum(counts - 1, 1).astype(float)
            var_m_arr = np.sum(dm * dm, axis=0) / ddof_den
            cov_im_arr = np.sum(di * dm, axis=0) / ddof_den
            beta_by_code: dict[str, float] = {}
            for idx_c, code in enumerate(codes_list):
                if counts[idx_c] >= 10 and var_m_arr[idx_c] > 1e-12:
                    b_val = float(cov_im_arr[idx_c] / var_m_arr[idx_c])
                    if math.isfinite(b_val):
                        beta_by_code[code] = b_val
            for code, w_i in eq_weights.items():
                weighted_beta += w_i * beta_by_code.get(code, 1.0)
        else:
            weighted_beta = sum(eq_weights.values())
    else:
        weighted_beta = sum(eq_weights.values())

    stress_pct = -0.05 * weighted_beta
    stress_amt = round(stress_pct * eff_equity, 2)

    warnings: list[str] = []
    if top1_weight > 0.45:
        warnings.append(f"单一持仓集中度偏高(Top1={top1_weight:.1%})")
    if float(target_annual_vol) > 0.0 and expected_annual_vol > float(target_annual_vol):
        warnings.append(
            f"组合预期年化波动率 {expected_annual_vol:.1%} 高于目标波动率 {float(target_annual_vol):.1%}"
        )

    return PortfolioRiskSnapshot(
        as_of_date=str(as_of_date or ""),
        position_count=len(mv_by_code),
        hhi=round(hhi, 6),
        effective_n=round(effective_n, 4),
        top1_weight=round(top1_weight, 6),
        top3_weight=round(top3_weight, 6),
        style_exposure=style_exposure,
        industry_exposure=industry_exposure,
        expected_annual_vol=round(expected_annual_vol, 6),
        target_annual_vol=round(float(target_annual_vol), 6),
        vol_scale_factor=round(vol_scale_factor, 6),
        var_95_1d_pct=round(var_95_1d_pct, 6),
        var_95_1d_amount=var_95_1d_amount,
        cvar_95_1d_pct=round(cvar_95_1d_pct, 6),
        cvar_95_1d_amount=cvar_95_1d_amount,
        stress_bench_drop_5pct_pnl_pct=round(stress_pct, 6),
        stress_bench_drop_5pct_amount=stress_amt,
        warnings=warnings,
    )


def evaluate_drawdown_guard(
    current_equity: float,
    peak_equity: float,
    base_profile_name: str,
    prev_level: str,
    config: AppConfig,
    halted_days: int = 0,
    probation_anchor_drawdown: float | None = None,
) -> DrawdownGuardState:
    """Evaluate account-level equity drawdown guard with cooldown, probation, and second-halt."""
    cur_eq = float(current_equity)
    pk_eq = float(peak_equity)
    dd = max(0.0, (pk_eq - cur_eq) / pk_eq) if pk_eq > 0.0 else 0.0

    if not config.strategy.enable_drawdown_guard or pk_eq <= 0.0:
        return DrawdownGuardState(
            active_level="NORMAL",
            peak_equity=pk_eq,
            current_equity=cur_eq,
            current_drawdown=round(dd, 6),
            probation_anchor_drawdown=None,
            base_profile=base_profile_name,
            effective_profile=base_profile_name,
            halt_new_buys=False,
            cooldown_remaining=0,
            message="",
        )

    halt_pct = float(config.strategy.drawdown_halt_pct)
    warn_pct = float(config.strategy.drawdown_warn_pct)
    recover_pct = float(config.strategy.drawdown_recover_pct)
    cooldown = max(1, int(getattr(config.strategy, "drawdown_halt_cooldown_days", 15)))
    second_halt_extra = max(
        0.0, float(getattr(config.strategy, "drawdown_second_halt_extra_pct", 0.05))
    )

    # Priority check: probation second-halt re-trigger when already in DOWNGRADED probation
    if prev_level == "DOWNGRADED" and probation_anchor_drawdown is not None:
        anchor_dd = float(probation_anchor_drawdown)
        if dd >= anchor_dd + second_halt_extra:
            return DrawdownGuardState(
                active_level="HALTED",
                peak_equity=pk_eq,
                current_equity=cur_eq,
                current_drawdown=round(dd, 6),
                probation_anchor_drawdown=None,
                base_profile=base_profile_name,
                effective_profile="defensive",
                halt_new_buys=True,
                cooldown_remaining=cooldown,
                message=(
                    f"防守试探期回撤扩至 {dd:.1%}（较试探锚点 {anchor_dd:.1%} 再深跌 "
                    f">= {second_halt_extra:.1%}），二次触发熔断并暂停新开仓（冷却 {cooldown} 交易日）"
                ),
            )
        if dd >= recover_pct:
            return DrawdownGuardState(
                active_level="DOWNGRADED",
                peak_equity=pk_eq,
                current_equity=cur_eq,
                current_drawdown=round(dd, 6),
                probation_anchor_drawdown=anchor_dd,
                base_profile=base_profile_name,
                effective_profile="defensive",
                halt_new_buys=False,
                cooldown_remaining=0,
                message=(
                    f"账户回撤 {dd:.1%} 处于熔断后防守试探期(defensive)，"
                    f"保留试探锚点 {anchor_dd:.1%}"
                ),
            )
        return DrawdownGuardState(
            active_level="NORMAL",
            peak_equity=pk_eq,
            current_equity=cur_eq,
            current_drawdown=round(dd, 6),
            probation_anchor_drawdown=None,
            base_profile=base_profile_name,
            effective_profile=base_profile_name,
            halt_new_buys=False,
            cooldown_remaining=0,
            message="",
        )

    if dd >= halt_pct:
        if halted_days < cooldown:
            rem = cooldown - halted_days
            return DrawdownGuardState(
                active_level="HALTED",
                peak_equity=pk_eq,
                current_equity=cur_eq,
                current_drawdown=round(dd, 6),
                probation_anchor_drawdown=None,
                base_profile=base_profile_name,
                effective_profile="defensive",
                halt_new_buys=True,
                cooldown_remaining=rem,
                message=(
                    f"账户回撤 {dd:.1%} 触发熔断阈值({halt_pct:.0%})，"
                    f"已降档至防守型(defensive)并暂停新开仓（冷却剩余 {rem} 交易日）"
                ),
            )
        anchor_val = (
            float(probation_anchor_drawdown)
            if probation_anchor_drawdown is not None
            else round(dd, 6)
        )
        return DrawdownGuardState(
            active_level="DOWNGRADED",
            peak_equity=pk_eq,
            current_equity=cur_eq,
            current_drawdown=round(dd, 6),
            probation_anchor_drawdown=anchor_val,
            base_profile=base_profile_name,
            effective_profile="defensive",
            halt_new_buys=False,
            cooldown_remaining=0,
            message=(
                f"账户回撤 {dd:.1%} 已完成 {cooldown} 日熔断冷却，"
                f"进入防守试探期(defensive)逐步修复净值"
            ),
        )

    if dd >= warn_pct or (prev_level in ("DOWNGRADED", "HALTED") and dd >= recover_pct):
        from_halted = prev_level == "HALTED"
        eff_profile = (
            "defensive"
            if from_halted
            else _DOWNGRADE_LADDER.get(base_profile_name, "defensive")
        )
        preserved_anchor = (
            (
                float(probation_anchor_drawdown)
                if probation_anchor_drawdown is not None
                else round(dd, 6)
            )
            if from_halted
            else None
        )
        msg = (
            (
                f"账户回撤 {dd:.1%} 从熔断回落进入防守试探期(defensive)，"
                f"保留试探锚点 {preserved_anchor:.1%}"
            )
            if preserved_anchor is not None
            else (
                f"账户回撤 {dd:.1%} 触发警戒/滞回保护，"
                f"风控档位由 {base_profile_name} 降档至 {eff_profile}"
            )
        )
        return DrawdownGuardState(
            active_level="DOWNGRADED",
            peak_equity=pk_eq,
            current_equity=cur_eq,
            current_drawdown=round(dd, 6),
            probation_anchor_drawdown=preserved_anchor,
            base_profile=base_profile_name,
            effective_profile=eff_profile,
            halt_new_buys=False,
            cooldown_remaining=0,
            message=msg,
        )

    return DrawdownGuardState(
        active_level="NORMAL",
        peak_equity=pk_eq,
        current_equity=cur_eq,
        current_drawdown=round(dd, 6),
        probation_anchor_drawdown=None,
        base_profile=base_profile_name,
        effective_profile=base_profile_name,
        halt_new_buys=False,
        cooldown_remaining=0,
        message="",
    )


def prepare_correlation_context(
    candidates: list[SignalResult],
    held_codes: set[str],
    corr_matrix: pd.DataFrame | None,
    *,
    active_weights: dict[str, float] | None = None,
    threshold: float = 0.75,
    min_discount: float = 0.35,
) -> dict[str, object]:
    """Unify correlation discount preprocessing and high-correlation cluster inspection.

    Returns a dictionary containing:
    - ``discounts``: per-candidate soft allocation multipliers from ``compute_correlation_discounts``
    - ``notes``: human-readable correlation discount warnings
    - ``clusters``: mapping from each tracked code to sorted high-correlation peers (corr > threshold)
    - ``cluster_weights``: cumulative active weight per code when ``active_weights`` is supplied
    """
    discounts, notes = compute_correlation_discounts(
        candidates=candidates,
        held_codes=held_codes,
        corr_matrix=corr_matrix,
        threshold=threshold,
        min_discount=min_discount,
    )

    tracked_codes = sorted(set(held_codes) | {c.code for c in candidates})
    clusters: dict[str, list[str]] = {code: [] for code in tracked_codes}
    has_corr = corr_matrix is not None and not corr_matrix.empty
    if has_corr:
        idx_map = {str(c): i for i, c in enumerate(corr_matrix.index)}
        col_map = {str(c): j for j, c in enumerate(corr_matrix.columns)}
        corr_arr = corr_matrix.to_numpy(dtype=float, copy=False)
        thr = float(threshold)
        for code in tracked_codes:
            row_idx = idx_map.get(code)
            if row_idx is None:
                continue
            row_vals = corr_arr[row_idx]
            peers: list[str] = []
            for peer in tracked_codes:
                if peer == code:
                    continue
                col_idx = col_map.get(peer)
                if col_idx is None:
                    continue
                fval = float(row_vals[col_idx])
                if math.isfinite(fval) and fval > thr:
                    peers.append(peer)
            clusters[code] = peers

    cluster_weights: dict[str, float] = {}
    if active_weights is not None:
        for code in tracked_codes:
            cluster_weights[code] = round(
                compute_correlated_cluster_weight(
                    code=code,
                    active_weights=active_weights,
                    corr_matrix=corr_matrix,
                    threshold=threshold,
                ),
                6,
            )

    return {
        "discounts": discounts,
        "notes": notes,
        "clusters": clusters,
        "cluster_weights": cluster_weights,
    }

