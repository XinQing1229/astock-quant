from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class EvaluationGateCheck(BaseModel):
    """Single check item in a strategy evaluation gate."""

    name: str
    passed: bool
    actual: str
    threshold: str
    detail: str = ""


class CSCVTrialSummary(BaseModel):
    """Summary of a single trial configuration included in the CSCV/PBO matrix."""

    trial_id: str
    label: str
    params: dict[str, Any] = Field(default_factory=dict)
    total_return: float = 0.0
    annual_return: float = 0.0
    sharpe_ratio: float = 0.0
    max_drawdown: float = 0.0
    trade_count: int = 0


class CSCVPBOResult(BaseModel):
    """Phase 1.1: Combinatorially Symmetric Cross-Validation & Probability of Backtest Overfitting."""

    start_date: str = ""
    end_date: str = ""
    profile_name: str = ""
    scoring_mode: str = ""
    fill_mode: str = "next_open"
    sufficient_data: bool = False
    n_obs: int = 0
    n_trials: int = 0
    n_splits: int = 0
    n_combinations: int = 0
    pbo: float = 1.0
    oos_prob_loss: float = 1.0
    is_oos_rank_corr: float = 0.0
    is_mean_sharpe: float = 0.0
    oos_mean_sharpe: float = 0.0
    sharpe_degradation: float = 0.0
    logit_mean: float = 0.0
    logit_median: float = 0.0
    logit_p10: float = 0.0
    logit_p90: float = 0.0
    passed: bool = False
    tier: str = "FAIL"  # "EXCELLENT" | "PASS" | "FAIL" | "INSUFFICIENT_DATA"
    checks: list[EvaluationGateCheck] = Field(default_factory=list)
    trials: list[CSCVTrialSummary] = Field(default_factory=list)
    summary: str = ""


class CapacityTierPoint(BaseModel):
    """Capacity & square-root market impact estimate at a single capital scale."""

    capital: float
    capital_wan: float
    avg_adv_participation: float = 0.0
    max_adv_participation: float = 0.0
    pct_trades_over_cap: float = 0.0
    avg_impact_bps: float = 0.0
    annual_impact_drag: float = 0.0
    net_annual_return: float = 0.0
    net_sharpe: float = 0.0
    net_excess_return: float = 0.0
    sharpe_retention: float = 0.0
    within_safe_bounds: bool = False


class CapacityBottleneckSymbol(BaseModel):
    """Symbol contributing the highest market-impact drag / ADV participation."""

    code: str
    name: str = ""
    trade_count: int = 0
    avg_adv20: float = 0.0
    avg_order_notional: float = 0.0
    max_participation_at_ref: float = 0.0
    avg_impact_bps_at_ref: float = 0.0


class CapacityEstimationResult(BaseModel):
    """Phase 1.2: Market impact & strategy capacity ceiling estimation."""

    start_date: str = ""
    end_date: str = ""
    profile_name: str = ""
    scoring_mode: str = ""
    fill_mode: str = "next_open"
    base_capital: float = 100000.0
    impact_coeff: float = 0.5
    max_adv_participation_limit: float = 0.10
    base_annual_return: float = 0.0
    base_sharpe: float = 0.0
    base_excess_return: float = 0.0
    base_annual_turnover: float = 0.0
    trade_count: int = 0
    breakeven_capacity: float | None = None
    recommended_safe_capacity: float | None = None
    tiers: list[CapacityTierPoint] = Field(default_factory=list)
    bottleneck_symbols: list[CapacityBottleneckSymbol] = Field(default_factory=list)
    summary: str = ""


class StrategyMarginalAlphaRow(BaseModel):
    """Standalone performance and marginal alpha contribution of one strategy in a portfolio."""

    strategy_key: str
    label: str = ""
    annual_return: float = 0.0
    annual_volatility: float = 0.0
    sharpe_ratio: float = 0.0
    max_drawdown: float = 0.0
    excess_return: float = 0.0
    avg_pairwise_corr: float = 0.0
    avg_stress_corr: float = 0.0
    marginal_alpha_annual: float = 0.0
    marginal_alpha_t_stat: float = 0.0
    marginal_r2: float = 0.0
    marginal_sharpe_delta: float = 0.0
    synergy_verdict: str = "NEUTRAL"  # "ADDITIVE" | "NEUTRAL" | "REDUNDANT"


class PortfolioAllocationSuggestion(BaseModel):
    """Suggested multi-strategy allocation portfolio under a weighting scheme."""

    scheme: str  # "equal_weight" | "inverse_volatility" | "max_sharpe"
    label: str = ""
    weights: dict[str, float] = Field(default_factory=dict)
    annual_return: float = 0.0
    annual_volatility: float = 0.0
    sharpe_ratio: float = 0.0
    max_drawdown: float = 0.0
    diversification_ratio: float = 1.0


class MultiStrategyEvaluationResult(BaseModel):
    """Phase 2.1: Multi-strategy correlation, tail correlation, marginal alpha & allocation."""

    start_date: str = ""
    end_date: str = ""
    fill_mode: str = "next_open"
    profile_name: str = ""
    aligned_days: int = 0
    strategy_keys: list[str] = Field(default_factory=list)
    correlation_matrix: dict[str, dict[str, float]] = Field(default_factory=dict)
    stress_correlation_matrix: dict[str, dict[str, float]] = Field(default_factory=dict)
    strategies: list[StrategyMarginalAlphaRow] = Field(default_factory=list)
    allocations: list[PortfolioAllocationSuggestion] = Field(default_factory=list)
    summary: str = ""


class RollingDecayPoint(BaseModel):
    """Single rolling window point for live/paper alpha decay monitoring."""

    trade_date: str
    rolling_20d_sharpe: float | None = None
    rolling_60d_sharpe: float | None = None
    rolling_20d_drift: float | None = None
    cumulative_drift: float = 0.0


class PaperDriftMonitorResult(BaseModel):
    """Phase 2.2: Paper-vs-Backtest drift, slippage deviation & alpha decay monitor."""

    account: str = "paper"
    strategy_key: str = ""
    profile_name: str = ""
    fill_mode: str = "next_open"
    start_date: str = ""
    end_date: str = ""
    aligned_days: int = 0
    paper_total_return: float = 0.0
    backtest_total_return: float = 0.0
    cumulative_return_drift: float = 0.0
    annualized_drift: float = 0.0
    tracking_error_annual: float = 0.0
    drift_information_ratio: float = 0.0
    paper_sharpe: float = 0.0
    backtest_sharpe: float = 0.0
    sharpe_gap: float = 0.0
    paper_max_drawdown: float = 0.0
    backtest_max_drawdown: float = 0.0
    weighted_slippage_bps: float = 0.0
    assumed_slippage_bps: float = 10.0
    slippage_deviation_bps: float = 0.0
    fill_rate: float = 0.0
    rolling_20d_sharpe_latest: float | None = None
    rolling_60d_sharpe_latest: float | None = None
    decay_slope_per_month: float = 0.0
    status: str = "INSUFFICIENT_DATA"  # "HEALTHY" | "WATCH" | "DECAY_ALERT" | "INSUFFICIENT_DATA"
    checks: list[EvaluationGateCheck] = Field(default_factory=list)
    rolling_series: list[RollingDecayPoint] = Field(default_factory=list)
    summary: str = ""
