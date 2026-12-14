"""与业务无关的纯统计工具（正态分布近似、收益矩、Deflated Sharpe Ratio）。

从 research/experiments.py 下沉到基础设施层，供回测与研究共同依赖，
避免 backtest 与 research 之间的双向依赖。
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function without scipy."""
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))


def norm_ppf(p: float) -> float:
    """Acklam's rational approximation to the standard normal inverse CDF (p in (0, 1))."""
    if p <= 0.0:
        return -8.0
    if p >= 1.0:
        return 8.0
    if p == 0.5:
        return 0.0

    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )

    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        num = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
        den = ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        return num / den
    if p <= p_high:
        q = p - 0.5
        r = q * q
        num = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
        den = (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        return num / den
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    num = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
    den = ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    return -(num / den)


def compute_return_moments(equity_curve: list[dict[str, Any]]) -> tuple[int, float, float]:
    """Return (n_obs, skewness, kurtosis) of daily equity returns."""
    if len(equity_curve) < 5:
        return len(equity_curve), 0.0, 3.0
    equities = np.array([float(pt.get("equity", 0.0)) for pt in equity_curve], dtype=float)
    valid = equities > 0.0
    if int(np.sum(valid)) < 5:
        return len(equity_curve), 0.0, 3.0
    eq = equities[valid]
    rets = np.diff(eq) / eq[:-1]
    n = len(rets)
    if n < 4:
        return n, 0.0, 3.0
    std = float(np.std(rets, ddof=1))
    if std <= 1e-12:
        return n, 0.0, 3.0
    z = (rets - float(np.mean(rets))) / std
    skew = float(np.mean(z**3))
    kurt = float(np.mean(z**4))
    return n, skew, max(1.0, kurt)


def compute_return_performance_metrics(
    rets: np.ndarray,
    *,
    trading_days_per_year: int = 252,
    risk_free_annual: float = 0.02,
    total_return: float | None = None,
    years: float | None = None,
    max_drawdown: float | None = None,
) -> tuple[float, float, float, float]:
    """Return unrounded (cagr, annual_vol, sharpe_ratio, max_drawdown) from daily returns."""
    arr = np.asarray(rets, dtype=float)
    arr = arr[np.isfinite(arr)]
    n = len(arr)
    if n == 0:
        return 0.0, 0.0, 0.0, 0.0

    tdpy = max(1, int(trading_days_per_year))
    if total_return is None:
        nav = np.cumprod(1.0 + arr)
        eff_total_ret = float(nav[-1] - 1.0)
    else:
        nav = None
        eff_total_ret = float(total_return)

    eff_years = float(years) if years is not None else max(1.0 / tdpy, n / float(tdpy))
    cagr = (
        float((1.0 + eff_total_ret) ** (1.0 / eff_years) - 1.0)
        if eff_total_ret > -1.0
        else -1.0
    )

    daily_std = float(np.std(arr, ddof=1)) if n > 1 else 0.0
    ann_vol = daily_std * math.sqrt(tdpy)
    rf_daily = float(risk_free_annual) / float(tdpy)
    sharpe = (
        ((float(np.mean(arr)) - rf_daily) / daily_std) * math.sqrt(tdpy)
        if daily_std > 1e-12
        else 0.0
    )

    if max_drawdown is not None:
        eff_max_dd = max(0.0, float(max_drawdown))
    else:
        if nav is None:
            nav = np.cumprod(1.0 + arr)
        peak = np.maximum.accumulate(np.concatenate(([1.0], nav)))
        dd = (peak[1:] - nav) / np.where(peak[1:] > 0.0, peak[1:], 1.0)
        eff_max_dd = float(np.max(dd)) if len(dd) > 0 else 0.0

    return cagr, ann_vol, sharpe, max(0.0, eff_max_dd)


def compute_deflated_sharpe_ratio(
    observed_sharpe: float,
    n_obs: int,
    *,
    skew: float = 0.0,
    kurtosis: float = 3.0,
    trial_count: int = 1,
    sr_std_across_trials: float = 0.45,
) -> float:
    """Compute Bailey & López de Prado Deflated Sharpe Ratio (DSR) in [0, 1].

    `observed_sharpe` is annualized Sharpe; internally converted to per-period (daily) Sharpe
    using sqrt(252) so variance scaling matches Bailey & López de Prado (2014).
    """
    if n_obs < 10 or not math.isfinite(observed_sharpe):
        return 0.0

    ann_factor = math.sqrt(252.0)
    sr_daily = observed_sharpe / ann_factor
    sr_std_daily = max(1e-6, sr_std_across_trials / ann_factor)

    m = max(1, int(trial_count))
    if m == 1:
        sr0_daily = 0.0
    else:
        euler_gamma = 0.5772156649015329
        z1 = norm_ppf(1.0 - 1.0 / float(m))
        z2 = norm_ppf(1.0 - 1.0 / (float(m) * math.e))
        expected_max_z = (1.0 - euler_gamma) * z1 + euler_gamma * z2
        sr0_daily = sr_std_daily * expected_max_z

    denom_inner = 1.0 - skew * sr_daily + ((kurtosis - 1.0) / 4.0) * (sr_daily**2)
    denom_inner = max(1e-6, denom_inner)
    z_stat = ((sr_daily - sr0_daily) * math.sqrt(float(max(1, n_obs - 1)))) / math.sqrt(denom_inner)
    return round(float(max(0.0, min(1.0, norm_cdf(z_stat)))), 4)


def compute_moving_block_bootstrap_sharpe(
    equity_curve: list[dict[str, Any]],
    *,
    block_size: int = 10,
    n_bootstrap: int = 1000,
    risk_free_annual: float = 0.02,
    seed: int = 42,
) -> dict[str, float | int]:
    """Estimate OOS Sharpe confidence interval & P(Sharpe > 0) via Moving Block Bootstrap.

    Uses contiguous blocks of length `block_size` to preserve short-term serial correlation
    and volatility clustering in daily strategy returns.
    """
    eff_block = max(2, int(block_size))
    eff_draws = max(50, int(n_bootstrap))
    if len(equity_curve) < 21:
        return {
            "n_obs": max(0, len(equity_curve) - 1),
            "block_size": eff_block,
            "n_bootstrap": eff_draws,
            "prob_positive": 0.0,
            "ci_low_95": 0.0,
            "ci_high_95": 0.0,
            "mean_sharpe": 0.0,
        }

    equities = np.array([float(pt.get("equity", 0.0)) for pt in equity_curve], dtype=float)
    valid = equities > 0.0
    if int(np.sum(valid)) < 21:
        return {
            "n_obs": max(0, int(np.sum(valid)) - 1),
            "block_size": eff_block,
            "n_bootstrap": eff_draws,
            "prob_positive": 0.0,
            "ci_low_95": 0.0,
            "ci_high_95": 0.0,
            "mean_sharpe": 0.0,
        }

    eq = equities[valid]
    rets = np.diff(eq) / eq[:-1]
    rets = rets[np.isfinite(rets)]
    n = len(rets)
    if n < 20:
        return {
            "n_obs": n,
            "block_size": eff_block,
            "n_bootstrap": eff_draws,
            "prob_positive": 0.0,
            "ci_low_95": 0.0,
            "ci_high_95": 0.0,
            "mean_sharpe": 0.0,
        }

    eff_block = min(eff_block, max(2, n // 2))
    n_blocks = int(math.ceil(n / float(eff_block)))
    max_start = n - eff_block + 1
    rng = np.random.default_rng(int(seed))
    starts = rng.integers(0, max_start, size=(eff_draws, n_blocks))
    offsets = np.arange(eff_block, dtype=np.int64)
    idx = (starts[:, :, None] + offsets[None, None, :]).reshape(eff_draws, -1)[:, :n]
    sampled = rets[idx]

    rf_daily = float(risk_free_annual) / 252.0
    excess = sampled - rf_daily
    means = np.mean(excess, axis=1)
    stds = np.std(excess, axis=1, ddof=1)
    sharpes = np.where(stds > 1e-12, (means / np.where(stds > 1e-12, stds, 1.0)) * math.sqrt(252.0), 0.0)

    prob_pos = float(np.mean(sharpes > 0.0))
    ci_low = float(np.percentile(sharpes, 2.5))
    ci_high = float(np.percentile(sharpes, 97.5))
    mean_sr = float(np.mean(sharpes))
    return {
        "n_obs": int(n),
        "block_size": int(eff_block),
        "n_bootstrap": int(eff_draws),
        "prob_positive": round(prob_pos, 4),
        "ci_low_95": round(ci_low, 4),
        "ci_high_95": round(ci_high, 4),
        "mean_sharpe": round(mean_sr, 4),
    }


def _average_ranks_1d(values: np.ndarray) -> np.ndarray:
    """Return 1-based average ranks (ascending) for a 1D array without scipy."""
    n = len(values)
    order = np.argsort(values, kind="mergesort")
    sorted_v = values[order]
    ranks = np.empty(n, dtype=float)
    i = 0
    while i < n:
        j = i
        while j + 1 < n and sorted_v[j + 1] == sorted_v[i]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        ranks[order[i : j + 1]] = avg_rank
        i = j + 1
    return ranks


def compute_cscv_pbo(
    return_matrix: np.ndarray,
    *,
    n_splits: int = 8,
    max_combinations: int = 1000,
    risk_free_annual: float = 0.02,
    seed: int = 42,
) -> dict[str, Any]:
    """Combinatorially Symmetric Cross-Validation (CSCV) / Probability of Backtest Overfitting (PBO).

    Implements Bailey, Borwein, López de Prado & Zhu (2015) using block sufficient statistics
    for exact, fast evaluation over C(S, S/2) symmetric IS/OOS partitions.
    """
    from itertools import combinations

    arr = np.asarray(return_matrix, dtype=float)
    if arr.ndim != 2:
        return {
            "sufficient_data": False,
            "reason": "收益矩阵必须为二维 (T, N)",
            "n_obs": 0,
            "n_trials": 0,
            "n_splits": 0,
            "n_combinations": 0,
            "pbo": 1.0,
            "oos_prob_loss": 1.0,
            "is_oos_rank_corr": 0.0,
            "is_mean_sharpe": 0.0,
            "oos_mean_sharpe": 0.0,
            "sharpe_degradation": 0.0,
            "logit_mean": 0.0,
            "logit_median": 0.0,
            "logit_p10": 0.0,
            "logit_p90": 0.0,
        }

    # Keep only rows where all trials have finite returns
    finite_rows = np.all(np.isfinite(arr), axis=1)
    clean = arr[finite_rows]
    t_total, n_trials = clean.shape

    if n_trials < 2:
        return {
            "sufficient_data": False,
            "reason": f"候选配置数不足（需要 >= 2，当前 {n_trials}）",
            "n_obs": int(t_total),
            "n_trials": int(n_trials),
            "n_splits": 0,
            "n_combinations": 0,
            "pbo": 1.0,
            "oos_prob_loss": 1.0,
            "is_oos_rank_corr": 0.0,
            "is_mean_sharpe": 0.0,
            "oos_mean_sharpe": 0.0,
            "sharpe_degradation": 0.0,
            "logit_mean": 0.0,
            "logit_median": 0.0,
            "logit_p10": 0.0,
            "logit_p90": 0.0,
        }

    # Resolve even S such that each block has >= 10 trading days (minimum 4 blocks => >= 40 days)
    req_s = max(4, int(n_splits))
    if req_s % 2 == 1:
        req_s -= 1
    max_feasible_s = t_total // 10
    if max_feasible_s % 2 == 1:
        max_feasible_s -= 1
    eff_s = min(req_s, max_feasible_s, 16)
    if eff_s < 4:
        return {
            "sufficient_data": False,
            "reason": f"有效对齐交易日不足（需要 >= 40 天以构建至少 4 个子块，当前 {t_total} 天）",
            "n_obs": int(t_total),
            "n_trials": int(n_trials),
            "n_splits": 0,
            "n_combinations": 0,
            "pbo": 1.0,
            "oos_prob_loss": 1.0,
            "is_oos_rank_corr": 0.0,
            "is_mean_sharpe": 0.0,
            "oos_mean_sharpe": 0.0,
            "sharpe_degradation": 0.0,
            "logit_mean": 0.0,
            "logit_median": 0.0,
            "logit_p10": 0.0,
            "logit_p90": 0.0,
        }

    block_len = t_total // eff_s
    t_eff = block_len * eff_s
    trimmed = clean[t_total - t_eff :]
    rf_daily = float(risk_free_annual) / 252.0
    excess = trimmed - rf_daily

    # Block sufficient statistics: (S, N)
    blocks = excess.reshape(eff_s, block_len, n_trials)
    block_sum = np.sum(blocks, axis=1)
    block_sumsq = np.sum(blocks * blocks, axis=1)
    total_sum = np.sum(block_sum, axis=0)
    total_sumsq = np.sum(block_sumsq, axis=0)

    half_s = eff_s // 2
    half_len = float(half_s * block_len)
    ann_sqrt = math.sqrt(252.0)

    all_combos = list(combinations(range(eff_s), half_s))
    eff_cap = max(20, int(max_combinations))
    if len(all_combos) > eff_cap:
        rng = np.random.default_rng(int(seed))
        pick = rng.choice(len(all_combos), size=eff_cap, replace=False)
        combos = [all_combos[int(i)] for i in sorted(pick)]
    else:
        combos = all_combos

    n_comb = len(combos)
    logits = np.empty(n_comb, dtype=float)
    is_best_sr = np.empty(n_comb, dtype=float)
    oos_selected_sr = np.empty(n_comb, dtype=float)
    rank_corrs: list[float] = []

    def _sharpe_from_sums(s1: np.ndarray, s2: np.ndarray) -> np.ndarray:
        mu = s1 / half_len
        var = (s2 - half_len * mu * mu) / max(1.0, half_len - 1.0)
        std = np.sqrt(np.maximum(var, 0.0))
        return np.where(std > 1e-12, (mu / np.where(std > 1e-12, std, 1.0)) * ann_sqrt, 0.0)

    for c_idx, is_blocks in enumerate(combos):
        idx_arr = np.array(is_blocks, dtype=np.int64)
        is_s1 = np.sum(block_sum[idx_arr], axis=0)
        is_s2 = np.sum(block_sumsq[idx_arr], axis=0)
        oos_s1 = total_sum - is_s1
        oos_s2 = total_sumsq - is_s2

        sr_is = _sharpe_from_sums(is_s1, is_s2)
        sr_oos = _sharpe_from_sums(oos_s1, oos_s2)

        best_n = int(np.argmax(sr_is))
        is_best_sr[c_idx] = float(sr_is[best_n])
        oos_selected_sr[c_idx] = float(sr_oos[best_n])

        oos_ranks = _average_ranks_1d(sr_oos)
        w_bar = float(oos_ranks[best_n]) / float(n_trials + 1)
        w_bar = max(1e-6, min(1.0 - 1e-6, w_bar))
        logits[c_idx] = math.log(w_bar / (1.0 - w_bar))

        if n_trials >= 3:
            is_ranks = _average_ranks_1d(sr_is)
            std_is = float(np.std(is_ranks))
            std_oos = float(np.std(oos_ranks))
            if std_is > 1e-12 and std_oos > 1e-12:
                corr = float(np.corrcoef(is_ranks, oos_ranks)[0, 1])
                if math.isfinite(corr):
                    rank_corrs.append(corr)

    pbo = float(np.mean(logits <= 0.0))
    oos_prob_loss = float(np.mean(oos_selected_sr <= 0.0))
    mean_is_sr = float(np.mean(is_best_sr))
    mean_oos_sr = float(np.mean(oos_selected_sr))
    mean_rank_corr = float(np.mean(rank_corrs)) if rank_corrs else 0.0

    return {
        "sufficient_data": True,
        "reason": "",
        "n_obs": int(t_eff),
        "n_trials": int(n_trials),
        "n_splits": int(eff_s),
        "n_combinations": int(n_comb),
        "pbo": round(pbo, 4),
        "oos_prob_loss": round(oos_prob_loss, 4),
        "is_oos_rank_corr": round(mean_rank_corr, 4),
        "is_mean_sharpe": round(mean_is_sr, 4),
        "oos_mean_sharpe": round(mean_oos_sr, 4),
        "sharpe_degradation": round(mean_oos_sr - mean_is_sr, 4),
        "logit_mean": round(float(np.mean(logits)), 4),
        "logit_median": round(float(np.median(logits)), 4),
        "logit_p10": round(float(np.percentile(logits, 10)), 4),
        "logit_p90": round(float(np.percentile(logits, 90)), 4),
    }
