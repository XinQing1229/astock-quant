from __future__ import annotations

from typing import Any

from astock_quant.config import AppConfig
from astock_quant.models import BacktestResult, ExperimentRecord, WalkForwardResult
from astock_quant.core.stats import compute_deflated_sharpe_ratio, compute_return_moments
from astock_quant.core.time_utils import today_cn_str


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
    fm = (fill_mode or "next_open").strip().lower()
    dt_str = (run_date or today_cn_str()).replace("-", "")[:8]
    return f"{p}_{h8}_{eng}_{fm}_{dt_str}"


def _build_etf_experiment_params(
    config: AppConfig,
    *,
    etf_summary: dict[str, Any] | None = None,
    extra_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if isinstance(etf_summary, dict) and isinstance(etf_summary.get("config"), dict):
        params: dict[str, Any] = dict(etf_summary["config"])
        if etf_summary.get("use_splice"):
            params["use_splice"] = True
    else:
        st = config.strategy
        params = {
            "allocation_mode": st.etf_allocation_mode,
            "core_weight": st.etf_core_weight,
            "satellite_weight": st.etf_satellite_weight,
            "dynamic_vol_window": st.etf_dynamic_vol_window,
            "core_weighting_method": st.etf_core_weighting_method,
            "core_vol_window": st.etf_core_vol_window,
            "core_max_asset_weight": st.etf_core_max_asset_weight,
            "core_rebalance_freq": st.etf_core_rebalance_freq,
            "core_drift_deadband": st.etf_core_drift_deadband,
            "satellite_pool_name": st.etf_satellite_pool_name,
            "satellite_score_method": st.etf_satellite_score_method,
            "satellite_lookback_days": st.etf_satellite_lookback_days,
            "satellite_volume_factor_weight": st.etf_satellite_volume_factor_weight,
            "satellite_top_k": st.etf_satellite_top_k,
            "satellite_rebalance_freq": st.etf_satellite_rebalance_freq,
            "slippage_rate": st.etf_slippage_rate,
            "exempt_min5": st.etf_exempt_min5,
        }
    if extra_params:
        params.update(extra_params)
    return params


def build_experiment_record(
    *,
    res: BacktestResult,
    config: AppConfig,
    tag: str = "",
    split_type: str = "full",
    trial_count: int = 1,
    notes: str = "",
    data_version: dict[str, Any] | None = None,
    config_content_hash: str = "",
    extra_params: dict[str, Any] | None = None,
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
    if res.scoring_mode == "etf_rotation":
        params = _build_etf_experiment_params(
            config,
            etf_summary=res.etf_summary,
            extra_params=extra_params,
        )
        if res.etf_gate:
            params["etf_gate_passed"] = bool(res.etf_gate.get("passed"))
            params["etf_gate_score"] = (
                f"{res.etf_gate.get('passed_count', 0)}/{res.etf_gate.get('total_count', 0)}"
            )
    else:
        eff_cfg = config.resolve_effective_config(res.scoring_mode)
        strat = eff_cfg.strategy
        params = {
            "weights": strat.weights.model_dump(),
            "active_factors": strat.active_factors,
            "score_calibration": strat.score_calibration,
            "alpha_ema_span": strat.alpha_ema_span,
            "neutralize_strength": strat.neutralize_strength,
            "family_neutralize_strength": dict(strat.family_neutralize_strength),
            "icir_use_neutralized_label": strat.icir_use_neutralized_label,
            "rebalance_frequency": strat.rebalance_frequency,
            "min_holding_days": strat.min_holding_days,
            "enter_rank_top_k": strat.enter_rank_top_k,
            "exit_rank_top_k": strat.exit_rank_top_k,
            "enter_rank_pct": strat.enter_rank_pct,
            "exit_rank_pct": strat.exit_rank_pct,
            "filter_tradable_before_rank": strat.filter_tradable_before_rank,
            "min_swap_score_delta": strat.min_swap_score_delta,
            "vol_targeting_active_deleverage": strat.vol_targeting_active_deleverage,
            "max_positions": strat.max_positions,
            "enable_continuous_regime": strat.enable_continuous_regime,
            "defensive_etf_max_total_weight": strat.defensive_etf_max_total_weight,
        }
        if extra_params:
            params.update(extra_params)
    if data_version:
        params["data_version"] = dict(data_version)
    if str(config_content_hash or "").strip():
        params["config_content_hash"] = str(config_content_hash).strip()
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
    config_content_hash: str = "",
    extra_params: dict[str, Any] | None = None,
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
    if wf.scoring_mode == "etf_rotation":
        params = _build_etf_experiment_params(config, extra_params=extra_params)
        params["walk_forward"] = {
            "window_mode": wf.window_mode,
            "train_days": wf.train_days,
            "test_days": wf.test_days,
            "step_days": wf.step_days,
            "window_count": len(wf.windows),
        }
    else:
        eff_cfg = config.resolve_effective_config(wf.scoring_mode)
        strat = eff_cfg.strategy
        params = {
            "weights": strat.weights.model_dump(),
            "active_factors": strat.active_factors,
            "score_calibration": strat.score_calibration,
            "alpha_ema_span": strat.alpha_ema_span,
            "neutralize_strength": strat.neutralize_strength,
            "family_neutralize_strength": dict(strat.family_neutralize_strength),
            "icir_use_neutralized_label": strat.icir_use_neutralized_label,
            "rebalance_frequency": strat.rebalance_frequency,
            "min_holding_days": strat.min_holding_days,
            "enter_rank_top_k": strat.enter_rank_top_k,
            "exit_rank_top_k": strat.exit_rank_top_k,
            "enter_rank_pct": strat.enter_rank_pct,
            "exit_rank_pct": strat.exit_rank_pct,
            "filter_tradable_before_rank": strat.filter_tradable_before_rank,
            "min_swap_score_delta": strat.min_swap_score_delta,
            "vol_targeting_active_deleverage": strat.vol_targeting_active_deleverage,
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
        if extra_params:
            params.update(extra_params)
    if data_version:
        params["data_version"] = dict(data_version)
    if str(config_content_hash or "").strip():
        params["config_content_hash"] = str(config_content_hash).strip()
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
