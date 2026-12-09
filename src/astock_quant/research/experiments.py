from __future__ import annotations

import math
from typing import Any

import numpy as np

from astock_quant.config import AppConfig
from astock_quant.models import BacktestResult, ExperimentRecord, WalkForwardResult
from astock_quant.time_utils import today_cn_str


def format_experiment_tag(
    prefix: str,
    dataset_hash: str,
    scoring_mode: str,
    fill_mode: str,
    run_date: str | None = None,
) -> str:
    """Build standardized experiment tag: <prefix>_<hash8>_<engine>_<fill>_<yyyymmdd>."""
    p = (prefix or "exp").strip().lower()
    h8 = (dataset_hash or "unknown").strip()[:8]
    eng = (scoring_mode or "unknown").strip().lower()
    fm = (fill_mode or "close").strip().lower()
    dt_str = (run_date or today_cn_str()).replace("-", "")[:8]
    return f"{p}_{h8}_{eng}_{fm}_{dt_str}"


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


def build_experiment_record(
    *,
    res: BacktestResult,
    config: AppConfig,
    tag: str = "",
    split_type: str = "full",
    trial_count: int = 1,
    notes: str = "",
    data_version: dict[str, Any] | None = None,
) -> ExperimentRecord:
    """Convert a BacktestResult + active strategy config into a trackable ExperimentRecord with DSR."""
    n_obs, skew, kurt = compute_return_moments(res.equity_curve)
    dsr = compute_deflated_sharpe_ratio(
        observed_sharpe=float(res.metrics.sharpe_ratio),
        n_obs=n_obs,
        skew=skew,
        kurtosis=kurt,
        trial_count=trial_count,
    )
    eff_cfg = config.resolve_effective_config(res.scoring_mode)
    strat = eff_cfg.strategy
    params = {
        "weights": strat.weights.model_dump(),
        "active_factors": strat.active_factors,
        "score_calibration": strat.score_calibration,
        "alpha_ema_span": strat.alpha_ema_span,
        "neutralize_strength": strat.neutralize_strength,
        "rebalance_frequency": strat.rebalance_frequency,
        "min_holding_days": strat.min_holding_days,
        "enter_rank_top_k": strat.enter_rank_top_k,
        "exit_rank_top_k": strat.exit_rank_top_k,
        "enter_rank_pct": strat.enter_rank_pct,
        "exit_rank_pct": strat.exit_rank_pct,
        "max_positions": strat.max_positions,
        "enable_continuous_regime": strat.enable_continuous_regime,
        "defensive_etf_max_total_weight": strat.defensive_etf_max_total_weight,
    }
    if data_version:
        params["data_version"] = dict(data_version)
    metrics = res.metrics.model_dump()
    return ExperimentRecord(
        tag=tag,
        scoring_mode=res.scoring_mode,
        profile_name=res.profile_name,
        fill_mode=res.fill_mode,
        start_date=res.start_date,
        end_date=res.end_date,
        split_type=split_type,
        params=params,
        metrics=metrics,
        dsr=dsr,
        trial_count=max(1, int(trial_count)),
        notes=notes,
    )


def build_walk_forward_experiment_record(
    *,
    wf: WalkForwardResult,
    config: AppConfig,
    tag: str = "",
    trial_count: int = 1,
    notes: str = "",
    data_version: dict[str, Any] | None = None,
) -> ExperimentRecord:
    """Convert a stitched out-of-sample WalkForwardResult into a DSR-tracked experiment."""
    n_obs, skew, kurt = compute_return_moments(wf.stitched_equity_curve)
    dsr = compute_deflated_sharpe_ratio(
        observed_sharpe=float(wf.stitched_metrics.sharpe_ratio),
        n_obs=n_obs,
        skew=skew,
        kurtosis=kurt,
        trial_count=trial_count,
    )
    eff_cfg = config.resolve_effective_config(wf.scoring_mode)
    strat = eff_cfg.strategy
    params = {
        "weights": strat.weights.model_dump(),
        "active_factors": strat.active_factors,
        "score_calibration": strat.score_calibration,
        "alpha_ema_span": strat.alpha_ema_span,
        "neutralize_strength": strat.neutralize_strength,
        "rebalance_frequency": strat.rebalance_frequency,
        "min_holding_days": strat.min_holding_days,
        "enter_rank_top_k": strat.enter_rank_top_k,
        "exit_rank_top_k": strat.exit_rank_top_k,
        "enter_rank_pct": strat.enter_rank_pct,
        "exit_rank_pct": strat.exit_rank_pct,
        "max_positions": strat.max_positions,
        "enable_continuous_regime": strat.enable_continuous_regime,
        "defensive_etf_max_total_weight": strat.defensive_etf_max_total_weight,
        "walk_forward": {
            "window_mode": wf.window_mode,
            "train_days": wf.train_days,
            "test_days": wf.test_days,
            "step_days": wf.step_days,
            "window_count": len(wf.windows),
        },
    }
    if data_version:
        params["data_version"] = dict(data_version)
    return ExperimentRecord(
        tag=tag,
        scoring_mode=wf.scoring_mode,
        profile_name=wf.profile_name,
        fill_mode=wf.fill_mode,
        start_date=wf.start_date,
        end_date=wf.end_date,
        split_type="walk_forward",
        params=params,
        metrics=wf.stitched_metrics.model_dump(),
        dsr=dsr,
        trial_count=max(1, int(trial_count)),
        notes=notes,
    )
