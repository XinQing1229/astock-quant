from __future__ import annotations

import math
import os
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.backtest.metrics import (
    compute_breakeven_slippage_mult,
    evaluate_l1_l2_gate,
    evaluate_l3_gate,
)
from astock_quant.backtest.prepared_data import (
    _PreparedRunParams,
    _run_parallel_backtests,
)
from astock_quant.config import AppConfig, FeeConfig, RiskProfile
from astock_quant.core.stats import compute_deflated_sharpe_ratio, compute_return_moments
from astock_quant.models import (
    BacktestResult,
    CorporateAction,
    ExecutionGapComparison,
    ExecutionGapRow,
    InstrumentMeta,
    L3RobustnessResult,
    LayeredBacktestLayer,
    LayeredBacktestResult,
    SlippageStressPoint,
    UniverseSnapshotRow,
    WatchlistItem,
)


class BacktestStudiesMixin:
    """Comparative, sensitivity, layered attribution, and L3 robustness studies for BacktestEngine."""

    def compare_scoring_modes(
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
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> tuple[BacktestResult, BacktestResult]:
        """Run alpha_static_pit and alpha_ml backtests sharing one data preparation pass."""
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
        base_params = _PreparedRunParams(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )
        res_pit, res_ml = _run_parallel_backtests(
            lambda s_mode: self._run_prepared_with(base_params, scoring_mode=s_mode),
            [("alpha_static_pit",), ("alpha_ml",)],
            max_workers=2,
        )
        return res_pit, res_ml

    def compare_fill_modes(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        profile_override: RiskProfile | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> tuple[BacktestResult, BacktestResult]:
        """Run next_open and next_vwap backtests sharing one data preparation and score pass."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, profile_override)
        effective_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        # Pre-warm shared score cache once before parallel execution
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        base_params = _PreparedRunParams(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="next_open",
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )
        res_open, res_vwap = _run_parallel_backtests(
            lambda f_mode: self._run_prepared_with(base_params, fill_mode=f_mode),
            [("next_open",), ("next_vwap",)],
            max_workers=2,
        )
        return res_open, res_vwap

    def compare_execution_modes(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None = None,
        initial_capital: float = 100000.0,
        profile_name: str = "aggressive",
        fee_config: FeeConfig | None = None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> ExecutionGapComparison:
        """Compare next_open vs next_vwap fills with and without intraday stop path simulation."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, None)
        eff_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        # Pre-warm shared score cache once before running 4 variants in parallel
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )
        variants = [
            ("next_open (次日开盘)", "next_open", False),
            ("next_open + 盘中止损", "next_open", True),
            ("next_vwap (次日均价)", "next_vwap", False),
            ("next_vwap + 盘中止损", "next_vwap", True),
        ]

        base_params = _PreparedRunParams(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="next_open",
            profile_name=profile_name,
            profile=profile,
            fee_config=eff_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )
        variant_results = _run_parallel_backtests(
            lambda f_mode, intra_stop: self._run_prepared_with(
                base_params,
                fill_mode=f_mode,
                enable_intraday_stop=intra_stop,
            ),
            [(f_mode, intra_stop) for _, f_mode, intra_stop in variants],
            max_workers=min(4, os.cpu_count() or 4),
        )

        rows: list[ExecutionGapRow] = []
        results_by_key: dict[tuple[str, bool], BacktestResult] = {}
        for (label, f_mode, intra_stop), res in zip(variants, variant_results):
            results_by_key[(f_mode, intra_stop)] = res
            rows.append(
                ExecutionGapRow(
                    variant=label,
                    fill_mode=f_mode,
                    intraday_stop=intra_stop,
                    total_return=res.metrics.total_return,
                    annual_return=res.metrics.annual_return,
                    sharpe_ratio=res.metrics.sharpe_ratio,
                    max_drawdown=res.metrics.max_drawdown,
                    excess_return=res.metrics.excess_return,
                    trade_count=res.metrics.trade_count,
                    total_fees=res.metrics.total_fees,
                )
            )

        res_o = results_by_key[("next_open", False)]
        res_os = results_by_key[("next_open", True)]
        res_v = results_by_key[("next_vwap", False)]
        decay = round(res_v.metrics.total_return - res_o.metrics.total_return, 6)
        stop_drag = round(res_os.metrics.total_return - res_o.metrics.total_return, 6)
        survives = all(r.excess_return > 0.0 for r in rows)
        summary = (
            f"次日均价(next_vwap)相对次日开盘(next_open)收益差 {decay:+.2%}；开启盘中止损路径近似影响 {stop_drag:+.2%}；"
            f"4种因果执行假设下历史样本内基准超额"
            f"{'均保持为正（仅反映执行敏感性，不代表样本外稳健性）' if survives else '存在转负场景，需警惕次日执行滑点与过拟合风险'}。"
        )
        return ExecutionGapComparison(
            start_date=res_o.start_date,
            end_date=res_o.end_date,
            profile_name=profile_name,
            scoring_mode=eff_mode,
            rows=rows,
            next_open_vs_next_vwap_return_decay=decay,
            intraday_stop_return_drag=stop_drag,
            excess_survives=survives,
            summary=summary,
            next_open_result=res_o,
            next_vwap_result=res_v,
        )

    def run_parameter_sensitivity(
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
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Run a compact 3x2 sensitivity grid over buy threshold offsets and hard stop offsets."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        base_profile = self._resolve_profile(profile_name, None)
        effective_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        # Pre-warm shared score cache once before parallel grid execution
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        use_hyst = bool(getattr(self.config.strategy, "enable_rank_hysteresis", False))
        base_exit_pct = getattr(self.config.strategy, "exit_rank_pct", None)
        base_exit_k = int(getattr(self.config.strategy, "exit_rank_top_k", 0))
        grid_specs: list[tuple[float, float, RiskProfile, AppConfig | None]] = []
        for buy_offset, exit_mult in ((-4.0, 0.85), (0.0, 1.0), (4.0, 1.15)):
            shifted_thresholds: dict[str, float] = {}
            for regime_key, base_val in base_profile.regime_buy_threshold.items():
                if base_val >= 900.0:
                    shifted_thresholds[regime_key] = float(base_val)
                else:
                    shifted_thresholds[regime_key] = round(
                        max(40.0, min(95.0, float(base_val) + buy_offset)),
                        2,
                    )
            cfg_ov: AppConfig | None = None
            if use_hyst and abs(exit_mult - 1.0) > 1e-6:
                if base_exit_pct is not None and float(base_exit_pct) > 0.0:
                    new_pct = round(max(0.02, min(0.50, float(base_exit_pct) * exit_mult)), 4)
                    cfg_ov = self.config.model_copy(
                        update={"strategy": self.config.strategy.model_copy(update={"exit_rank_pct": new_pct})}
                    )
                elif base_exit_k > 0:
                    new_k = max(5, int(round(base_exit_k * exit_mult)))
                    cfg_ov = self.config.model_copy(
                        update={"strategy": self.config.strategy.model_copy(update={"exit_rank_top_k": new_k})}
                    )

            for stop_offset in (-0.02, 0.02):
                new_stop_pct = round(
                    max(0.02, min(0.30, float(base_profile.hard_stop_pct) + stop_offset)),
                    4,
                )
                profile_copy = base_profile.model_copy(
                    update={
                        "hard_stop_pct": new_stop_pct,
                        "regime_buy_threshold": shifted_thresholds,
                    }
                )
                grid_specs.append((buy_offset, new_stop_pct, profile_copy, cfg_ov))

        def _run_grid_point(prof_copy: RiskProfile, cfg_ov: AppConfig | None) -> BacktestResult:
            return self._run_prepared(
                items=items,
                prepared=prepared,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=profile_name,
                profile=prof_copy,
                fee_config=effective_fees,
                scoring_mode=eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
                config_override=cfg_ov,
            )

        grid_results = _run_parallel_backtests(
            _run_grid_point,
            [(prof, cfg_ov) for _, _, prof, cfg_ov in grid_specs],
            max_workers=min(len(grid_specs), os.cpu_count() or 4),
        )
        raw_runs: list[tuple[float, float, BacktestResult]] = [
            (buy_offset, new_stop_pct, res)
            for (buy_offset, new_stop_pct, _, _), res in zip(grid_specs, grid_results)
        ]

        trial_count = max(1, len(raw_runs))
        sharpe_vals = [
            float(r.metrics.sharpe_ratio)
            for _, _, r in raw_runs
            if math.isfinite(float(r.metrics.sharpe_ratio))
        ]
        sr_std = float(np.std(sharpe_vals, ddof=1)) if len(sharpe_vals) >= 2 else 0.45
        if not math.isfinite(sr_std) or sr_std <= 1e-6:
            sr_std = 0.45
        in_sample_warning = (
            f"参数敏感性网格属于样本内多重检验（共 {trial_count} 组参数），"
            "请结合 DSR 与样本外走步检验评估过拟合风险，切勿直接按最优行挑参。"
        )

        rows: list[dict[str, Any]] = []
        for buy_offset, new_stop_pct, res in raw_runs:
            n_obs, skew, kurt = compute_return_moments(res.equity_curve)
            dsr = compute_deflated_sharpe_ratio(
                observed_sharpe=float(res.metrics.sharpe_ratio),
                n_obs=n_obs,
                skew=skew,
                kurtosis=kurt,
                trial_count=trial_count,
                sr_std_across_trials=sr_std,
            )
            rows.append(
                {
                    "buy_offset": buy_offset,
                    "stop_pct": new_stop_pct,
                    "total_return": res.metrics.total_return,
                    "annual_return": res.metrics.annual_return,
                    "max_drawdown": res.metrics.max_drawdown,
                    "sharpe_ratio": res.metrics.sharpe_ratio,
                    "trade_count": res.metrics.trade_count,
                    "dsr": dsr,
                    "in_sample_warning": in_sample_warning,
                }
            )
        return rows

    def run_layered_attribution_backtest(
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
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
    ) -> LayeredBacktestResult:
        """Three-layer attribution backtest: L1 Signal -> L2 Risk Overlay -> L3 Execution Net (P2-1)."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, None)
        effective_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        zero_fees = FeeConfig(
            stock_commission_rate=0.0,
            stock_min_commission=0.0,
            stock_stamp_duty_rate=0.0,
            stock_transfer_fee_rate=0.0,
            etf_commission_rate=0.0,
            etf_min_commission=0.0,
        )

        # Layer 1: Signal-only (no regime/dd-guard/stops/vol-targeting/corr-penalty, zero cost)
        l1_strat = self.config.strategy.model_copy(
            update={
                "enable_pretrade_gate": False,
                "enable_drawdown_guard": False,
                "enable_correlation_penalty": False,
                "enable_vol_targeting": False,
                "enable_time_stop": False,
                "enable_continuous_regime": False,
                "enable_composite_regime_benchmark": False,
                "enable_style_bucket_caps": False,
                "no_average_down_pnl": -1.0,
                "min_swap_score_delta": 0.0,
            }
        )
        l1_cfg = self.config.model_copy(
            update={
                "strategy": l1_strat,
            }
        )
        l1_profile = profile.model_copy(
            update={
                "regime_exposure": {"BULL": 1.0, "NEUTRAL": 1.0, "BEAR": 1.0, "CRASH": 1.0},
                "regime_buy_threshold": {"BULL": 50.0, "NEUTRAL": 50.0, "BEAR": 50.0, "CRASH": 50.0},
                "min_exposure": 1.0,
                "max_exposure": 1.0,
                "hard_stop_pct": 0.99,
                "hard_stop_min_pct": 0.99,
                "trailing_activate_pct": 9.99,
                "trailing_drawdown_pct": 0.99,
                "max_industry_weight": 1.0,
                "max_single_weight": max(
                    profile.max_single_weight,
                    round(1.0 / max(1, int(getattr(self.config.strategy, "max_holdings", 5))), 4),
                ),
            }
        )

        res_l1 = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="next_open",
            profile_name=profile_name,
            profile=l1_profile,
            fee_config=zero_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=False,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
            enable_dividend_tax=False,
            enable_pending_sell_carryover=False,
            slippage_override=0.0,
            config_override=l1_cfg,
        )
        res_l2 = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode="next_open",
            profile_name=profile_name,
            profile=profile,
            fee_config=zero_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=False,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
            enable_dividend_tax=False,
            enable_pending_sell_carryover=False,
            slippage_override=0.0,
        )
        res_l3 = self._run_prepared(
            items=items,
            prepared=prepared,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            profile=profile,
            fee_config=effective_fees,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            enable_intraday_stop=enable_intraday_stop,
            pit_snapshots=pit_snapshots,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
        )

        def _to_layer(layer_id: str, label: str, res: BacktestResult) -> LayeredBacktestLayer:
            m = res.metrics
            return LayeredBacktestLayer(
                layer_id=layer_id,
                label=label,
                total_return=m.total_return,
                annual_return=m.annual_return,
                max_drawdown=m.max_drawdown,
                sharpe_ratio=m.sharpe_ratio,
                calmar_ratio=m.calmar_ratio,
                excess_return=m.excess_return,
                annual_turnover=m.annual_turnover,
                trade_count=m.trade_count,
                total_fees=m.total_fees,
            )

        layers = [
            _to_layer("L1_SIGNAL", "Layer 1 · 纯信号层 (无风控/零成本)", res_l1),
            _to_layer("L2_RISK_OVERLAY", "Layer 2 · 信号+风控层 (零成本次日开盘)", res_l2),
            _to_layer("L3_EXECUTION_NET", f"Layer 3 · 执行净值层 ({fill_mode}+真实成本)", res_l3),
        ]
        risk_ret_delta = round(res_l2.metrics.total_return - res_l1.metrics.total_return, 6)
        risk_mdd_delta = round(res_l2.metrics.max_drawdown - res_l1.metrics.max_drawdown, 6)
        exec_drag = round(res_l3.metrics.total_return - res_l2.metrics.total_return, 6)
        l1_l2_gate = evaluate_l1_l2_gate(
            layers=layers,
            risk_attribution=res_l3.risk_attribution,
            fill_mode=fill_mode,
            initial_capital=initial_capital,
        )
        summary = (
            f"风控叠加层相对纯信号：收益变化 {risk_ret_delta:+.2%}，最大回撤变化 {risk_mdd_delta:+.2%}；"
            f"执行与成本层 ({fill_mode}) 相对零成本风控层拖累 {exec_drag:+.2%}。"
        )
        return LayeredBacktestResult(
            start_date=res_l3.start_date,
            end_date=res_l3.end_date,
            profile_name=profile_name,
            scoring_mode=eff_mode,
            fill_mode=fill_mode,
            layers=layers,
            risk_overlay_return_delta=risk_ret_delta,
            risk_overlay_mdd_delta=risk_mdd_delta,
            execution_drag_return=exec_drag,
            risk_attribution=res_l3.risk_attribution,
            l1_l2_gate=l1_l2_gate,
            summary=summary,
        )

    def _scale_backtest_slippage_config(self, multiplier: float) -> AppConfig:
        """Return a copied AppConfig with all differentiated slippage rates scaled by multiplier."""
        m = max(0.0, float(multiplier))
        bt = self.config.backtest
        scaled_bt = bt.model_copy(
            update={
                "slippage_rate": round(max(0.0, float(bt.slippage_rate) * m), 6),
                "etf_slippage_rate": round(max(0.0, float(bt.etf_slippage_rate) * m), 6),
                "main_board_slippage_rate": round(max(0.0, float(bt.main_board_slippage_rate) * m), 6),
                "growth_board_slippage_rate": round(max(0.0, float(bt.growth_board_slippage_rate) * m), 6),
            }
        )
        return self.config.model_copy(update={"backtest": scaled_bt})

    def run_slippage_stress_curve(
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
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        multipliers: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 3.0),
    ) -> list[SlippageStressPoint]:
        """Run slippage multiplier stress curve sharing one data preparation and score pass."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        profile = self._resolve_profile(profile_name, None)
        eff_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        def _run_mult(mult: float) -> SlippageStressPoint:
            cfg_ov = self._scale_backtest_slippage_config(mult)
            res = self._run_prepared(
                items=items,
                prepared=prepared,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=profile_name,
                profile=profile,
                fee_config=eff_fees,
                scoring_mode=eff_mode,
                instruments_by_code=instruments_by_code,
                enable_intraday_stop=False,
                pit_snapshots=pit_snapshots,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
                config_override=cfg_ov,
            )
            m = res.metrics
            return SlippageStressPoint(
                multiplier=round(float(mult), 4),
                total_return=m.total_return,
                annual_return=m.annual_return,
                max_drawdown=m.max_drawdown,
                sharpe_ratio=m.sharpe_ratio,
                calmar_ratio=m.calmar_ratio,
                excess_return=m.excess_return,
                annual_turnover=m.annual_turnover,
                trade_count=m.trade_count,
                total_fees=m.total_fees,
            )

        mult_list = sorted({round(float(x), 4) for x in multipliers if float(x) >= 0.0})
        return _run_parallel_backtests(
            _run_mult,
            [(m,) for m in mult_list],
            max_workers=min(max(1, len(mult_list)), os.cpu_count() or 4),
        )

    def run_l3_robustness_audit(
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
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        slippage_multipliers: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 3.0),
    ) -> L3RobustnessResult:
        """Unified L3 robustness audit sharing one data preparation and score pass."""
        if end_date and start_date > end_date:
            raise ValueError(f"回测起始日期 ({start_date}) 不能晚于结束日期 ({end_date})")
        if fill_mode not in ("next_open", "next_vwap"):
            raise ValueError(f"Unsupported fill_mode: {fill_mode!r}; expected 'next_open' or 'next_vwap'")

        base_profile = self._resolve_profile(profile_name, None)
        eff_fees = fee_config or self.config.get_account_config("paper").fees
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        prepared = self._prepare_data(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=benchmark_df,
            start_date=start_date,
            end_date=end_date,
            style_benchmark_dfs=style_benchmark_dfs,
            corporate_actions_by_code=corporate_actions_by_code,
        )
        if prepared.calendar:
            self._get_or_compute_scores(
                prepared,
                items,
                eff_mode,
                instruments_by_code=instruments_by_code,
                pit_snapshots=pit_snapshots,
                security_status_history=self._default_security_status_history,
                dataset_hash=self._default_dataset_hash,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
            )

        variants = [
            ("next_open (次日开盘)", "next_open", False),
            ("next_open + 盘中止损", "next_open", True),
            ("next_vwap (次日均价)", "next_vwap", False),
            ("next_vwap + 盘中止损", "next_vwap", True),
        ]
        mult_list = sorted({round(float(x), 4) for x in slippage_multipliers if float(x) >= 0.0})
        extra_mults = [m for m in mult_list if abs(m - 1.0) > 1e-6]

        use_hyst = bool(getattr(self.config.strategy, "enable_rank_hysteresis", False))
        base_exit_pct = getattr(self.config.strategy, "exit_rank_pct", None)
        base_exit_k = int(getattr(self.config.strategy, "exit_rank_top_k", 0))
        grid_specs: list[tuple[float, float, RiskProfile, AppConfig | None]] = []
        for buy_offset, exit_mult in ((-4.0, 0.85), (0.0, 1.0), (4.0, 1.15)):
            shifted_thresholds: dict[str, float] = {}
            for regime_key, base_val in base_profile.regime_buy_threshold.items():
                if base_val >= 900.0:
                    shifted_thresholds[regime_key] = float(base_val)
                else:
                    shifted_thresholds[regime_key] = round(
                        max(40.0, min(95.0, float(base_val) + buy_offset)),
                        2,
                    )
            cfg_ov: AppConfig | None = None
            if use_hyst and abs(exit_mult - 1.0) > 1e-6:
                if base_exit_pct is not None and float(base_exit_pct) > 0.0:
                    new_pct = round(max(0.02, min(0.50, float(base_exit_pct) * exit_mult)), 4)
                    cfg_ov = self.config.model_copy(
                        update={"strategy": self.config.strategy.model_copy(update={"exit_rank_pct": new_pct})}
                    )
                elif base_exit_k > 0:
                    new_k = max(5, int(round(base_exit_k * exit_mult)))
                    cfg_ov = self.config.model_copy(
                        update={"strategy": self.config.strategy.model_copy(update={"exit_rank_top_k": new_k})}
                    )
            for stop_offset in (-0.02, 0.02):
                new_stop_pct = round(
                    max(0.02, min(0.30, float(base_profile.hard_stop_pct) + stop_offset)),
                    4,
                )
                profile_copy = base_profile.model_copy(
                    update={
                        "hard_stop_pct": new_stop_pct,
                        "regime_buy_threshold": shifted_thresholds,
                    }
                )
                grid_specs.append((buy_offset, new_stop_pct, profile_copy, cfg_ov))

        def _run_one(
            f_mode: str,
            intra_stop: bool,
            prof: RiskProfile,
            cfg_ov: AppConfig | None = None,
        ) -> BacktestResult:
            return self._run_prepared(
                items=items,
                prepared=prepared,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=f_mode,
                profile_name=profile_name,
                profile=prof,
                fee_config=eff_fees,
                scoring_mode=eff_mode,
                instruments_by_code=instruments_by_code,
                enable_intraday_stop=intra_stop,
                pit_snapshots=pit_snapshots,
                pit_financials=pit_financials,
                earnings_forecasts=earnings_forecasts,
                config_override=cfg_ov,
            )

        all_tasks: list[tuple[str, bool, RiskProfile, AppConfig | None]] = (
            [(f_mode, intra_stop, base_profile, None) for _, f_mode, intra_stop in variants]
            + [(fill_mode, False, base_profile, self._scale_backtest_slippage_config(m)) for m in extra_mults]
            + [(fill_mode, False, prof_copy, cfg_ov) for _, _, prof_copy, cfg_ov in grid_specs]
        )
        max_workers = min(len(all_tasks), os.cpu_count() or 4)
        all_results = _run_parallel_backtests(_run_one, all_tasks, max_workers=max(1, max_workers))
        n_var = len(variants)
        n_slip = len(extra_mults)
        variant_results = all_results[:n_var]
        slip_results_map: dict[float, BacktestResult] = {
            m: res for m, res in zip(extra_mults, all_results[n_var : n_var + n_slip])
        }
        raw_grid_runs = [
            (buy_off, stop_pct, res)
            for (buy_off, stop_pct, _, _), res in zip(grid_specs, all_results[n_var + n_slip :])
        ]

        gap_rows: list[ExecutionGapRow] = []
        results_by_key: dict[tuple[str, bool], BacktestResult] = {}
        for (label, f_mode, intra_stop), res in zip(variants, variant_results):
            results_by_key[(f_mode, intra_stop)] = res
            gap_rows.append(
                ExecutionGapRow(
                    variant=label,
                    fill_mode=f_mode,
                    intraday_stop=intra_stop,
                    total_return=res.metrics.total_return,
                    annual_return=res.metrics.annual_return,
                    sharpe_ratio=res.metrics.sharpe_ratio,
                    max_drawdown=res.metrics.max_drawdown,
                    excess_return=res.metrics.excess_return,
                    trade_count=res.metrics.trade_count,
                    total_fees=res.metrics.total_fees,
                )
            )

        res_o = results_by_key[("next_open", False)]
        res_os = results_by_key[("next_open", True)]
        res_v = results_by_key[("next_vwap", False)]
        res_primary = results_by_key[(fill_mode, False)]
        decay = round(res_v.metrics.total_return - res_o.metrics.total_return, 6)
        stop_drag = round(res_os.metrics.total_return - res_o.metrics.total_return, 6)
        survives = all(r.excess_return > 0.0 for r in gap_rows)
        gap_summary = (
            f"次日均价(next_vwap)相对次日开盘(next_open)收益差 {decay:+.2%}；开启盘中止损路径近似影响 {stop_drag:+.2%}；"
            f"4种因果执行假设下历史样本内基准超额"
            f"{'均保持为正（仅反映执行敏感性，不代表样本外稳健性）' if survives else '存在转负场景，需警惕次日执行滑点与过拟合风险'}。"
        )
        execution_gap = ExecutionGapComparison(
            start_date=res_o.start_date,
            end_date=res_o.end_date,
            profile_name=profile_name,
            scoring_mode=eff_mode,
            rows=gap_rows,
            next_open_vs_next_vwap_return_decay=decay,
            intraday_stop_return_drag=stop_drag,
            excess_survives=survives,
            summary=gap_summary,
            next_open_result=res_o,
            next_vwap_result=res_v,
        )

        slip_results_map[1.0] = res_primary
        slippage_curve: list[SlippageStressPoint] = []
        for mult in mult_list:
            s_res = slip_results_map.get(mult)
            if s_res is None:
                continue
            sm = s_res.metrics
            slippage_curve.append(
                SlippageStressPoint(
                    multiplier=mult,
                    total_return=sm.total_return,
                    annual_return=sm.annual_return,
                    max_drawdown=sm.max_drawdown,
                    sharpe_ratio=sm.sharpe_ratio,
                    calmar_ratio=sm.calmar_ratio,
                    excess_return=sm.excess_return,
                    annual_turnover=sm.annual_turnover,
                    trade_count=sm.trade_count,
                    total_fees=sm.total_fees,
                )
            )
        breakeven_mult = compute_breakeven_slippage_mult(slippage_curve)

        trial_count = max(1, len(raw_grid_runs))
        sharpe_vals = [
            float(r.metrics.sharpe_ratio)
            for _, _, r in raw_grid_runs
            if math.isfinite(float(r.metrics.sharpe_ratio))
        ]
        sr_std = float(np.std(sharpe_vals, ddof=1)) if len(sharpe_vals) >= 2 else 0.45
        if not math.isfinite(sr_std) or sr_std <= 1e-6:
            sr_std = 0.45
        in_sample_warning = (
            f"参数敏感性网格属于样本内多重检验（共 {trial_count} 组参数），"
            "请结合 DSR 与样本外走步检验评估过拟合风险，切勿直接按最优行挑参。"
        )
        sensitivity_rows: list[dict[str, Any]] = []
        for buy_offset, new_stop_pct, g_res in raw_grid_runs:
            n_obs, skew, kurt = compute_return_moments(g_res.equity_curve)
            dsr = compute_deflated_sharpe_ratio(
                observed_sharpe=float(g_res.metrics.sharpe_ratio),
                n_obs=n_obs,
                skew=skew,
                kurtosis=kurt,
                trial_count=trial_count,
                sr_std_across_trials=sr_std,
            )
            sensitivity_rows.append(
                {
                    "buy_offset": buy_offset,
                    "stop_pct": new_stop_pct,
                    "total_return": g_res.metrics.total_return,
                    "annual_return": g_res.metrics.annual_return,
                    "max_drawdown": g_res.metrics.max_drawdown,
                    "sharpe_ratio": g_res.metrics.sharpe_ratio,
                    "trade_count": g_res.metrics.trade_count,
                    "dsr": dsr,
                    "in_sample_warning": in_sample_warning,
                }
            )

        stress_scenarios = list(res_primary.stress_scenarios)
        l3_gate = evaluate_l3_gate(
            execution_gap=execution_gap,
            slippage_curve=slippage_curve,
            sensitivity_rows=sensitivity_rows,
            stress_scenarios=stress_scenarios,
            fill_mode=fill_mode,
            annual_turnover=res_primary.metrics.annual_turnover,
        )
        return L3RobustnessResult(
            start_date=res_primary.start_date,
            end_date=res_primary.end_date,
            profile_name=profile_name,
            scoring_mode=eff_mode,
            fill_mode=fill_mode,
            execution_gap=execution_gap,
            slippage_curve=slippage_curve,
            breakeven_slippage_mult=breakeven_mult,
            sensitivity_rows=sensitivity_rows,
            stress_scenarios=stress_scenarios,
            l3_gate=l3_gate,
            summary=l3_gate.summary,
        )
