from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from astock_quant.config import AppConfig, RiskProfile
from astock_quant.models import (
    CorporateAction,
    EarningsForecastEvent,
    FactorBreakdown,
    InstrumentMeta,
    Position,
    RealtimeQuote,
    RegimeStatus,
    RestrictedUnlockEvent,
    RiskEvaluation,
    SecurityStatusRecord,
    SignalResult,
    StopLossCooldown,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.strategy.alpha_engine import AlphaEngine, AlphaPanelOutput
from astock_quant.strategy.bootstrap import bootstrap_strategies
from astock_quant.strategy.pretrade_gate import PreTradeCheckResult, evaluate_pretrade_gate
from astock_quant.strategy.regime import evaluate_market_regime, evaluate_style_regimes
from astock_quant.strategy.risk import evaluate_risk
from astock_quant.strategy.scorer import score_symbol


@dataclass(slots=True)
class DecisionPipeline:
    """Unified strategy orchestration facade shared by live service and backtest engine (R1-3)."""

    config: AppConfig
    alpha_engine: AlphaEngine

    @classmethod
    def from_config(cls, config: AppConfig) -> DecisionPipeline:
        bootstrap_strategies()
        return cls(config=config, alpha_engine=AlphaEngine(config))

    def evaluate_regime(
        self,
        benchmark_df: pd.DataFrame,
        profile: RiskProfile,
        benchmark_code: str = "SH000300",
        *,
        breadth_ma20: float | None = None,
        breadth_ma60: float | None = None,
        breadth_ma20_chg5: float | None = None,
        enable_continuous: bool | None = None,
        enable_asymmetric: bool | None = None,
        downside_vol_damper_only: bool | None = None,
        deep_bear_min_exposure: float | None = None,
    ) -> RegimeStatus:
        strat = self.config.strategy
        eff_cont = (
            bool(strat.enable_continuous_regime)
            if enable_continuous is None
            else bool(enable_continuous)
        )
        eff_asym = (
            bool(getattr(strat, "enable_asymmetric_regime", False))
            if enable_asymmetric is None
            else bool(enable_asymmetric)
        )
        eff_downside = (
            bool(getattr(strat, "regime_downside_vol_damper_only", False))
            if downside_vol_damper_only is None
            else bool(downside_vol_damper_only)
        )
        eff_deep_min = (
            float(getattr(strat, "deep_bear_min_exposure", 0.25))
            if deep_bear_min_exposure is None
            else float(deep_bear_min_exposure)
        )
        return evaluate_market_regime(
            benchmark_df,
            profile,
            benchmark_code=benchmark_code,
            breadth_ma20=breadth_ma20,
            breadth_ma60=breadth_ma60,
            breadth_ma20_chg5=breadth_ma20_chg5,
            enable_continuous=eff_cont,
            enable_asymmetric=eff_asym,
            downside_vol_damper_only=eff_downside,
            deep_bear_min_exposure=eff_deep_min,
        )

    def evaluate_style_regimes(
        self,
        benchmark_dfs: dict[str, pd.DataFrame],
        profile: RiskProfile,
        primary_benchmark: str = "SH000300",
        *,
        style_weights: dict[str, float] | None = None,
        breadth_ma20: float | None = None,
        breadth_ma60: float | None = None,
        breadth_ma20_chg5: float | None = None,
        enable_continuous: bool | None = None,
        enable_asymmetric: bool | None = None,
        downside_vol_damper_only: bool | None = None,
        deep_bear_min_exposure: float | None = None,
    ) -> tuple[RegimeStatus, dict[str, RegimeStatus]]:
        strat = self.config.strategy
        eff_cont = (
            bool(strat.enable_continuous_regime)
            if enable_continuous is None
            else bool(enable_continuous)
        )
        eff_asym = (
            bool(getattr(strat, "enable_asymmetric_regime", False))
            if enable_asymmetric is None
            else bool(enable_asymmetric)
        )
        eff_downside = (
            bool(getattr(strat, "regime_downside_vol_damper_only", False))
            if downside_vol_damper_only is None
            else bool(downside_vol_damper_only)
        )
        eff_deep_min = (
            float(getattr(strat, "deep_bear_min_exposure", 0.25))
            if deep_bear_min_exposure is None
            else float(deep_bear_min_exposure)
        )
        eff_comp = bool(getattr(strat, "enable_composite_regime_benchmark", False))
        eff_comp_weights = getattr(strat, "composite_regime_weights", None) or None
        return evaluate_style_regimes(
            benchmark_dfs=benchmark_dfs,
            profile=profile,
            primary_benchmark=primary_benchmark,
            style_weights=style_weights,
            breadth_ma20=breadth_ma20,
            breadth_ma60=breadth_ma60,
            breadth_ma20_chg5=breadth_ma20_chg5,
            enable_continuous=eff_cont,
            enable_asymmetric=eff_asym,
            downside_vol_damper_only=eff_downside,
            deep_bear_min_exposure=eff_deep_min,
            enable_composite_benchmark=eff_comp,
            composite_weights=eff_comp_weights,
        )

    def compute_panel_scores(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        *,
        benchmark_df: pd.DataFrame | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        scoring_mode: str | None = None,
        compute_barra: bool = False,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        corporate_actions_by_code: dict[str, list[Any]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        industry_history: list[dict[str, str]] | None = None,
        only_total_scores: bool = False,
    ) -> AlphaPanelOutput:
        return self.alpha_engine.compute_panel_scores(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            instruments_by_code=instruments_by_code,
            scoring_mode=scoring_mode,
            compute_barra=compute_barra,
            pit_snapshots=pit_snapshots,
            security_status_history=security_status_history,
            dataset_hash=dataset_hash,
            pit_financials=pit_financials,
            corporate_actions_by_code=corporate_actions_by_code,
            earnings_forecasts=earnings_forecasts,
            industry_history=industry_history,
            only_total_scores=only_total_scores,
        )

    def score_cross_section(
        self,
        *,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        as_of_date: str | None = None,
        benchmark_df: pd.DataFrame | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        scoring_mode: str | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        corporate_actions_by_code: dict[str, list[Any]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        industry_history: list[dict[str, str]] | None = None,
    ) -> dict[str, FactorBreakdown]:
        return self.alpha_engine.score_cross_section(
            items=items,
            bars_by_code=bars_by_code,
            as_of_date=as_of_date,
            benchmark_df=benchmark_df,
            instruments_by_code=instruments_by_code,
            scoring_mode=scoring_mode,
            security_status_history=security_status_history,
            dataset_hash=dataset_hash,
            pit_financials=pit_financials,
            corporate_actions_by_code=corporate_actions_by_code,
            earnings_forecasts=earnings_forecasts,
            industry_history=industry_history,
        )

    def score_single_symbol(
        self,
        item: WatchlistItem,
        bars_df: pd.DataFrame,
        benchmark_df: pd.DataFrame | None,
        regime: RegimeStatus,
        position: Position | None,
        profile: RiskProfile | None = None,
        mode: str = "review",
        **kwargs: Any,
    ) -> SignalResult:
        return score_symbol(
            item=item,
            bars_df=bars_df,
            benchmark_df=benchmark_df,
            regime=regime,
            position=position,
            config=self.config,
            profile=profile,
            mode=mode,
            **kwargs,
        )

    def evaluate_symbol_risk(
        self,
        *,
        item: WatchlistItem,
        latest_row: pd.Series,
        prev_row: pd.Series | None,
        position: Position | None,
        profile: RiskProfile,
        atr_raw: float,
        ex_action: CorporateAction | None = None,
        quote: RealtimeQuote | None = None,
        **kwargs: Any,
    ) -> RiskEvaluation:
        max_spread = float(kwargs.pop("max_spread_bps", self.config.strategy.max_spread_bps))
        return evaluate_risk(
            item=item,
            latest_row=latest_row,
            prev_row=prev_row,
            position=position,
            profile=profile,
            atr_raw=atr_raw,
            ex_action=ex_action,
            quote=quote,
            max_spread_bps=max_spread,
            **kwargs,
        )

    def evaluate_pretrade(
        self,
        *,
        item: WatchlistItem,
        bars_df: pd.DataFrame | None,
        trade_date: str,
        instrument: InstrumentMeta | None = None,
        ex_action: CorporateAction | None = None,
        active_cooldown: StopLossCooldown | None = None,
        pre_sliced: bool = False,
        upcoming_unlocks: list[RestrictedUnlockEvent] | None = None,
        recent_forecasts: list[EarningsForecastEvent] | None = None,
        trading_dates: list[str] | None = None,
    ) -> PreTradeCheckResult:
        return evaluate_pretrade_gate(
            item=item,
            bars_df=bars_df,
            trade_date=trade_date,
            config=self.config,
            instrument=instrument,
            ex_action=ex_action,
            active_cooldown=active_cooldown,
            pre_sliced=pre_sliced,
            upcoming_unlocks=upcoming_unlocks,
            recent_forecasts=recent_forecasts,
            trading_dates=trading_dates,
        )
