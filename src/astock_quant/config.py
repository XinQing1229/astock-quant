from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Callable, Literal

import yaml
from pydantic import BaseModel, Field, field_validator


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "default.yaml"
USER_CONFIG_PATH = PROJECT_ROOT / "config" / "user.yaml"
_PROD_USER_CONFIG_PATH = PROJECT_ROOT / "config" / "user.yaml"
LOCAL_CONFIG_PATH = PROJECT_ROOT / "config" / "local.yaml"

logger = logging.getLogger(__name__)

# Runtime hook registered by strategy.bootstrap to eliminate config <-> strategy circular import (R1-3).
_MODEL_OVERRIDES_PROVIDER: Callable[[str], dict[str, Any]] | None = None


def register_model_default_overrides_provider(
    provider: Callable[[str], dict[str, Any]] | None,
) -> None:
    """Register callback resolving per-model default_overrides without importing strategy from config."""
    global _MODEL_OVERRIDES_PROVIDER
    _MODEL_OVERRIDES_PROVIDER = provider


class DatabaseConfig(BaseModel):
    path: str = "data/quant.db"
    busy_timeout_ms: int = Field(default=15000, ge=100, le=300_000)
    synchronous: Literal["OFF", "NORMAL", "FULL", "EXTRA"] = "NORMAL"
    auto_backup_enabled: bool = True
    backup_dir: str = "data/backups"
    backup_keep_count: int = Field(default=7, ge=1, le=365)

    @field_validator("synchronous", mode="before")
    @classmethod
    def _normalize_sync(cls, v: Any) -> str:
        return str(v or "NORMAL").strip().upper()


class MarketConfig(BaseModel):
    benchmark_code: str = "SH000300"
    style_benchmarks: dict[str, str] = Field(
        default_factory=lambda: {
            "main": "SH000300",
            "growth": "SZ399006",
            "small": "SH000852",
        }
    )
    history_start_date: str = "2015-01-01"
    request_timeout_sec: float = Field(default=10.0, gt=0.0, le=120.0)
    request_delay_sec: float = Field(default=0.25, ge=0.0, le=30.0)
    history_provider_order: list[str] = Field(
        default_factory=lambda: ["hithink", "tencent", "akshare", "baostock"]
    )
    realtime_provider_order: list[str] = Field(
        default_factory=lambda: ["tencent", "sina", "hithink"]
    )
    hithink_base_url: str = "https://fuyao.aicubes.cn"
    hithink_api_key: str = ""
    hithink_dump_cache_dir: str = "data/cache/hithink"
    hithink_dump_cache_ttl_sec: int = Field(default=14400, ge=60, le=86400)
    source_stickiness: bool = True
    cooldown_ttl_sec: int = Field(default=600, ge=0, le=86400)
    sync_max_workers: int = Field(default=8, ge=1, le=32)
    validate_on_ingest: bool = True
    fetch_provider_corporate_actions: bool = False
    provider_corporate_actions_mode: Literal["off", "on_demand", "always"] = "on_demand"
    record_intraday_snapshots: bool = True
    reconcile_max_pool_symbols: int | None = Field(default=None, ge=0)
    enable_daily_etf_orthogonal_sync: bool = True


class StrategyWeights(BaseModel):
    trend_quality: float = Field(default=0.20, ge=0.0)
    tail_stability: float = Field(default=0.30, ge=0.0)
    volume_price_alpha: float = Field(default=0.35, ge=0.0)
    pullback_control: float = Field(default=0.15, ge=0.0)
    fundamental_quality: float = Field(default=0.0, ge=0.0)


def _default_active_factors() -> dict[str, list[str]]:
    return {
        "trend_quality": ["sharpe_60d", "trend_er60"],
        "tail_stability": ["neg_skew_60d", "qlib_neg_wvma60"],
        "volume_price_alpha": ["wq012_s20", "qlib_neg_cord20", "gtja_neg_hl_vol20"],
        "pullback_control": ["gtja_neg_tp_ma20", "rev_10d", "wq_tp_bias20"],
    }


class UniverseConfig(BaseModel):
    preset: str = "csi800_liq1000"
    exclude_beijing_exchange: bool = True
    liquidity_bottom_pct: float = Field(default=0.20, ge=0.0, lt=1.0)
    min_avg_daily_amount: float = Field(default=50_000_000.0, ge=0.0)
    enable_fundamental_filter: bool = True
    use_float_mv_neutralize: bool = False  # D0-5: unify live & backtest on log(ADV20) until PIT float_mv exists
    defensive_etfs_only: bool = True


class StrategyConfig(BaseModel):
    active_profile: str = "aggressive"
    scoring_mode: str = "alpha_static_pit"  # Registered name in ALPHA_MODEL_REGISTRY
    score_calibration: Literal["logistic", "rank_percentile"] = "logistic"
    model_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    weights: StrategyWeights = Field(default_factory=StrategyWeights)
    active_factors: dict[str, list[str]] = Field(default_factory=_default_active_factors)
    alpha_ema_span: int = Field(default=8, ge=1)
    neutralize_strength: float = Field(default=0.70, ge=0.0, le=1.0)
    family_neutralize_strength: dict[str, float] = Field(default_factory=dict)
    icir_lookback_days: int = Field(default=120, ge=10)
    icir_horizon_days: int = Field(default=10, ge=1)
    icir_shrinkage: float = Field(default=0.50, ge=0.0, le=1.0)
    icir_use_neutralized_label: bool = False
    ml_horizon_days: int = Field(default=10, ge=1)
    ml_retrain_interval_days: int = Field(default=60, ge=1)
    ml_train_window_days: int = Field(default=500, ge=20)
    ml_lgbm_weight: float = Field(default=0.65, ge=0.0, le=1.0)
    ml_head_sample_weight_mult: float = Field(default=2.5, ge=1.0, le=10.0)
    ml_head_label_clip_lower: float | None = Field(default=-1.0, ge=-3.0, le=0.0)
    ml_head_focused_ranker: bool = True
    rebalance_frequency: Literal["weekly", "biweekly", "daily"] = "weekly"
    rebalance_interval_days: int = Field(default=5, ge=1)
    min_holding_days: int = Field(default=5, ge=0)
    enable_continuous_regime: bool = True
    enable_asymmetric_regime: bool = False
    regime_downside_vol_damper_only: bool = False
    deep_bear_min_exposure: float = Field(default=0.25, ge=0.0, le=1.0)
    regime_breadth_ema_span: int = Field(default=3, ge=1)
    enable_composite_regime_benchmark: bool = False
    composite_regime_weights: dict[str, float] = Field(
        default_factory=lambda: {
            "SH000300": 0.45,
            "SZ399006": 0.30,
            "SH000852": 0.25,
        }
    )
    defensive_etf_max_total_weight: float = Field(default=0.65, ge=0.0, le=1.0)
    defensive_etf_max_single_weight: float = Field(default=0.28, ge=0.0, le=1.0)
    enable_defensive_budget_rollover: bool = False
    defensive_etf_rollover_max_single_weight: float = Field(default=0.45, ge=0.0, le=1.0)
    defensive_etf_buy_threshold: float = Field(default=50.0, ge=0.0, le=100.0)
    min_history_bars: int = Field(default=65, ge=1)
    sell_score_threshold: float = Field(default=35.0, ge=0.0, le=100.0)
    no_average_down_pnl: float = -0.03
    rebalance_deadband: float = Field(default=0.06, ge=0.0, le=1.0)
    etf_rebalance_deadband: float | None = Field(default=None, ge=0.0, le=1.0)
    etf_min_avg_daily_amount: float | None = Field(default=None, ge=0.0)
    defensive_etf_scoring_mode: Literal["legacy", "trend_ma60"] = "legacy"
    enable_pit_financial_risk_mask: bool = False
    missing_fundamental_penalty: float = Field(default=0.0, ge=-3.0, le=0.0)
    enable_same_day_defensive_takeover: bool = False
    same_day_defensive_min_freed_weight: float = Field(default=0.15, ge=0.0, le=1.0)
    enable_right_side_early_refill: bool = False
    right_side_refill_min_score_jump: float = Field(default=0.25, ge=0.0, le=1.0)
    right_side_refill_min_gap: float = Field(default=0.20, ge=0.0, le=1.0)
    deleverage_deadband: float = Field(default=0.10, ge=0.0, le=1.0)
    trim_deadband: float = Field(default=0.03, ge=0.0, le=1.0)
    enable_single_weight_trim: bool = True
    enable_style_bucket_caps: bool = True
    max_correlated_cluster_mult: float = Field(default=1.25, gt=0.0)
    max_industry_weight: float = Field(default=0.30, gt=0.0, le=1.0)
    max_positions: int = Field(default=5, ge=1)
    max_positions_per_industry: int = Field(default=2, ge=1)
    enable_rank_hysteresis: bool = True
    enter_rank_top_k: int = Field(default=12, ge=1)
    exit_rank_top_k: int = Field(default=85, ge=1)
    enter_rank_pct: float | None = Field(default=None, gt=0.0, le=1.0)
    exit_rank_pct: float | None = Field(default=None, gt=0.0, le=1.0)
    filter_tradable_before_rank: bool = False
    min_swap_score_delta: float = Field(default=0.0, ge=0.0)
    preclose_tail_bars: int = Field(default=260, ge=60)
    max_daily_turnover: float = Field(default=0.60, gt=0.0, le=2.0)
    cash_buffer_ratio: float = Field(default=0.005, ge=0.0, lt=1.0)
    etf_max_premium_rate: float = Field(default=0.03, ge=0.0)
    enable_pretrade_gate: bool = True
    block_st_buy: bool = True
    min_listing_days: int = Field(default=60, ge=0)
    min_avg_daily_amount: float = Field(default=30_000_000.0, ge=0.0)
    max_order_adv_ratio: float = Field(default=0.02, gt=0.0, le=1.0)
    enable_price_anomaly_guard: bool = True
    enable_unlock_event_guard: bool = True
    unlock_lookahead_trading_days: int = Field(default=15, ge=1, le=90)
    unlock_float_ratio_threshold: float = Field(default=0.05, gt=0.0, le=1.0)
    unlock_event_action: Literal["warn", "block"] = "block"
    enable_earnings_forecast_warning: bool = True
    earnings_forecast_drop_threshold: float = Field(default=-0.50, ge=-1.0, le=0.0)
    stop_loss_cooldown_days: int = Field(default=5, ge=0)
    enable_time_stop: bool = False
    time_stop_days: int = Field(default=25, ge=1)
    time_stop_min_pnl: float = 0.02
    time_stop_max_score: float = Field(default=60.0, ge=0.0, le=100.0)
    enable_correlation_penalty: bool = True
    correlation_lookback_days: int = Field(default=60, ge=5)
    correlation_threshold: float = Field(default=0.75, gt=0.0, le=1.0)
    correlation_discount_min: float = Field(default=0.35, gt=0.0, le=1.0)
    enable_drawdown_guard: bool = True
    drawdown_warn_pct: float = Field(default=0.15, ge=0.0, lt=1.0)
    drawdown_halt_pct: float = Field(default=0.22, ge=0.0, lt=1.0)
    drawdown_recover_pct: float = Field(default=0.10, ge=0.0, lt=1.0)
    drawdown_halt_cooldown_days: int = Field(default=10, ge=0)
    drawdown_second_halt_extra_pct: float = Field(default=0.05, ge=0.0, lt=1.0)
    enable_vol_targeting: bool = True
    vol_targeting_active_deleverage: bool = True
    vol_lookback_days: int = Field(default=60, ge=5)
    limit_price_ticks: int = Field(default=1, ge=0)
    max_spread_bps: float = Field(default=30.0, ge=0.0)
    # --- ETF Dual-Engine Rotation (etf_rotation / v1.7.0-aggressive) ---
    etf_engine_version: str = "v1.7"
    etf_config_snapshot: dict[str, Any] | None = None
    etf_allocation_mode: Literal["static", "inv_vol"] = "static"
    etf_core_weight: float = Field(default=0.75, ge=0.0, le=1.0)
    etf_satellite_weight: float = Field(default=0.25, ge=0.0, le=1.0)
    etf_dynamic_vol_window: int = Field(default=60, ge=10, le=250)
    etf_core_weighting_method: Literal["inv_var", "ivw", "erc"] = "inv_var"
    etf_core_vol_window: int = Field(default=60, ge=10, le=250)
    etf_core_max_asset_weight: float = Field(default=0.50, gt=0.0, le=1.0)
    etf_core_rebalance_freq: Literal["monthly", "quarterly"] = "monthly"
    etf_core_drift_deadband: float = Field(default=0.04, ge=0.0, le=0.50)
    etf_satellite_pool_name: str = "P3_cross_equity"
    etf_satellite_score_method: Literal[
        "slope_r2", "sharpe", "sortino", "composite_20_60", "raw_momentum"
    ] = "slope_r2"
    etf_satellite_lookback_days: int = Field(default=20, ge=5, le=120)
    etf_satellite_volume_factor_weight: float = Field(default=0.20, ge=0.0, le=1.0)
    etf_satellite_trend_filter: Literal["score_and_ma", "score_only", "none"] = "score_and_ma"
    etf_satellite_ma_window: int = Field(default=30, ge=5, le=120)
    etf_satellite_vol_percentile_cap: float | None = Field(default=1.0, ge=0.50, le=1.0)
    etf_satellite_top_k: int = Field(default=1, ge=1, le=5)
    etf_satellite_weighting_method: Literal["ivw", "equal"] = "ivw"
    etf_satellite_rebalance_freq: Literal[
        "weekly", "biweekly", "monthly", "daily_trigger"
    ] = "weekly"
    etf_satellite_exit_rank: int = Field(default=2, ge=1, le=10)
    etf_holding_high_premium_rotate_rate: float = Field(default=0.08, ge=0.01, le=0.30)
    etf_min_trade_amount: float = Field(default=3000.0, ge=0.0)
    etf_slippage_rate: float = Field(default=0.0004, ge=0.0, le=0.01)
    etf_exempt_min5: bool = False


class RiskProfile(BaseModel):
    label: str
    max_single_weight: float = Field(gt=0.0, le=1.0)
    min_exposure: float = Field(default=0.20, ge=0.0, le=1.0)
    max_exposure: float = Field(default=1.00, gt=0.0, le=1.0)
    target_annual_vol: float = Field(default=0.22, gt=0.0)
    hard_stop_pct: float = Field(gt=0.0, lt=1.0)
    hard_stop_min_pct: float = Field(default=0.04, gt=0.0, lt=1.0)
    hard_stop_atr_mult: float = Field(gt=0.0)
    trailing_activate_pct: float = Field(gt=0.0)
    trailing_drawdown_pct: float = Field(gt=0.0, lt=1.0)
    trailing_min_pct: float = Field(default=0.035, gt=0.0, lt=1.0)
    trailing_atr_mult: float = Field(gt=0.0)
    regime_exposure: dict[str, float]
    regime_buy_threshold: dict[str, float]


class FeeConfig(BaseModel):
    stock_commission_rate: float = Field(default=0.00025, ge=0.0)
    stock_min_commission: float = Field(default=5.0, ge=0.0)
    stock_stamp_duty_rate: float = Field(default=0.0005, ge=0.0)
    stock_transfer_fee_rate: float = Field(default=0.00001, ge=0.0)
    etf_commission_rate: float = Field(default=0.0001, ge=0.0)
    etf_min_commission: float = Field(default=5.0, ge=0.0)
    etf_exempt_min5: bool = False


class AccountConfig(BaseModel):
    label: str
    initial_capital: float = Field(gt=0.0)
    fees: FeeConfig = Field(default_factory=FeeConfig)


class BacktestConfig(BaseModel):
    slippage_rate: float = Field(default=0.001, ge=0.0, lt=0.2)
    use_differentiated_slippage: bool = True
    etf_slippage_rate: float = Field(default=0.0004, ge=0.0, lt=0.2)
    main_board_slippage_rate: float = Field(default=0.001, ge=0.0, lt=0.2)
    growth_board_slippage_rate: float = Field(default=0.0018, ge=0.0, lt=0.2)
    default_start_date: str = "2016-01-01"
    enable_intraday_stop_sim: bool = False
    intraday_stop_extra_slippage: float = Field(default=0.003, ge=0.0, lt=0.2)
    enable_dividend_tax: bool = False
    enable_pending_sell_carryover: bool = False
    pending_sell_ttl_days: int = Field(default=5, ge=1, le=30)
    enable_volume_participation_cap: bool = False
    max_volume_participation_rate: float = Field(default=0.10, gt=0.0, le=1.0)
    delist_liquidation_haircut: float = Field(default=0.0, ge=0.0, le=1.0)
    long_suspension_valuation_days: int = Field(default=20, ge=1, le=250)


class NotifyConfig(BaseModel):
    enabled: bool = False
    provider: Literal["generic", "wecom", "feishu"] = "generic"
    webhook_url: str = ""

    @field_validator("provider", mode="before")
    @classmethod
    def _normalize_provider(cls, v: Any) -> str:
        raw = str(v or "generic").strip().lower()
        return raw if raw in {"generic", "wecom", "feishu"} else raw


class WatchlistSeed(BaseModel):
    code: str
    name: str = ""
    use_market_regime: bool = True
    benchmark_code: str = ""


class AppConfig(BaseModel):
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    market: MarketConfig = Field(default_factory=MarketConfig)
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    profiles: dict[str, RiskProfile] = Field(default_factory=dict)
    accounts: dict[str, AccountConfig] = Field(default_factory=dict)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    default_watchlist: list[WatchlistSeed] = Field(default_factory=list)

    @property
    def active_risk_profile(self) -> RiskProfile:
        key = self.strategy.active_profile
        if key not in self.profiles:
            raise KeyError(f"Unknown risk profile: {key}")
        return self.profiles[key]

    def resolve_db_path(self, base_dir: Path | None = None) -> Path:
        root = base_dir or PROJECT_ROOT
        p = Path(self.database.path)
        return p if p.is_absolute() else (root / p)

    def resolve_backup_dir(self, base_dir: Path | None = None) -> Path:
        root = base_dir or PROJECT_ROOT
        p = Path(self.database.backup_dir)
        return p if p.is_absolute() else (root / p)

    def get_account_config(self, account: str) -> AccountConfig:
        if account in self.accounts:
            return self.accounts[account]
        default_cap = 100000.0
        return AccountConfig(label=account, initial_capital=default_cap)

    def resolve_effective_config(self, scoring_mode: str | None = None) -> AppConfig:
        """Return an AppConfig with strategy-level default & user model_overrides applied."""
        eff_mode = str(scoring_mode or self.strategy.scoring_mode or "alpha_static_pit").strip()
        spec_overrides: dict[str, Any] = {}
        if _MODEL_OVERRIDES_PROVIDER is not None:
            try:
                spec_overrides = dict(_MODEL_OVERRIDES_PROVIDER(eff_mode) or {})
            except Exception as exc:
                logger.warning("Failed to resolve default_overrides for %s: %s", eff_mode, exc)
                spec_overrides = {}

        user_overrides = dict((self.strategy.model_overrides or {}).get(eff_mode, {}))
        merged_overrides = _deep_merge(spec_overrides, user_overrides)
        merged_overrides.pop("model_overrides", None)
        universe_overrides = merged_overrides.pop("universe", None)

        if not merged_overrides and not universe_overrides and eff_mode == self.strategy.scoring_mode:
            return self

        updates: dict[str, Any] = {}
        strat_dict = self.strategy.model_dump()
        strat_dict = _deep_merge(strat_dict, merged_overrides)
        strat_dict["scoring_mode"] = eff_mode
        updates["strategy"] = StrategyConfig.model_validate(strat_dict)
        if isinstance(universe_overrides, dict) and universe_overrides:
            univ_dict = _deep_merge(self.universe.model_dump(), universe_overrides)
            updates["universe"] = UniverseConfig.model_validate(univ_dict)
        return self.model_copy(update=updates)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def _parse_env_bool(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _apply_env_overrides(raw: dict[str, Any]) -> dict[str, Any]:
    """Overlay ASTOCK_* environment variables onto loaded YAML config (R1-5)."""
    overrides: dict[str, Any] = {}

    def _set_nested(section: str, key: str, value: Any) -> None:
        overrides.setdefault(section, {})[key] = value

    webhook_url = os.getenv("ASTOCK_NOTIFY_WEBHOOK_URL")
    if webhook_url is not None and webhook_url.strip():
        _set_nested("notify", "webhook_url", webhook_url.strip())

    notify_provider = os.getenv("ASTOCK_NOTIFY_PROVIDER")
    if notify_provider is not None and notify_provider.strip():
        _set_nested("notify", "provider", notify_provider.strip().lower())

    notify_enabled = os.getenv("ASTOCK_NOTIFY_ENABLED")
    if notify_enabled is not None and notify_enabled.strip():
        _set_nested("notify", "enabled", _parse_env_bool(notify_enabled))

    db_path = os.getenv("ASTOCK_DB_PATH")
    if db_path is not None and db_path.strip():
        _set_nested("database", "path", db_path.strip())

    active_profile = os.getenv("ASTOCK_ACTIVE_PROFILE")
    if active_profile is not None and active_profile.strip():
        _set_nested("strategy", "active_profile", active_profile.strip())

    scoring_mode = os.getenv("ASTOCK_SCORING_MODE")
    if scoring_mode is not None and scoring_mode.strip():
        _set_nested("strategy", "scoring_mode", scoring_mode.strip())

    # Generic nested overrides: ASTOCK_CFG__<SECTION>__<KEY>=<yaml_scalar>
    prefix = "ASTOCK_CFG__"
    for env_key, env_val in os.environ.items():
        if not env_key.startswith(prefix):
            continue
        parts = [p.strip().lower() for p in env_key[len(prefix) :].split("__") if p.strip()]
        if len(parts) < 2:
            continue
        try:
            parsed = yaml.safe_load(env_val)
        except Exception:
            parsed = env_val
        cursor = overrides
        for seg in parts[:-1]:
            if not isinstance(cursor.get(seg), dict):
                cursor[seg] = {}
            cursor = cursor[seg]
        cursor[parts[-1]] = parsed

    return _deep_merge(raw, overrides) if overrides else raw


def _apply_infra_env_overrides(raw: dict[str, Any]) -> dict[str, Any]:
    """Overlay ONLY infrastructure ASTOCK_* env vars (strictly blocks ASTOCK_ACTIVE_PROFILE, ASTOCK_SCORING_MODE, ASTOCK_CFG__*)."""
    overrides: dict[str, Any] = {}

    def _set_nested(section: str, key: str, value: Any) -> None:
        overrides.setdefault(section, {})[key] = value

    webhook_url = os.getenv("ASTOCK_NOTIFY_WEBHOOK_URL")
    if webhook_url is not None and webhook_url.strip():
        _set_nested("notify", "webhook_url", webhook_url.strip())

    notify_provider = os.getenv("ASTOCK_NOTIFY_PROVIDER")
    if notify_provider is not None and notify_provider.strip():
        _set_nested("notify", "provider", notify_provider.strip().lower())

    notify_enabled = os.getenv("ASTOCK_NOTIFY_ENABLED")
    if notify_enabled is not None and notify_enabled.strip():
        _set_nested("notify", "enabled", _parse_env_bool(notify_enabled))

    db_path = os.getenv("ASTOCK_DB_PATH")
    if db_path is not None and db_path.strip():
        _set_nested("database", "path", db_path.strip())

    return _deep_merge(raw, overrides) if overrides else raw


def load_infra_config(
    default_path: Path | None = None,
    local_path: Path | None = None,
) -> AppConfig:
    """Load infrastructure-plane config only (default.yaml + optional local.yaml + infra env vars).

    Strictly ignores config/user.yaml and strategy-level env overrides (ASTOCK_ACTIVE_PROFILE,
    ASTOCK_SCORING_MODE, ASTOCK_CFG__*). Control-plane strategy/profiles/universe must come from SQLite releases.
    """
    d_path = default_path or DEFAULT_CONFIG_PATH
    l_path = local_path or LOCAL_CONFIG_PATH

    raw: dict[str, Any] = {}
    if d_path.exists():
        raw = yaml.safe_load(d_path.read_text(encoding="utf-8")) or {}
    if l_path.exists():
        local_raw = yaml.safe_load(l_path.read_text(encoding="utf-8")) or {}
        if isinstance(local_raw, dict):
            # Only allow infrastructure sections from local.yaml
            infra_only = {
                k: v for k, v in local_raw.items() if k in {"database", "notify", "market"}
            }
            raw = _deep_merge(raw, infra_only)
    raw = _apply_infra_env_overrides(raw)
    return AppConfig.model_validate(raw)


def export_config_json_schema() -> dict[str, Any]:
    """Export Pydantic JSON Schema + Chinese UI grouping metadata for Admin SchemaForm."""
    strategy_schema = StrategyConfig.model_json_schema()
    props = strategy_schema.get("properties")
    if isinstance(props, dict):
        try:
            from etf_quant.engines import list_etf_engine_versions

            if "etf_engine_version" in props:
                props["etf_engine_version"]["enum"] = list_etf_engine_versions()
        except (ImportError, AttributeError, ValueError, TypeError) as exc:
            logger.debug("Skipped dynamic etf_engine_version schema enum enrichment: %s", exc)
        try:
            from etf_quant.config import load_etf_config

            if "etf_satellite_pool_name" in props:
                pool_names = list(load_etf_config().pools.keys())
                if pool_names:
                    props["etf_satellite_pool_name"]["enum"] = pool_names
        except Exception:
            if "etf_satellite_pool_name" in props:
                props["etf_satellite_pool_name"]["enum"] = [
                    "P3_cross_equity",
                    "P1_broad",
                    "P2_sector",
                    "P3_cross_asset",
                    "P4_hybrid",
                ]
    return {
        "schema_version": "v9",
        "sections": {
            "strategy": {
                "title": "策略与因子配置",
                "json_schema": strategy_schema,
            },
            "risk_profile": {
                "title": "风控档位配置",
                "json_schema": RiskProfile.model_json_schema(),
            },
            "universe": {
                "title": "逻辑标的池过滤规则",
                "json_schema": UniverseConfig.model_json_schema(),
            },
        },
        "ui_schema": {
            "etf_rotation": {
                "groups": [
                    {
                        "id": "etf_allocation",
                        "title": "双引擎顶层配比 (Core / Satellite)",
                        "fields": [
                            "etf_engine_version",
                            "etf_allocation_mode",
                            "etf_core_weight",
                            "etf_satellite_weight",
                            "etf_dynamic_vol_window",
                        ],
                    },
                    {
                        "id": "etf_core",
                        "title": "Core 大类底仓引擎（红利 / 标普500 / 黄金）",
                        "fields": [
                            "etf_core_weighting_method",
                            "etf_core_vol_window",
                            "etf_core_max_asset_weight",
                            "etf_core_rebalance_freq",
                            "etf_core_drift_deadband",
                        ],
                    },
                    {
                        "id": "etf_satellite",
                        "title": "Satellite 跨市场权益动量引擎",
                        "fields": [
                            "etf_satellite_pool_name",
                            "etf_satellite_score_method",
                            "etf_satellite_lookback_days",
                            "etf_satellite_volume_factor_weight",
                            "etf_satellite_trend_filter",
                            "etf_satellite_ma_window",
                            "etf_satellite_vol_percentile_cap",
                            "etf_satellite_top_k",
                            "etf_satellite_weighting_method",
                            "etf_satellite_rebalance_freq",
                            "etf_satellite_exit_rank",
                        ],
                    },
                    {
                        "id": "etf_execution",
                        "title": "溢价保护与交易成本执行",
                        "fields": [
                            "etf_max_premium_rate",
                            "etf_holding_high_premium_rotate_rate",
                            "etf_min_trade_amount",
                            "cash_buffer_ratio",
                            "etf_slippage_rate",
                            "etf_exempt_min5",
                        ],
                    },
                ]
            },
            "strategy": {
                "groups": [
                    {"id": "model", "title": "打分模型与校准", "fields": ["active_profile", "scoring_mode", "score_calibration", "alpha_ema_span", "neutralize_strength", "family_neutralize_strength", "icir_use_neutralized_label"]},
                    {"id": "rebalance", "title": "调仓与仓位约束", "fields": ["rebalance_frequency", "rebalance_interval_days", "min_holding_days", "max_positions", "max_positions_per_industry", "max_industry_weight", "rebalance_deadband", "enter_rank_pct", "exit_rank_pct", "filter_tradable_before_rank", "min_swap_score_delta"]},
                    {"id": "risk", "title": "风控与回撤护栏", "fields": ["enable_drawdown_guard", "drawdown_warn_pct", "drawdown_halt_pct", "drawdown_recover_pct", "enable_vol_targeting", "vol_targeting_active_deleverage", "stop_loss_cooldown_days", "enable_unlock_event_guard", "unlock_lookahead_trading_days", "unlock_float_ratio_threshold", "unlock_event_action", "enable_earnings_forecast_warning", "earnings_forecast_drop_threshold"]},
                ]
            },
            "risk_profile": {
                "groups": [
                    {"id": "exposure", "title": "仓位与波动目标", "fields": ["label", "max_single_weight", "min_exposure", "max_exposure", "target_annual_vol"]},
                    {"id": "stops", "title": "硬止损与移动止盈", "fields": ["hard_stop_pct", "hard_stop_min_pct", "hard_stop_atr_mult", "trailing_activate_pct", "trailing_drawdown_pct", "trailing_min_pct", "trailing_atr_mult"]},
                ]
            },
            "universe": {
                "groups": [
                    {"id": "pool", "title": "标的池预设与流动性过滤", "fields": ["preset", "exclude_beijing_exchange", "liquidity_bottom_pct", "min_avg_daily_amount", "enable_fundamental_filter", "defensive_etfs_only"]},
                ]
            },
        },
    }


def load_config(
    default_path: Path | None = None,
    user_path: Path | None = None,
) -> AppConfig:
    """Legacy config loader retained for backward compatibility with existing unit tests."""
    d_path = default_path or DEFAULT_CONFIG_PATH
    u_path = user_path or USER_CONFIG_PATH

    raw: dict[str, Any] = {}
    if d_path.exists():
        raw = yaml.safe_load(d_path.read_text(encoding="utf-8")) or {}
    if u_path.exists():
        user_raw = yaml.safe_load(u_path.read_text(encoding="utf-8")) or {}
        if isinstance(user_raw, dict):
            raw = _deep_merge(raw, user_raw)
    raw = _apply_env_overrides(raw)
    return AppConfig.model_validate(raw)


def save_user_config(
    overrides: dict[str, Any],
    user_path: Path | None = None,
    *,
    allow_legacy_write: bool = False,
) -> Path:
    """Deprecated: production writes to config/user.yaml are blocked in favor of SQLite config_drafts."""
    u_path = user_path or USER_CONFIG_PATH
    if u_path.resolve() == _PROD_USER_CONFIG_PATH.resolve() and not allow_legacy_write:
        raise RuntimeError(
            "save_user_config 已废弃：生产环境禁止直接写入 config/user.yaml，请通过 ReleaseRepository 草稿与发布流变更配置。"
        )
    existing: dict[str, Any] = {}
    if u_path.exists():
        existing = yaml.safe_load(u_path.read_text(encoding="utf-8")) or {}
    merged = _deep_merge(existing, overrides)
    u_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(merged, allow_unicode=True, sort_keys=False)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{u_path.name}.",
        suffix=".tmp",
        dir=str(u_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, u_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return u_path
