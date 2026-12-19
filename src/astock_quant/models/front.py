from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from astock_quant.models.market import (
    AssetType,
    CorporateAction,
    OrderSide,
    SignalAction,
)
from astock_quant.models.releases import OrderConfirmationRecord
from astock_quant.models.trading import ConditionalOrderSpec, TradeRecord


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


class EtfPoolOverviewItemDTO(BaseModel):
    code: str
    name: str
    engine_type: Literal["core", "satellite"]
    status: Literal["buy", "sell", "hold", "watch", "warn", "muted"]
    status_label: str
    target_weight_pct: float | None = None
    sat_zscore: float | None = None
    premium_rate: float | None = None
    price: float
    change_pct: float
    reason: str


class EtfPoolOverviewDTO(BaseModel):
    total_count: int = 0
    core: list[EtfPoolOverviewItemDTO] = Field(default_factory=list)
    satellite: list[EtfPoolOverviewItemDTO] = Field(default_factory=list)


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
    etf_pool_overview: EtfPoolOverviewDTO | None = None
    review_delta: dict[str, Any] | None = None
    daily_pnl_breakdown: dict[str, Any] | None = None
    conditional_orders: list[ConditionalOrderSpec] = Field(default_factory=list)
    catchup_summary: dict[str, Any] | None = None
