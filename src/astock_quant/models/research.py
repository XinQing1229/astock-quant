from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from astock_quant.models.trading import RiskAttributionSummary, TradeRecord


class RegimePerformance(BaseModel):
    regime: str
    days: int
    total_return: float
    annual_return: float
    max_drawdown: float
    avg_position_ratio: float


class StressScenarioPerformance(BaseModel):
    scenario_id: str
    name: str
    start_date: str
    end_date: str
    trading_days: int
    total_return: float
    benchmark_return: float
    excess_return: float
    max_drawdown: float
    sharpe_ratio: float = 0.0
    avg_position_ratio: float = 0.0


class BacktestMetrics(BaseModel):
    total_return: float
    annual_return: float
    max_drawdown: float
    sharpe_ratio: float
    calmar_ratio: float
    win_rate: float
    profit_loss_ratio: float | None = 0.0
    avg_holding_days: float
    trade_count: int
    total_fees: float
    fee_drag_pct: float
    benchmark_return: float
    excess_return: float
    buy_and_hold_return: float
    ma20_baseline_return: float
    final_equity: float
    sortino_ratio: float = 0.0
    annual_volatility: float = 0.0
    information_ratio: float = 0.0
    alpha: float = 0.0
    beta: float = 0.0
    annual_turnover: float = 0.0  # One-way annualized turnover (0.5 * two-sided notional / avg_equity)
    profit_factor: float | None = None
    max_consecutive_losses: int = 0
    max_drawdown_recovery_days: int = 0
    benchmark_return_type: str = "price_return"  # "price_return" | "total_return"
    price_excess_return: float = 0.0
    estimated_dividend_gap: float = 0.0
    estimated_tr_excess_return: float = 0.0
    total_dividend_tax: float = 0.0
    missed_sell_count: int = 0
    carried_sell_filled_count: int = 0
    carried_sell_expired_count: int = 0
    partial_fill_count: int = 0
    volume_capped_count: int = 0
    delisted_forced_exit_count: int = 0
    long_suspended_position_days: int = 0
    valuation_assumption_note: str = ""


class BacktestResult(BaseModel):
    start_date: str
    end_date: str
    initial_capital: float
    fill_mode: str  # "next_open" | "next_vwap"
    profile_name: str
    scoring_mode: str = "alpha_static_pit"
    metrics: BacktestMetrics
    equity_curve: list[dict[str, Any]] = Field(default_factory=list)
    trades: list[TradeRecord] = Field(default_factory=list)
    in_sample_metrics: BacktestMetrics | None = None
    out_of_sample_metrics: BacktestMetrics | None = None
    regime_breakdown: dict[str, RegimePerformance] = Field(default_factory=dict)
    stress_scenarios: list[StressScenarioPerformance] = Field(default_factory=list)
    risk_attribution: RiskAttributionSummary | None = None
    execution_bias_note: str = ""
    etf_gate: dict[str, Any] | None = None
    etf_summary: dict[str, Any] | None = None
    yearly_returns: dict[str, float] = Field(default_factory=dict)


class FactorMetricRow(BaseModel):
    factor: str
    horizon: int
    mean_rank_ic: float
    ic_std: float
    icir: float
    ic_positive_rate: float
    sample_days: int
    t_stat_nw: float = 0.0
    icir_nw: float = 0.0
    nw_lags: int = 0
    valid_cross_section_days: int = 0
    insufficient_cross_section: bool = False
    neutralized_mean_rank_ic: float | None = None
    neutralized_t_stat_nw: float | None = None
    neutralized_icir_nw: float | None = None


class FactorZooRow(BaseModel):
    factor: str
    source: str
    family: str
    status: str  # "active" | "reserve" | "risk_style"
    horizon: int = 10
    mean_rank_ic: float = 0.0
    t_stat_nw: float = 0.0
    neutralized_mean_rank_ic: float = 0.0
    neutralized_t_stat_nw: float = 0.0
    q5_minus_q1_ann: float = 0.0
    top_k_excess_ann: float = 0.0
    weekly_retention: float = 0.0
    fdr_q_value: float = 1.0
    description: str = ""


class LongOnlyHeadBucket(BaseModel):
    """Long-only head slice (Top 1% / Top 2% / Top-K) net excess vs equal-weight pool (L0)."""

    bucket: str  # "top_1pct" | "top_2pct" | "top_k"
    horizon: int
    avg_count: float = 0.0
    sample_days: int = 0
    pool_ew_gross: float = 0.0
    head_gross: float = 0.0
    head_net: float = 0.0
    excess_gross: float = 0.0
    excess_net: float = 0.0
    excess_ann: float = 0.0
    t_stat_nw: float = 0.0
    excess_win_rate: float = 0.0


class L0GateCheck(BaseModel):
    """Single check item in the L0 Data & Long-Only Head Alpha gate."""

    name: str
    passed: bool
    actual: str
    threshold: str
    detail: str = ""


class L0GateResult(BaseModel):
    """Structured L0 gate evaluation result (Fail-Closed)."""

    passed: bool = False
    tier: str = "FAIL"  # "EXCELLENT" | "PASS" | "FAIL" | "INSUFFICIENT_DATA"
    primary_horizon: int = 10
    head_bucket_used: str = "top_2pct"
    data_audit_checked: bool = False
    data_audit_error_count: int = 0
    checks: list[L0GateCheck] = Field(default_factory=list)
    block_reasons: list[str] = Field(default_factory=list)
    summary: str = ""


class FactorLabResult(BaseModel):
    start_date: str
    end_date: str
    scoring_mode: str
    symbol_count: int
    sample_days: int
    factor_metrics: list[FactorMetricRow] = Field(default_factory=list)
    factor_correlation: dict[str, dict[str, float]] = Field(default_factory=dict)
    quantile_returns: dict[int, dict[str, float]] = Field(default_factory=dict)
    tradable_quantile_returns: dict[int, dict[str, float]] = Field(default_factory=dict)
    factor_quantile_summary: dict[str, dict[int, dict[str, float]]] = Field(default_factory=dict)
    ic_decay: dict[str, dict[int, float]] = Field(default_factory=dict)
    factor_turnover: dict[str, dict[str, float]] = Field(default_factory=dict)
    zoo_metrics: list[FactorZooRow] = Field(default_factory=list)
    barra_exposures: dict[str, float] = Field(default_factory=dict)
    long_only_head: list[LongOnlyHeadBucket] = Field(default_factory=list)
    l0_gate: L0GateResult | None = None
    verdict: str = ""
    notes: list[str] = Field(default_factory=list)


class ExperimentRecord(BaseModel):
    id: int | None = None
    run_at: str = ""
    tag: str = ""
    scoring_mode: str = "alpha_static_pit"
    profile_name: str = "aggressive"
    fill_mode: str = "next_open"
    start_date: str = ""
    end_date: str = ""
    split_type: str = "full"  # "in_sample" | "out_of_sample" | "walk_forward" | "full"
    params: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    dsr: float | None = None
    trial_count: int = 1
    notes: str = ""


class ExecutionGapRow(BaseModel):
    variant: str
    fill_mode: str
    intraday_stop: bool
    total_return: float
    annual_return: float
    sharpe_ratio: float
    max_drawdown: float
    excess_return: float
    trade_count: int
    total_fees: float


class ExecutionGapComparison(BaseModel):
    start_date: str
    end_date: str
    profile_name: str
    scoring_mode: str
    rows: list[ExecutionGapRow] = Field(default_factory=list)
    next_open_vs_next_vwap_return_decay: float = 0.0
    intraday_stop_return_drag: float = 0.0
    excess_survives: bool = False
    summary: str = ""
    next_open_result: BacktestResult | None = Field(default=None, exclude=True)
    next_vwap_result: BacktestResult | None = Field(default=None, exclude=True)


class WalkForwardWindowResult(BaseModel):
    window_index: int
    train_start: str
    train_end: str
    test_start: str
    test_end: str
    trading_days: int
    total_return: float
    annual_return: float
    sharpe_ratio: float
    calmar_ratio: float
    max_drawdown: float
    win_rate: float
    benchmark_return: float
    excess_return: float
    trade_count: int
    dominant_regime: str = ""


class YearlyPerformance(BaseModel):
    year: str
    trading_days: int
    total_return: float
    annual_return: float
    max_drawdown: float
    sharpe_ratio: float
    calmar_ratio: float
    win_rate: float
    benchmark_return: float
    excess_return: float


class BootstrapSharpeStats(BaseModel):
    """Moving Block Bootstrap statistics for stitched OOS Sharpe ratio (L4)."""

    n_obs: int = 0
    block_size: int = 10
    n_bootstrap: int = 1000
    prob_positive: float = 0.0
    ci_low_95: float = 0.0
    ci_high_95: float = 0.0
    mean_sharpe: float = 0.0


class L4GateCheck(BaseModel):
    """Single check item in the L4 Walk-Forward OOS & Statistical Anti-Overfitting gate."""

    name: str
    passed: bool
    actual: str
    threshold: str
    detail: str = ""


class L4GateResult(BaseModel):
    """Structured L4 gate evaluation result (Fail-Closed)."""

    passed: bool = False
    tier: str = "FAIL"  # "EXCELLENT" | "PASS" | "FAIL" | "INSUFFICIENT_DATA"
    window_mode: str = "expanding"
    fill_mode: str = "next_open"
    dsr: float | None = None
    trial_count: int = 1
    oos_to_is_sharpe_ratio: float | None = None
    checks: list[L4GateCheck] = Field(default_factory=list)
    block_reasons: list[str] = Field(default_factory=list)
    summary: str = ""


class WalkForwardResult(BaseModel):
    start_date: str
    end_date: str
    window_mode: str
    train_days: int
    test_days: int
    step_days: int
    fill_mode: str
    intraday_stop: bool = False
    profile_name: str
    scoring_mode: str
    initial_capital: float
    windows: list[WalkForwardWindowResult] = Field(default_factory=list)
    yearly_breakdown: list[YearlyPerformance] = Field(default_factory=list)
    regime_breakdown: dict[str, RegimePerformance] = Field(default_factory=dict)
    stress_scenarios: list[StressScenarioPerformance] = Field(default_factory=list)
    stitched_metrics: BacktestMetrics
    stitched_equity_curve: list[dict[str, Any]] = Field(default_factory=list)
    oos_positive_window_rate: float = 0.0
    oos_median_sharpe: float = 0.0
    oos_median_calmar: float = 0.0
    dsr: float | None = None
    trial_count: int = 1
    bootstrap_sharpe: BootstrapSharpeStats | None = None
    is_sharpe_ratio: float | None = None
    l4_gate: L4GateResult | None = None


class PaperSoakSummary(BaseModel):
    """Aggregated paper-trading soak metrics for L5 release readiness."""

    account: str = "paper"
    start_date: str = ""
    end_date: str = ""
    soak_trading_days: int = 0
    signal_order_count: int = 0
    matched_count: int = 0
    partial_count: int = 0
    missed_count: int = 0
    unplanned_count: int = 0
    fill_rate: float = 0.0
    manual_skip_rate: float = 0.0
    weighted_slippage_bps: float = 0.0
    assumed_slippage_bps: float = 10.0
    slippage_deviation_bps: float = 0.0
    etf_premium_block_count: int = 0
    drawdown_guard_trigger_days: int = 0


class L5GateCheck(BaseModel):
    """Single check item in the L5 Paper Soak & Evidence Pack release gate."""

    name: str
    passed: bool
    actual: str
    threshold: str
    detail: str = ""


class L5GateResult(BaseModel):
    """Structured L5 gate evaluation result (Fail-Closed)."""

    passed: bool = False
    tier: str = "FAIL"  # "EXCELLENT" | "PASS" | "FAIL" | "INSUFFICIENT_DATA"
    candidate_content_hash: str = ""
    dataset_hash: str = ""
    experiment_id: int | None = None
    checks: list[L5GateCheck] = Field(default_factory=list)
    block_reasons: list[str] = Field(default_factory=list)
    summary: str = ""


class ReleaseEvidencePack(BaseModel):
    """Read-only research & paper-soak evidence bundle binding config hash, dataset hash, experiment & L5 gate."""

    generated_at: str = ""
    source: str = "draft"  # "draft" | "release"
    draft_id: str = "default"
    draft_revision: int | None = None
    release_id: int | None = None
    version_tag: str = ""
    content_hash: str = ""
    dataset_hash: str = ""
    code_version: str = ""
    scoring_mode: str = ""
    profile_name: str = ""
    experiment_id: int | None = None
    experiment_tag: str = ""
    experiment_split_type: str = ""
    experiment_dataset_hash: str = ""
    experiment_content_hash: str = ""
    experiment_dsr: float | None = None
    experiment_trial_count: int = 0
    gate_summaries: dict[str, dict[str, Any]] = Field(default_factory=dict)
    paper_soak: PaperSoakSummary
    l5_gate: L5GateResult


class LayeredBacktestLayer(BaseModel):
    """Single layer summary in 3-layer attribution backtest (P2-1)."""

    layer_id: str  # "L1_SIGNAL" | "L2_RISK_OVERLAY" | "L3_EXECUTION_NET"
    label: str
    total_return: float = 0.0
    annual_return: float = 0.0
    max_drawdown: float = 0.0
    sharpe_ratio: float = 0.0
    calmar_ratio: float = 0.0
    excess_return: float = 0.0
    annual_turnover: float = 0.0
    trade_count: int = 0
    total_fees: float = 0.0


class L1L2GateCheck(BaseModel):
    """Single check item in the L1-L2 Layered Attribution & Risk Rule Audit gate."""

    name: str
    passed: bool
    actual: str
    threshold: str
    detail: str = ""


class L1L2GateResult(BaseModel):
    """Structured L1-L2 gate evaluation result (Fail-Closed)."""

    passed: bool = False
    tier: str = "FAIL"  # "EXCELLENT" | "PASS" | "FAIL" | "INSUFFICIENT_DATA"
    fill_mode: str = "next_open"
    checks: list[L1L2GateCheck] = Field(default_factory=list)
    negative_rules: list[str] = Field(default_factory=list)
    block_reasons: list[str] = Field(default_factory=list)
    summary: str = ""


class LayeredBacktestResult(BaseModel):
    """Three-layer attribution backtest comparing Signal -> Risk Overlay -> Execution Net (P2-1)."""

    start_date: str
    end_date: str
    profile_name: str
    scoring_mode: str
    fill_mode: str = "next_open"
    layers: list[LayeredBacktestLayer] = Field(default_factory=list)
    risk_overlay_return_delta: float = 0.0
    risk_overlay_mdd_delta: float = 0.0
    execution_drag_return: float = 0.0
    risk_attribution: RiskAttributionSummary | None = None
    l1_l2_gate: L1L2GateResult | None = None
    summary: str = ""


class SlippageStressPoint(BaseModel):
    """Single multiplier point on the slippage stress curve (L3)."""

    multiplier: float
    total_return: float = 0.0
    annual_return: float = 0.0
    max_drawdown: float = 0.0
    sharpe_ratio: float = 0.0
    calmar_ratio: float = 0.0
    excess_return: float = 0.0
    annual_turnover: float = 0.0
    trade_count: int = 0
    total_fees: float = 0.0


class L3GateCheck(BaseModel):
    """Single check item in the L3 Execution, Cost Stress & Parameter Plateau gate."""

    name: str
    passed: bool
    actual: str
    threshold: str
    detail: str = ""


class L3GateResult(BaseModel):
    """Structured L3 gate evaluation result (Fail-Closed)."""

    passed: bool = False
    tier: str = "FAIL"  # "EXCELLENT" | "PASS" | "FAIL" | "INSUFFICIENT_DATA"
    fill_mode: str = "next_open"
    breakeven_slippage_mult: float | None = None
    checks: list[L3GateCheck] = Field(default_factory=list)
    block_reasons: list[str] = Field(default_factory=list)
    summary: str = ""


class L3RobustnessResult(BaseModel):
    """Unified L3 robustness audit: 4-variant fills, slippage curve, parameter plateau & stress slices."""

    start_date: str
    end_date: str
    profile_name: str
    scoring_mode: str
    fill_mode: str = "next_open"
    execution_gap: ExecutionGapComparison
    slippage_curve: list[SlippageStressPoint] = Field(default_factory=list)
    breakeven_slippage_mult: float | None = None
    sensitivity_rows: list[dict[str, Any]] = Field(default_factory=list)
    stress_scenarios: list[StressScenarioPerformance] = Field(default_factory=list)
    l3_gate: L3GateResult
    summary: str = ""
