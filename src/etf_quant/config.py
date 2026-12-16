"""Pydantic 配置模型与 YAML 装载。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator


class InstrumentMeta(BaseModel):
    name: str
    category: str = "etf"
    fallback: str | None = None


class MetaConfig(BaseModel):
    name: str = "etf_dual_engine"
    version: str = "1.7.0-aggressive"
    engine_version: str = "v1.7"
    db_path: str = "data/quant.db"
    start_date: str = "2016-01-01"
    end_date: str | None = None
    is_end_date: str = "2022-12-31"
    oos_start_date: str = "2023-01-01"
    benchmark_code: str = "SH510300"


class CoreConfig(BaseModel):
    enabled: bool = True
    cn_equity_mode: Literal["hs300", "dividend", "split_50_50"] = "hs300"
    cn_hs300_code: str = "SH510300"
    cn_dividend_code: str = "SH510880"
    overseas_code: str = "SH513100"
    overseas_extra_enabled: bool = False
    overseas_extra_code: str = "SH513180"
    gold_code: str = "SH518880"
    bond_code: str | None = None
    weighting_method: Literal["ivw", "inv_var", "erc"] = "ivw"
    vol_window: int = Field(default=60, ge=10, le=252)
    max_asset_weight: float | None = Field(default=None, gt=0.0, le=1.0)
    bond_weight_cap: float | None = Field(default=None, ge=0.0, le=1.0)
    rebalance_freq: Literal["monthly", "quarterly"] = "monthly"
    drift_deadband: float = Field(default=0.05, ge=0.0, le=0.5)

    def active_codes(self) -> list[str]:
        codes: list[str] = []
        if self.cn_equity_mode == "hs300":
            codes.append(self.cn_hs300_code)
        elif self.cn_equity_mode == "dividend":
            codes.append(self.cn_dividend_code)
        else:
            codes.extend([self.cn_hs300_code, self.cn_dividend_code])
        codes.append(self.overseas_code)
        if self.overseas_extra_enabled and self.overseas_extra_code:
            codes.append(self.overseas_extra_code)
        codes.append(self.gold_code)
        if self.bond_code:
            codes.append(self.bond_code)
        # Preserve order while deduplicating
        return list(dict.fromkeys(codes))


class SatelliteConfig(BaseModel):
    enabled: bool = True
    pool_name: str = "P3_cross_asset"
    score_method: Literal[
        "slope_r2",
        "sharpe",
        "sortino",
        "composite_20_60",
        "raw_momentum",
    ] = "slope_r2"
    lookback_days: int = Field(default=25, ge=5, le=180)
    volume_factor: Literal["none", "vol_weighted_ret", "ud_ratio", "amt_ratio_dir"] = "none"
    volume_factor_weight: float = Field(default=0.20, ge=0.0, le=0.5)
    min_adv20_backtest: float = Field(default=0.0, ge=0.0)
    min_adv20_live: float = Field(default=100_000_000.0, ge=0.0)
    max_5d_return_cap: float | None = Field(default=None, gt=0.0)
    trend_filter: Literal["none", "score_only", "score_and_ma"] = "score_and_ma"
    ma_window: int = Field(default=20, ge=5, le=250)
    vol_percentile_cap: float | None = Field(default=None, gt=0.0, le=1.0)
    defensive_mode: Literal["cash", "bond_trend"] = "cash"
    bond_etf_code: str = "SH511010"
    top_k: int = Field(default=2, ge=1, le=5)
    weighting_method: Literal["equal", "ivw"] = "equal"
    vol_window: int = Field(default=20, ge=5, le=120)
    corr_lookback: int = Field(default=60, ge=15, le=250)
    corr_threshold: float = Field(default=0.80, gt=0.0, le=1.0)
    rebalance_freq: Literal[
        "daily_trigger",
        "every_2d",
        "weekly",
        "biweekly",
        "monthly",
    ] = "weekly"
    rebalance_weekday: int = Field(default=4, ge=0, le=4)
    hysteresis_mode: Literal["none", "rank", "score_margin"] = "rank"
    exit_rank: int = Field(default=3, ge=1, le=15)
    score_margin: float = Field(default=0.05, ge=0.0)
    min_holding_days: int = Field(default=0, ge=0, le=60)
    symmetric_reentry: bool = True


class PortfolioConfig(BaseModel):
    allocation_mode: Literal["static", "inv_vol"] = "static"
    core_weight: float = Field(default=0.50, ge=0.0, le=1.0)
    satellite_weight: float = Field(default=0.50, ge=0.0, le=1.0)
    dynamic_vol_window: int = Field(default=60, ge=10, le=252)
    max_premium_rate: float = Field(default=0.03, ge=0.0, le=0.5)
    holding_high_premium_rotate_rate: float | None = Field(default=0.08, gt=0.0, le=0.5)
    allow_nearest_lot_for_high_price: bool = False
    atr_stop_mult: float | None = Field(default=None, gt=0.0)
    target_annual_vol: float | None = Field(default=None, gt=0.0, le=1.0)
    target_vol_window: int = Field(default=60, ge=10, le=252)
    drawdown_warn_pct: float | None = Field(default=None, gt=0.0, lt=1.0)
    drawdown_recover_pct: float = Field(default=0.05, ge=0.0, lt=1.0)
    drawdown_satellite_scale: float = Field(default=0.50, ge=0.0, le=1.0)
    min_listing_days: int = Field(default=60, ge=1, le=500)
    min_trade_amount: float = Field(default=3000.0, ge=0.0)
    cash_buffer_ratio: float = Field(default=0.005, ge=0.0, le=0.1)
    lot_size: int = Field(default=100, ge=1)

    @model_validator(mode="after")
    def _validate_weights(self) -> PortfolioConfig:
        total = self.core_weight + self.satellite_weight
        if total <= 0:
            raise ValueError("core_weight + satellite_weight must be > 0")
        if self.drawdown_warn_pct is not None and self.drawdown_recover_pct >= self.drawdown_warn_pct:
            raise ValueError("drawdown_recover_pct must be < drawdown_warn_pct")
        return self


class ExecutionConfig(BaseModel):
    initial_capital: float = Field(default=100000.0, gt=0.0)
    commission_rate: float = Field(default=0.00025, ge=0.0)
    min_commission: float = Field(default=5.0, ge=0.0)
    exempt_min5: bool = False
    slippage_rate: float = Field(default=0.0004, ge=0.0)
    fill_price_mode: Literal["next_open", "same_close_approx"] = "next_open"
    idle_cash_annual_yield: float = Field(default=0.0, ge=0.0, le=0.1)
    risk_free_rate: float = Field(default=0.02, ge=0.0, le=0.2)


class EtfStrategyConfig(BaseModel):
    meta: MetaConfig = Field(default_factory=MetaConfig)
    instruments: dict[str, InstrumentMeta] = Field(default_factory=dict)
    pools: dict[str, list[str]] = Field(default_factory=dict)
    core: CoreConfig = Field(default_factory=CoreConfig)
    satellite: SatelliteConfig = Field(default_factory=SatelliteConfig)
    portfolio: PortfolioConfig = Field(default_factory=PortfolioConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)

    def satellite_pool_codes(self) -> list[str]:
        if self.satellite.pool_name not in self.pools:
            raise KeyError(
                f"Unknown satellite pool '{self.satellite.pool_name}'. "
                f"Available pools: {sorted(self.pools.keys())}"
            )
        return list(dict.fromkeys(self.pools[self.satellite.pool_name]))

    def all_required_codes(self) -> list[str]:
        codes: list[str] = []
        if self.core.enabled:
            codes.extend(self.core.active_codes())
        if self.satellite.enabled:
            codes.extend(self.satellite_pool_codes())
            if self.satellite.defensive_mode == "bond_trend":
                codes.append(self.satellite.bond_etf_code)
        if self.meta.benchmark_code:
            codes.append(self.meta.benchmark_code)
        # Include fallback ETFs so premium-rate routing can switch seamlessly
        for code in list(codes):
            meta = self.instruments.get(code)
            if meta and meta.fallback:
                codes.append(meta.fallback)
        return list(dict.fromkeys(c for c in codes if c))

    def instrument_name(self, code: str) -> str:
        meta = self.instruments.get(code)
        return meta.name if meta else code

    def fallback_code(self, code: str) -> str | None:
        meta = self.instruments.get(code)
        return meta.fallback if meta else None


def default_config_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "etf_strategy.yaml"


def load_etf_config(path: str | Path | None = None) -> EtfStrategyConfig:
    cfg_path = Path(path) if path is not None else default_config_path()
    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return EtfStrategyConfig.model_validate(raw)
