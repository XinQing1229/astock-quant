from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from astock_quant.models.market import (
    AssetType,
    CorporateAction,
    OrderSide,
    RegimeStatus,
    SignalAction,
)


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
