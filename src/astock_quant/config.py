from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "default.yaml"
USER_CONFIG_PATH = PROJECT_ROOT / "config" / "user.yaml"


class DatabaseConfig(BaseModel):
    path: str = "data/quant.db"
    busy_timeout_ms: int = 5000
    synchronous: str = "NORMAL"
    auto_backup_enabled: bool = True
    backup_dir: str = "data/backups"
    backup_keep_count: int = 7


class MarketConfig(BaseModel):
    benchmark_code: str = "SH000300"
    style_benchmarks: dict[str, str] = Field(
        default_factory=lambda: {
            "main": "SH000300",
            "growth": "SZ399006",
            "small": "SH000852",
        }
    )
    history_start_date: str = "2020-01-01"
    request_timeout_sec: float = 10.0
    request_delay_sec: float = 0.25
    history_provider_order: list[str] = Field(
        default_factory=lambda: ["tencent", "akshare", "baostock"]
    )
    source_stickiness: bool = True
    cooldown_ttl_sec: int = 600
    sync_max_workers: int = 4
    validate_on_ingest: bool = True
    fetch_provider_corporate_actions: bool = False
    provider_corporate_actions_mode: str = "on_demand"  # "off" | "on_demand" | "always"
    record_intraday_snapshots: bool = True


class StrategyWeights(BaseModel):
    trend_quality: float = 0.20
    tail_stability: float = 0.30
    volume_price_alpha: float = 0.35
    pullback_control: float = 0.15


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
    liquidity_bottom_pct: float = 0.20
    min_avg_daily_amount: float = 50_000_000.0
    enable_fundamental_filter: bool = True
    use_float_mv_neutralize: bool = False  # D0-5: unify live & backtest on log(ADV20) until PIT float_mv exists
    defensive_etfs_only: bool = True


class StrategyConfig(BaseModel):
    active_profile: str = "aggressive"
    scoring_mode: str = "alpha_static"  # Registered name in ALPHA_MODEL_REGISTRY
    score_calibration: str = "logistic"  # "logistic" | "rank_percentile"
    model_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    weights: StrategyWeights = Field(default_factory=StrategyWeights)
    active_factors: dict[str, list[str]] = Field(default_factory=_default_active_factors)
    alpha_ema_span: int = 8
    neutralize_strength: float = 0.70
    icir_lookback_days: int = 120
    icir_horizon_days: int = 10
    icir_shrinkage: float = 0.50
    ml_horizon_days: int = 10
    ml_retrain_interval_days: int = 60
    ml_train_window_days: int = 500
    ml_lgbm_weight: float = 0.65
    rebalance_frequency: str = "weekly"  # "weekly" | "biweekly" | "daily"
    rebalance_interval_days: int = 5
    min_holding_days: int = 5
    enable_continuous_regime: bool = True
    regime_breadth_ema_span: int = 3
    defensive_etf_max_total_weight: float = 0.65
    defensive_etf_max_single_weight: float = 0.28
    defensive_etf_buy_threshold: float = 50.0
    min_history_bars: int = 65
    sell_score_threshold: float = 35.0
    no_average_down_pnl: float = -0.03
    rebalance_deadband: float = 0.06
    etf_rebalance_deadband: float | None = None
    deleverage_deadband: float = 0.10
    trim_deadband: float = 0.03
    enable_single_weight_trim: bool = True
    enable_style_bucket_caps: bool = True
    max_correlated_cluster_mult: float = 1.25
    max_industry_weight: float = 0.30
    max_positions: int = 8
    max_positions_per_industry: int = 2
    enable_rank_hysteresis: bool = True
    enter_rank_top_k: int = 12
    exit_rank_top_k: int = 85
    enter_rank_pct: float | None = None
    exit_rank_pct: float | None = None
    preclose_tail_bars: int = 260
    max_daily_turnover: float = 0.60
    cash_buffer_ratio: float = 0.005
    etf_max_premium_rate: float = 0.03
    enable_pretrade_gate: bool = True
    block_st_buy: bool = True
    min_listing_days: int = 60
    min_avg_daily_amount: float = 30_000_000.0
    max_order_adv_ratio: float = 0.02
    enable_price_anomaly_guard: bool = True
    stop_loss_cooldown_days: int = 5
    enable_time_stop: bool = False
    time_stop_days: int = 25
    time_stop_min_pnl: float = 0.02
    time_stop_max_score: float = 60.0
    enable_correlation_penalty: bool = True
    correlation_lookback_days: int = 60
    correlation_threshold: float = 0.75
    correlation_discount_min: float = 0.35
    enable_drawdown_guard: bool = True
    drawdown_warn_pct: float = 0.15
    drawdown_halt_pct: float = 0.22
    drawdown_recover_pct: float = 0.10
    drawdown_halt_cooldown_days: int = 10
    drawdown_second_halt_extra_pct: float = 0.05
    enable_vol_targeting: bool = True
    vol_lookback_days: int = 60
    limit_price_ticks: int = 1
    max_spread_bps: float = 30.0


class RiskProfile(BaseModel):
    label: str
    max_single_weight: float
    min_exposure: float = 0.20
    max_exposure: float = 1.00
    target_annual_vol: float = 0.22
    hard_stop_pct: float
    hard_stop_min_pct: float = 0.04
    hard_stop_atr_mult: float
    trailing_activate_pct: float
    trailing_drawdown_pct: float
    trailing_min_pct: float = 0.035
    trailing_atr_mult: float
    regime_exposure: dict[str, float]
    regime_buy_threshold: dict[str, float]


class FeeConfig(BaseModel):
    stock_commission_rate: float = 0.00025
    stock_min_commission: float = 5.0
    stock_stamp_duty_rate: float = 0.0005
    stock_transfer_fee_rate: float = 0.00001
    etf_commission_rate: float = 0.0001
    etf_min_commission: float = 5.0
    etf_exempt_min5: bool = False


class AccountConfig(BaseModel):
    label: str
    initial_capital: float
    fees: FeeConfig = Field(default_factory=FeeConfig)


class BacktestConfig(BaseModel):
    slippage_rate: float = 0.001
    use_differentiated_slippage: bool = True
    etf_slippage_rate: float = 0.0004
    main_board_slippage_rate: float = 0.001
    growth_board_slippage_rate: float = 0.0018
    default_start_date: str = "2023-01-01"
    enable_intraday_stop_sim: bool = False
    intraday_stop_extra_slippage: float = 0.003


class NotifyConfig(BaseModel):
    enabled: bool = False
    provider: str = "generic"
    webhook_url: str = ""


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
        default_cap = 200000.0 if account == "paper" else 100000.0
        return AccountConfig(label=account, initial_capital=default_cap)

    def resolve_effective_config(self, scoring_mode: str | None = None) -> AppConfig:
        """Return an AppConfig with strategy-level default & user model_overrides applied."""
        eff_mode = str(scoring_mode or self.strategy.scoring_mode or "alpha_static").strip()
        spec_overrides: dict[str, Any] = {}
        try:
            from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY

            if ALPHA_MODEL_REGISTRY.has(eff_mode):
                spec_overrides = dict(ALPHA_MODEL_REGISTRY.get_spec(eff_mode).default_overrides)
        except Exception:
            spec_overrides = {}

        user_overrides = dict((self.strategy.model_overrides or {}).get(eff_mode, {}))
        merged_overrides = _deep_merge(spec_overrides, user_overrides)
        merged_overrides.pop("model_overrides", None)

        if not merged_overrides and eff_mode == self.strategy.scoring_mode:
            return self

        strat_dict = self.strategy.model_dump()
        strat_dict = _deep_merge(strat_dict, merged_overrides)
        strat_dict["scoring_mode"] = eff_mode
        new_strat = StrategyConfig.model_validate(strat_dict)
        return self.model_copy(update={"strategy": new_strat})


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def load_config(
    default_path: Path | None = None,
    user_path: Path | None = None,
) -> AppConfig:
    d_path = default_path or DEFAULT_CONFIG_PATH
    u_path = user_path or USER_CONFIG_PATH

    raw: dict[str, Any] = {}
    if d_path.exists():
        raw = yaml.safe_load(d_path.read_text(encoding="utf-8")) or {}
    if u_path.exists():
        user_raw = yaml.safe_load(u_path.read_text(encoding="utf-8")) or {}
        if isinstance(user_raw, dict):
            raw = _deep_merge(raw, user_raw)
    return AppConfig.model_validate(raw)


def save_user_config(overrides: dict[str, Any], user_path: Path | None = None) -> Path:
    u_path = user_path or USER_CONFIG_PATH
    existing: dict[str, Any] = {}
    if u_path.exists():
        existing = yaml.safe_load(u_path.read_text(encoding="utf-8")) or {}
    merged = _deep_merge(existing, overrides)
    u_path.parent.mkdir(parents=True, exist_ok=True)
    u_path.write_text(
        yaml.safe_dump(merged, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return u_path
