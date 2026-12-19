from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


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
