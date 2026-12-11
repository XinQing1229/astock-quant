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
