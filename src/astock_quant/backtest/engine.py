from __future__ import annotations

from dataclasses import replace
from typing import Any

import pandas as pd

from astock_quant.backtest.engine_prep import BacktestPrepMixin
from astock_quant.backtest.engine_runner import BacktestRunnerMixin
from astock_quant.backtest.prepared_data import (
    _BenchArrays,
    _FastBreakdown,
    _FastRisk,
    _FastSignal,
    _LIMIT_TOLERANCE,
    _PreparedBacktestData,
    _PreparedRunParams,
    _SymbolArrays,
    _build_bench_arrays,
    _build_pit_status_lookup,
    _build_symbol_arrays,
    _compute_fast_pretrade_stats,
    _compute_is_oos_metrics,
    _infer_actions_map,
    _is_limit_down,
    _is_limit_up,
    _is_row_suspended,
    _merge_actions_map,
    _one_way_cost_rate,
    _prepare_backtest_symbol_df,
    _prepare_backtest_symbol_fast,
    _prepare_indicator_df,
    _run_parallel_backtests,
    _to_bool_array,
    _to_float_array,
)
from astock_quant.backtest.studies import BacktestStudiesMixin
from astock_quant.config import AppConfig, FeeConfig, RiskProfile
from astock_quant.models import (
    BacktestResult,
    CorporateAction,
    InstrumentMeta,
    SecurityStatusRecord,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.portfolio.fill_kernel import apply_fill


class BacktestEngine(BacktestPrepMixin, BacktestRunnerMixin, BacktestStudiesMixin):
    """Strictly causal day-by-day A-share backtesting engine (zero lookahead)."""

    def __init__(
        self,
        config: AppConfig,
        *,
        security_status_history: list[SecurityStatusRecord] | None = None,
        industry_history: list[dict[str, str]] | None = None,
        dataset_hash: str | None = None,
    ) -> None:
        self.config = config
        self._default_security_status_history = (
            list(security_status_history) if security_status_history else None
        )
        self._default_industry_history = (
            list(industry_history) if industry_history else None
        )
        self._default_dataset_hash = dataset_hash

    def _resolve_profile(
        self,
        profile_name: str,
        profile_override: RiskProfile | None,
    ) -> RiskProfile:
        if profile_override is not None:
            return profile_override
        if profile_name in self.config.profiles:
            return self.config.profiles[profile_name]
        raise KeyError(f"Unknown risk profile: {profile_name}")

    def run(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        fill_mode: str = "next_open",
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        profile_override: RiskProfile | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        enable_dividend_tax: bool | None = None,
        enable_pending_sell_carryover: bool | None = None,
        pending_sell_ttl_days: int | None = None,
    ) -> BacktestResult:
        """Run a causal day-by-day backtest and compute full metrics & comparison curves."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, profile_override)
        effective_fees = fee_config or self.config.get_account_config("paper").fees
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        return self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode=scoring_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            security_status_history=security_status_history,
            dataset_hash=dataset_hash,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
            enable_dividend_tax=enable_dividend_tax,
            enable_pending_sell_carryover=enable_pending_sell_carryover,
            pending_sell_ttl_days=pending_sell_ttl_days,
        )

    def _run_prepared_with(self, params: _PreparedRunParams, **overrides: Any) -> BacktestResult:
        eff = replace(params, **overrides) if overrides else params
        return self._run_prepared(
            items=eff.items,
            prepared=eff.prepared,
            start_date=eff.start_date,
            end_date=eff.end_date,
            initial_capital=eff.initial_capital,
            fill_mode=eff.fill_mode,
            profile_name=eff.profile_name,
            profile=eff.profile,
            fee_config=eff.fee_config,
            scoring_mode=eff.scoring_mode,
            instruments_by_code=eff.instruments_by_code,
            enable_intraday_stop=eff.enable_intraday_stop,
            pit_snapshots=eff.pit_snapshots,
            pit_financials=eff.pit_financials,
            earnings_forecasts=eff.earnings_forecasts,
        )


__all__ = [
    "BacktestEngine",
    "apply_fill",
    "_BenchArrays",
    "_FastBreakdown",
    "_FastRisk",
    "_FastSignal",
    "_LIMIT_TOLERANCE",
    "_PreparedBacktestData",
    "_PreparedRunParams",
    "_SymbolArrays",
    "_build_bench_arrays",
    "_build_pit_status_lookup",
    "_build_symbol_arrays",
    "_compute_fast_pretrade_stats",
    "_compute_is_oos_metrics",
    "_infer_actions_map",
    "_is_limit_down",
    "_is_limit_up",
    "_is_row_suspended",
    "_merge_actions_map",
    "_one_way_cost_rate",
    "_prepare_backtest_symbol_df",
    "_prepare_backtest_symbol_fast",
    "_prepare_indicator_df",
    "_run_parallel_backtests",
    "_to_bool_array",
    "_to_float_array",
]
