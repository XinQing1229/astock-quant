from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class AssetType(str, Enum):
    STOCK = "STOCK"
    ETF = "ETF"
    INDEX = "INDEX"


class MarketRegime(str, Enum):
    BULL = "BULL"
    NEUTRAL = "NEUTRAL"
    BEAR = "BEAR"
    CRASH = "CRASH"


class SignalAction(str, Enum):
    BUY = "BUY"
    HOLD = "HOLD"
    SELL = "SELL"
    WAIT = "WAIT"


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class WatchlistItem(BaseModel):
    code: str
    name: str
    asset_type: AssetType
    limit_pct: float = 0.10
    use_market_regime: bool = True
    enabled: bool = True
    notes: str = ""
    benchmark_code: str = ""
    protected_holding: bool = False


class CorporateAction(BaseModel):
    code: str
    ex_date: str
    cash_dividend_per_share: float = 0.0
    bonus_shares_ratio: float = 0.0
    source: str = "inferred"  # "inferred" | "provider" | "manual"
    note: str = ""


class DailyBar(BaseModel):
    """Unified daily bar.

    Unit conventions:
    - raw_*: unadjusted real market prices (RMB) for execution, 100-share sizing, limit-up/down checks.
    - adj_*: back-adjusted (hfq) continuous prices (RMB) for indicators, scoring, ATR, returns.
    - adj_factor: adj_close / raw_close (always positive).
    - volume: trading volume in lots (手, 1 lot = 100 shares) consistently across all providers.
    - amount: trading turnover in RMB (元).
    """

    code: str
    trade_date: str
    raw_open: float
    raw_high: float
    raw_low: float
    raw_close: float
    adj_open: float
    adj_high: float
    adj_low: float
    adj_close: float
    adj_factor: float = 1.0
    volume: float = 0.0
    amount: float = 0.0
    turnover_rate: float | None = None
    is_suspended: bool = False
    source: str = ""


class InstrumentMeta(BaseModel):
    """Static and semi-static instrument metadata persisted in `instruments`."""

    code: str
    name: str = ""
    asset_type: AssetType
    exchange: str = ""
    board: str = "MAIN"
    limit_pct: float = 0.10
    price_tick: float = 0.01
    is_st: bool = False
    list_date: str = ""
    delist_date: str = ""
    industry: str = ""
    benchmark_code: str = ""
    float_mv: float = 0.0
    fundamental_risk: bool = False
    fundamental_risk_reason: str = ""
    updated_at: str = ""


class SecurityStatusRecord(BaseModel):
    """Point-in-Time security status interval (ST / DELISTED / SUSPENDED)."""

    code: str
    status_type: str  # "ST" | "DELISTED" | "SUSPENDED"
    effective_from: str
    effective_to: str = "9999-12-31"
    detail: str = ""
    source: str = "system"
    updated_at: str = ""


class RestrictedUnlockEvent(BaseModel):
    """Upcoming or historical restricted share unlock event (限售股解禁)."""

    code: str
    unlock_date: str
    unlock_shares: float = 0.0
    unlock_ratio_float: float = 0.0  # ratio of tradable/float shares (e.g. 0.08 = 8%)
    unlock_ratio_total: float = 0.0  # ratio of total shares
    unlock_value: float = 0.0  # estimated unlock market value (RMB)
    share_type: str = ""
    source: str = "akshare_em"
    updated_at: str = ""


class EarningsForecastEvent(BaseModel):
    """Point-in-Time earnings forecast / pre-announcement event (业绩预告)."""

    code: str
    report_date: str
    announce_date: str
    forecast_type: str = ""  # 首亏 / 续亏 / 预减 / 略减 / 预增 / 扭亏 等
    change_min_pct: float | None = None  # decimal, e.g. -0.60 = -60%
    change_max_pct: float | None = None
    summary: str = ""
    source: str = "akshare_em"
    updated_at: str = ""


class UniverseSnapshotRow(BaseModel):
    """Point-in-Time universe membership & risk metadata snapshot row."""

    as_of_date: str
    universe_name: str
    code: str
    float_mv: float = 0.0
    float_mv_status: str = "ok"  # "ok" | "data_missing"
    is_st: bool = False
    fundamental_risk: bool = False
    industry: str = ""
    updated_at: str = ""


class SyncState(BaseModel):
    """Per-symbol incremental sync state persisted in `sync_state`."""

    code: str
    asset_type: AssetType
    last_source: str = ""
    earliest_trade_date: str = ""
    last_trade_date: str = ""
    bar_count: int = 0
    status: str = "ok"
    last_error: str = ""
    last_synced_at: str = ""
    ca_checked_date: str = ""


class IntradaySnapshot(BaseModel):
    """Pre-close / intraday realtime snapshot persisted in `intraday_snapshots`."""

    code: str
    trade_date: str
    quote_time: str
    price: float
    open: float
    high: float
    low: float
    prev_close: float
    volume: float
    amount: float
    volume_scale: float = 1.0
    iopv: float | None = None
    premium_rate: float | None = None
    source: str = ""
    created_at: str = ""


class DataQualityIssue(BaseModel):
    """Single data quality finding from ingestion validation or database audit."""

    severity: str  # "ERROR" | "WARN" | "INFO"
    code: str = ""
    category: str
    message: str
    count: int = 0


class DataQualityReport(BaseModel):
    """Aggregated storage & market data quality audit report."""

    checked_at: str
    schema_version: int
    total_symbols: int
    total_bars: int
    latest_trade_date: str = ""
    null_turnover_count: int = 0
    zero_amount_count: int = 0
    bad_ohlc_count: int = 0
    suspended_count: int = 0
    corporate_actions_count: int = 0
    calendar_days_count: int = 0
    issues: list[DataQualityIssue] = Field(default_factory=list)


class RealtimeQuote(BaseModel):
    """Live snapshot quote returned by intraday providers."""

    code: str
    name: str
    trade_date: str
    quote_time: str
    price: float
    open: float
    high: float
    low: float
    prev_close: float
    volume: float  # lots (手)
    amount: float  # RMB (元)
    limit_up: float
    limit_down: float
    is_suspended: bool = False
    source: str = ""
    iopv: float | None = None
    premium_rate: float | None = None
    bid1_price: float | None = None
    bid1_vol: float | None = None  # lots (手)
    ask1_price: float | None = None
    ask1_vol: float | None = None  # lots (手)
    bids: list[tuple[float, float]] = Field(default_factory=list)
    asks: list[tuple[float, float]] = Field(default_factory=list)
    spread_bps: float | None = None
    is_limit_up_sealed: bool = False
    is_limit_down_sealed: bool = False
    fetch_ts: str = ""  # Local batch completion ISO timestamp (provider quote_time preserved separately)


class RegimeStatus(BaseModel):
    trade_date: str
    benchmark_code: str
    regime: MarketRegime
    close: float
    ma20: float
    ma60: float
    ret_10d: float
    ret_20d: float
    max_total_exposure: float
    buy_threshold: float
    summary: str
    breadth_ma20: float | None = None
    breadth_ma60: float | None = None
    continuous_score: float | None = None
    is_rebalance_day: bool = True


class FactorBreakdown(BaseModel):
    total_score: float
    component_scores: dict[str, float] = Field(default_factory=dict)
    component_labels: dict[str, str] = Field(default_factory=dict)
    raw_signal: float = 0.0
    reasons: list[str] = Field(default_factory=list)
    metrics: dict[str, float] = Field(default_factory=dict)
    family_weights: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _fold_legacy_component_scores(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        comps = dict(out.get("component_scores") or {})
        legacy_map = (
            ("trend_quality_score", "trend_quality"),
            ("tail_stability_score", "tail_stability"),
            ("volume_price_score", "volume_price_alpha"),
            ("pullback_score", "pullback_control"),
        )
        for old_key, comp_key in legacy_map:
            if old_key in out:
                val = out.pop(old_key)
                if val is not None and comp_key not in comps:
                    comps[comp_key] = float(val)
        out["component_scores"] = comps
        return out

    @property
    def trend_quality_score(self) -> float:
        return float(self.component_scores.get("trend_quality", 50.0))

    @property
    def tail_stability_score(self) -> float:
        return float(self.component_scores.get("tail_stability", 50.0))

    @property
    def volume_price_score(self) -> float:
        if "volume_price_alpha" in self.component_scores:
            return float(self.component_scores["volume_price_alpha"])
        return float(self.component_scores.get("volume_price", 50.0))

    @property
    def pullback_score(self) -> float:
        if "pullback_control" in self.component_scores:
            return float(self.component_scores["pullback_control"])
        return float(self.component_scores.get("pullback", 50.0))


class RiskEvaluation(BaseModel):
    hard_stop_triggered: bool = False
    trailing_stop_triggered: bool = False
    time_stop_triggered: bool = False
    trailing_activated: bool = False
    pending_ex_adjusted: bool = False
    pretrade_blocked: bool = False
    hard_stop_price: float | None = None
    trailing_stop_price: float | None = None
    can_buy_today: bool = True
    can_sell_today: bool = True
    block_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class SignalResult(BaseModel):
    code: str
    name: str
    asset_type: AssetType
    trade_date: str
    mode: str  # "review" | "preclose"
    price: float
    prev_close: float
    change_pct: float
    action: SignalAction
    score: float
    breakdown: FactorBreakdown
    risk: RiskEvaluation
    atr_raw: float
    use_market_regime: bool = True
    benchmark_code: str = ""
    scoring_mode: str = "alpha_static_pit"
    etf_premium_rate: float | None = None
    next_buy_trigger_price: float | None = None
    next_sell_trigger_price: float | None = None
    is_intraday_preview: bool = False
    volume_scale_factor: float = 1.0


class Position(BaseModel):
    account: str
    code: str
    name: str
    asset_type: AssetType
    total_shares: int
    available_shares: int
    avg_cost: float
    entry_date: str
    entry_atr: float = 0.0
    peak_price: float = 0.0
    trailing_activated: bool = False
    last_trade_date: str = ""
    last_price: float = 0.0
    market_value: float = 0.0
    unrealized_pnl: float = 0.0
    unrealized_pnl_pct: float = 0.0


class FeeBreakdown(BaseModel):
    commission: float
    stamp_duty: float
    transfer_fee: float
    total_fee: float


class TradeRecord(BaseModel):
    id: int | None = None
    account: str
    trade_date: str
    code: str
    name: str
    asset_type: AssetType
    side: OrderSide
    shares: int
    price: float
    gross_amount: float
    commission: float
    stamp_duty: float
    transfer_fee: float
    total_fee: float
    net_cash_flow: float
    note: str = ""
    created_at: str = ""
    idempotency_key: str | None = None
    release_id: int | None = None


class AccountMeta(BaseModel):
    account: str
    label: str
    account_type: str = "paper"
    strategy_key: str | None = None  # None = follow global active_strategy_key
    release_id: int | None = None  # None = follow strategy's active release
    profile_name: str | None = None  # None = follow strategy's default active_profile
    auto_fill_mode: str = "manual"  # "manual" | "preclose_ref" | "review_close"
    status: str = "active"  # "active" | "archived"
    initial_capital: float = 100000.0
    cash: float = 100000.0
    total_shares: float = 100000.0
    resolved_strategy_key: str = ""
    resolved_release_id: int | None = None
    resolved_version_tag: str = ""
    created_at: str = ""
    updated_at: str = ""


class PaperAccountComparisonRow(BaseModel):
    account: str
    label: str
    account_type: str = "paper"
    strategy_key: str = ""
    version_tag: str = ""
    profile_name: str = ""
    auto_fill_mode: str = "manual"
    status: str = "active"
    initial_capital: float = 0.0
    total_equity: float = 0.0
    unit_nav: float = 1.0
    total_pnl: float = 0.0
    total_pnl_pct: float = 0.0
    max_drawdown: float = 0.0
    position_ratio: float = 0.0
    position_count: int = 0
    trade_count: int = 0
    soak_days: int = 0
    latest_nav_date: str = ""


class AccountSummary(BaseModel):
    account: str
    label: str
    initial_capital: float
    cash: float
    market_value: float
    total_equity: float
    total_pnl: float
    total_pnl_pct: float
    position_ratio: float
    total_shares: float = 0.0
    unit_nav: float = 1.0
    net_cash_flow: float = 0.0
    account_type: str = "paper"
    strategy_key: str | None = None
    release_id: int | None = None
    profile_name: str | None = None
    auto_fill_mode: str = "manual"
    status: str = "active"
    positions: list[Position] = Field(default_factory=list)


class OrderPlan(BaseModel):
    code: str
    name: str
    asset_type: AssetType
    action: SignalAction
    side: OrderSide | None = None
    score: float
    current_shares: int
    available_shares: int
    target_shares: int
    delta_shares: int
    ref_price: float
    est_gross_amount: float
    est_fee: float
    est_net_cash: float
    current_weight: float
    target_weight: float
    executable: bool
    reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    hard_stop_price: float | None = None
    trailing_stop_price: float | None = None
    next_buy_trigger_price: float | None = None
    next_sell_trigger_price: float | None = None
    suggested_limit_price: float | None = None
    bid1_price: float | None = None
    ask1_price: float | None = None
    spread_bps: float | None = None
    limit_price_note: str = ""


class DrawdownGuardState(BaseModel):
    active_level: str = "NORMAL"  # "NORMAL" | "DOWNGRADED" | "HALTED"
    peak_equity: float = 0.0
    current_equity: float = 0.0
    current_drawdown: float = 0.0
    peak_unit_nav: float = 1.0
    current_unit_nav: float = 1.0
    probation_anchor_drawdown: float | None = None
    base_profile: str = ""
    effective_profile: str = ""
    halt_new_buys: bool = False
    cooldown_remaining: int = 0
    message: str = ""


class CashFlowRecord(BaseModel):
    id: int | None = None
    account: str
    flow_date: str
    amount: float
    shares_delta: float = 0.0
    unit_nav: float = 1.0
    note: str = ""
    created_at: str = ""


class StopLossCooldown(BaseModel):
    account: str
    code: str
    trigger_date: str
    cooldown_until: str
    reason: str = ""
    created_at: str = ""


class PortfolioRiskSnapshot(BaseModel):
    as_of_date: str = ""
    position_count: int = 0
    hhi: float = 0.0
    effective_n: float = 0.0
    top1_weight: float = 0.0
    top3_weight: float = 0.0
    style_exposure: dict[str, float] = Field(default_factory=dict)
    industry_exposure: dict[str, float] = Field(default_factory=dict)
    expected_annual_vol: float = 0.0
    target_annual_vol: float = 0.0
    vol_scale_factor: float = 1.0
    var_95_1d_pct: float = 0.0
    var_95_1d_amount: float = 0.0
    cvar_95_1d_pct: float = 0.0
    cvar_95_1d_amount: float = 0.0
    stress_bench_drop_5pct_pnl_pct: float = 0.0
    stress_bench_drop_5pct_amount: float = 0.0
    warnings: list[str] = Field(default_factory=list)


class ConditionalOrderSpec(BaseModel):
    code: str
    name: str
    asset_type: AssetType
    order_kind: str  # "HARD_STOP" | "TRAILING_STOP" | "WATCH_BUY"
    side: OrderSide
    trigger_price: float
    limit_price: float
    shares: int
    current_price: float = 0.0
    distance_pct: float = 0.0
    valid_until: str = ""
    reason: str = ""


class RiskEventRecord(BaseModel):
    trade_date: str
    code: str
    rule_name: str
    action_taken: str  # "BLOCK_BUY" | "FORCE_SELL" | "TRIM" | "DELEVERAGE" | "HALT" | "VOL_SCALE"
    ref_price: float = 0.0
    notional_amount: float = 0.0
    detail: str = ""


class RiskRuleAttribution(BaseModel):
    rule_name: str
    trigger_count: int = 0
    total_notional: float = 0.0
    evaluated_count: int = 0
    avoided_loss_amount: float = 0.0
    missed_gain_amount: float = 0.0
    net_value_added: float = 0.0
    win_rate: float = 0.0


class RiskAttributionSummary(BaseModel):
    horizon_days: int = 10
    total_events: int = 0
    total_avoided_loss: float = 0.0
    total_missed_gain: float = 0.0
    net_value_added: float = 0.0
    rules: list[RiskRuleAttribution] = Field(default_factory=list)


class DecisionReport(BaseModel):
    account: str
    mode: str
    profile_name: str = ""
    release_id: int | None = None
    version_tag: str = ""
    content_hash: str = ""
    state_fingerprint: str = ""
    as_of_date: str
    generated_at: str
    is_intraday_preview: bool
    regime: RegimeStatus
    style_regimes: dict[str, RegimeStatus] = Field(default_factory=dict)
    drawdown_guard: DrawdownGuardState | None = None
    pending_corporate_actions: list[CorporateAction] = Field(default_factory=list)
    summary: AccountSummary
    signals: list[SignalResult]
    orders: list[OrderPlan]
    portfolio_risk: PortfolioRiskSnapshot | None = None
    conditional_orders: list[ConditionalOrderSpec] = Field(default_factory=list)
    active_cooldowns: list[StopLossCooldown] = Field(default_factory=list)
    review_delta: ReviewDeltaSummary | None = None
    daily_pnl: DailyPnlBreakdown | None = None
    is_rebalance_day: bool = True
    filter_funnel: dict[str, int] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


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


class HistoryFreshnessResult(BaseModel):
    target_date: str
    prev_trade_date: str | None = None
    stale_before: dict[str, str] = Field(default_factory=dict)
    repaired_codes: list[str] = Field(default_factory=list)
    remaining_stale: dict[str, str] = Field(default_factory=dict)
    calendar_warnings: list[str] = Field(default_factory=list)
    sync_errors: dict[str, str] = Field(default_factory=dict)


class DailyWorkflowResult(BaseModel):
    slot: str
    run_date: str
    status: str  # "completed" | "skipped_non_trading_day" | "skipped_already_run" | "failed"
    is_trading_day: bool
    calendar_refreshed: bool = False
    sync_counts: dict[str, int] = Field(default_factory=dict)
    sync_errors: dict[str, str] = Field(default_factory=dict)
    accounts: list[str] = Field(default_factory=list)
    reports: dict[str, DecisionReport] = Field(default_factory=dict)
    notified: bool = False
    notify_message: str = ""
    has_actionable_orders: bool = False
    warnings: list[str] = Field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""


class UniverseSyncResult(BaseModel):
    presets: list[str] = Field(default_factory=list)
    total_imported: int = 0
    added_count: int = 0
    updated_count: int = 0
    deactivated_count: int = 0
    protected_held_codes: list[str] = Field(default_factory=list)
    industry_filled_count: int = 0
    warnings: list[str] = Field(default_factory=list)


class SignalDeltaItem(BaseModel):
    code: str
    name: str
    prev_score: float | None = None
    curr_score: float
    delta_score: float = 0.0
    prev_rank: int | None = None
    curr_rank: int = 0
    delta_rank: int = 0
    prev_action: str = ""
    curr_action: str = ""
    action_changed: bool = False
    is_held: bool = False
    is_new_top_candidate: bool = False
    hard_stop_cushion_pct: float | None = None
    trailing_stop_cushion_pct: float | None = None
    prev_hard_stop_cushion_pct: float | None = None


class TriggerReviewItem(BaseModel):
    code: str
    name: str
    prev_buy_trigger_price: float | None = None
    prev_sell_trigger_price: float | None = None
    today_high: float = 0.0
    today_low: float = 0.0
    today_close: float = 0.0
    buy_triggered: bool = False
    sell_triggered: bool = False
    status_note: str = ""


class ReviewDeltaSummary(BaseModel):
    prev_report_date: str = ""
    curr_report_date: str = ""
    new_top_candidates: list[SignalDeltaItem] = Field(default_factory=list)
    action_transitions: list[SignalDeltaItem] = Field(default_factory=list)
    holding_deltas: list[SignalDeltaItem] = Field(default_factory=list)
    top_rank_gainers: list[SignalDeltaItem] = Field(default_factory=list)
    trigger_reviews: list[TriggerReviewItem] = Field(default_factory=list)


class PositionDailyPnl(BaseModel):
    code: str
    name: str
    asset_type: AssetType
    prev_shares: int = 0
    curr_shares: int = 0
    prev_close: float = 0.0
    curr_close: float = 0.0
    holding_pnl: float = 0.0
    intraday_trade_pnl: float = 0.0
    fees: float = 0.0
    net_pnl: float = 0.0
    contribution_bps: float = 0.0
    daily_return: float = 0.0


class DailyPnlBreakdown(BaseModel):
    trade_date: str
    prev_date: str = ""
    prev_equity: float = 0.0
    curr_equity: float = 0.0
    cash_flow_today: float = 0.0
    dividend_cash_today: float = 0.0
    total_daily_pnl: float = 0.0
    total_daily_return: float = 0.0
    benchmark_code: str = ""
    benchmark_return: float = 0.0
    excess_vs_benchmark: float = 0.0
    style_excess_return: float | None = None
    total_fees_today: float = 0.0
    residual_pnl: float = 0.0
    positions: list[PositionDailyPnl] = Field(default_factory=list)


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


# ---------- P0: Release Governance, Async Jobs & Front DTOs ----------


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobLockClass(str, Enum):
    CPU_READONLY = "CPU_READONLY"
    DATA_WRITE = "DATA_WRITE"
    MAINTENANCE_EXCLUSIVE = "MAINTENANCE_EXCLUSIVE"


class StrategyLineSummary(BaseModel):
    strategy_key: str
    label: str = ""
    is_active_strategy: bool = False
    active_release_id: int | None = None
    active_version_tag: str = ""
    active_content_hash: str = ""
    draft_id: str = ""
    draft_revision: int = 1
    draft_changes_count: int = 0
    release_count: int = 0
    universe_count: int = 0
    updated_at: str = ""


class ReleaseMeta(BaseModel):
    release_id: int
    strategy_key: str = "alpha_static_pit"
    version_tag: str
    parent_release_id: int | None = None
    content_hash: str
    note: str = ""
    created_at: str = ""
    is_active: bool = False
    is_global_active: bool = False
    universe_count: int = 0


class ConfigRelease(BaseModel):
    release_id: int
    strategy_key: str = "alpha_static_pit"
    version_tag: str
    parent_release_id: int | None = None
    content_hash: str
    strategy_json: dict[str, Any] = Field(default_factory=dict)
    profiles_json: dict[str, Any] = Field(default_factory=dict)
    universe_spec_json: dict[str, Any] = Field(default_factory=dict)
    resolved_universe_json: list[dict[str, Any]] = Field(default_factory=list)
    note: str = ""
    created_at: str = ""


class ReleaseAuditEntry(BaseModel):
    audit_id: int | None = None
    strategy_key: str = ""
    action: str  # "publish" | "rollback" | "switch_strategy"
    from_release_id: int | None = None
    to_release_id: int
    note: str = ""
    created_at: str = ""


class ConfigDraft(BaseModel):
    draft_id: str = "default"
    strategy_key: str = "alpha_static_pit"
    base_release_id: int
    revision: int = 1
    strategy_json: dict[str, Any] = Field(default_factory=dict)
    profiles_json: dict[str, Any] = Field(default_factory=dict)
    universe_spec_json: dict[str, Any] = Field(default_factory=dict)
    resolved_universe_json: list[dict[str, Any]] = Field(default_factory=list)
    updated_at: str = ""


class DraftDiffItem(BaseModel):
    section: str  # "strategy" | "profiles" | "universe_spec" | "resolved_universe"
    path: str
    change_type: str  # "added" | "removed" | "modified"
    old_value: Any = None
    new_value: Any = None


class AsyncJobRecord(BaseModel):
    job_id: str
    job_type: str
    lock_class: JobLockClass = JobLockClass.CPU_READONLY
    dedupe_key: str | None = None
    status: JobStatus = JobStatus.QUEUED
    payload: dict[str, Any] = Field(default_factory=dict)
    progress_pct: int = 0
    stage: str = ""
    result_ref: dict[str, Any] | None = None
    error_message: str = ""
    worker_pid: int | None = None
    heartbeat_at: str | None = None
    not_before: str | None = None
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None


class OrderConfirmationRecord(BaseModel):
    account: str
    trade_date: str
    release_id: int
    code: str
    side: OrderSide
    suggested_shares: int
    confirmed_shares: int = 0
    remaining_shares: int = 0
    status: str = "pending"  # "pending" | "partial" | "filled" | "skipped" | "superseded"
    trade_ids: list[int] = Field(default_factory=list)
    updated_at: str = ""


class SyncRunReport(BaseModel):
    total: int = 0
    succeeded: int = 0
    failed: int = 0
    retried_succeeded: int = 0
    counts: dict[str, int] = Field(default_factory=dict)
    errors: dict[str, str] = Field(default_factory=dict)
    source_health: dict[str, int] = Field(default_factory=dict)
    reconcile_summary: dict[str, Any] = Field(default_factory=dict)
    elapsed_sec: float = 0.0
    yielded_for_window: bool = False
    remaining_codes: list[str] = Field(default_factory=list)
    batches_completed: int = 0


class ConfirmOrderEntry(BaseModel):
    code: str
    side: OrderSide
    shares: int = Field(gt=0)
    price: float = Field(gt=0.0)
    note: str = ""
    name: str = ""
    asset_type: AssetType | None = None
    entry_atr: float = 0.0
    custom_fee: float | None = None
    idempotency_key: str | None = None


class ConfirmTradesRequest(BaseModel):
    account: str
    trade_date: str
    expected_active_release_id: int
    submission_batch_uuid: str
    entries: list[ConfirmOrderEntry] = Field(default_factory=list)


class ConfirmTradesResponse(BaseModel):
    account: str
    trade_date: str
    release_id: int | None = None
    trades: list[TradeRecord] = Field(default_factory=list)
    confirmations: list[OrderConfirmationRecord] = Field(default_factory=list)
    idempotent_reused_count: int = 0


class SkipOrderRequest(BaseModel):
    account: str
    trade_date: str
    expected_active_release_id: int
    idempotency_key: str
    code: str
    side: OrderSide
    reason: str = ""


class FrontSymbolSearchItemDTO(BaseModel):
    code: str
    name: str
    asset_type: AssetType
    industry: str = ""
    in_watchlist: bool = False
    is_held: bool = False
    score: float | None = None
    action: SignalAction | None = None
    price: float | None = None
    change_pct: float | None = None
    suggested_limit_price: float | None = None
    rank: int | None = None


class FrontSymbolDetailDTO(BaseModel):
    code: str
    name: str
    asset_type: AssetType
    action: SignalAction
    score: float
    price: float
    change_pct: float
    as_of_date: str = ""
    industry: str = ""
    in_watchlist: bool = False
    rank: int | None = None
    universe_size: int = 0
    protected_holding: bool = False
    suggested_limit_price: float | None = None
    buy_limit_price: float | None = None
    sell_limit_price: float | None = None
    limit_price_note: str = ""
    bid1_price: float | None = None
    ask1_price: float | None = None
    spread_bps: float | None = None
    position_shares: int = 0
    available_shares: int = 0
    avg_cost: float | None = None
    unrealized_pnl_pct: float | None = None
    order_side: OrderSide | None = None
    suggested_shares: int = 0
    target_weight: float | None = None
    hard_stop_price: float | None = None
    trailing_stop_price: float | None = None
    next_buy_trigger_price: float | None = None
    next_sell_trigger_price: float | None = None
    component_scores: dict[str, float] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)
    block_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class FrontDecisionDTO(BaseModel):
    account: str
    account_type: str = "paper"
    account_label: str = ""
    auto_fill_mode: str = "manual"
    mode: str
    strategy_key: str = ""
    profile_name: str = ""
    release_id: int | None = None
    version_tag: str = ""
    content_hash: str = ""
    has_newer_release: bool = False
    start_date: str = ""
    as_of_date: str = ""
    generated_at: str = ""
    age_seconds: int = 0
    is_intraday_preview: bool = False
    needs_refresh: bool = False
    refresh_reason: str | None = None
    account_summary: dict[str, Any] = Field(default_factory=dict)
    market_regime: dict[str, Any] = Field(default_factory=dict)
    dd_guard: dict[str, Any] | None = None
    pending_corporate_actions: list[CorporateAction] = Field(default_factory=list)
    actionable_orders: list[dict[str, Any]] = Field(default_factory=list)
    holdings: list[dict[str, Any]] = Field(default_factory=list)
    top_candidates: list[dict[str, Any]] = Field(default_factory=list)
    etf_pool_overview: dict[str, Any] | None = None
    review_delta: dict[str, Any] | None = None
    daily_pnl_breakdown: dict[str, Any] | None = None
    conditional_orders: list[ConditionalOrderSpec] = Field(default_factory=list)
    catchup_summary: dict[str, Any] | None = None


class ExecutionShortfallItem(BaseModel):
    """Single signal-vs-fill comparison item for Implementation Shortfall tracking (P0-3)."""

    trade_date: str
    code: str
    name: str = ""
    side: OrderSide
    suggested_shares: int = 0
    filled_shares: int = 0
    ref_price: float = 0.0
    avg_fill_price: float = 0.0
    slippage_bps: float = 0.0  # positive = adverse execution cost vs ref_price
    explicit_fee: float = 0.0
    total_cost_bps: float = 0.0
    status: str = "matched"  # "matched" | "partial" | "missed" | "unplanned"
    note: str = ""


class ExecutionShortfallReport(BaseModel):
    """Aggregated shadow-signal vs actual-trade Implementation Shortfall report (P0-3)."""

    account: str
    start_date: str
    end_date: str
    signal_order_count: int = 0
    matched_count: int = 0
    partial_count: int = 0
    missed_count: int = 0
    unplanned_count: int = 0
    fill_rate: float = 0.0
    total_filled_notional: float = 0.0
    total_explicit_fees: float = 0.0
    weighted_slippage_bps: float = 0.0
    weighted_total_cost_bps: float = 0.0
    items: list[ExecutionShortfallItem] = Field(default_factory=list)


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


class BrokerImportResult(BaseModel):
    """Result of importing trades from a Chinese broker CSV statement (P2-2)."""

    account: str
    csv_path: str
    total_rows: int = 0
    imported_count: int = 0
    skipped_duplicate_count: int = 0
    skipped_invalid_count: int = 0
    dry_run: bool = False
    errors: list[str] = Field(default_factory=list)


# ---------- Strategy Evaluation System (Phase 1 & Phase 2) ----------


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


class SignalInsight(BaseModel):
    """Standardized cross-strategy signal contract (inspired by QuantConnect Lean Insight)."""

    code: str
    as_of_date: str
    source_engine: str  # "alpha_static_pit" | "alpha_ml" | "etf_core" | "etf_satellite"
    direction: Literal[1, 0, -1]
    score: float
    horizon_days: int = 10
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class SystemHealthLevel(str, Enum):
    """Unified 3-state operational health model (inspired by NautilusTrader ComponentState)."""

    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    FAULTED = "FAULTED"


class HealthIssue(BaseModel):
    component: str
    severity: SystemHealthLevel
    code: str
    message: str


class SystemHealthReport(BaseModel):
    level: SystemHealthLevel = SystemHealthLevel.HEALTHY
    run_date: str = ""
    can_generate_decision: bool = True
    can_auto_execute: bool = True
    issues: list[HealthIssue] = Field(default_factory=list)
    summary: str = ""
