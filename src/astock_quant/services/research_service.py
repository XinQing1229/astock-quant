"""回测、执行差距对照、Walk-Forward 滚动验证、因子实验室与实验追踪服务。"""

from __future__ import annotations

from typing import Any

import pandas as pd

from astock_quant.config import FeeConfig
from astock_quant.data.symbol import normalize_code
from astock_quant.models import (
    BacktestResult,
    CorporateAction,
    ExecutionGapComparison,
    ExperimentRecord,
    FactorLabResult,
    InstrumentMeta,
    L3RobustnessResult,
    ReleaseEvidencePack,
    SlippageStressPoint,
    WalkForwardResult,
    WatchlistItem,
)
from astock_quant.research.experiments import build_experiment_record, format_experiment_tag
from astock_quant.research.factor_lab import run_factor_research


class ResearchServiceMixin:
    """Backtest orchestration, walk-forward, sensitivity, factor lab, and experiment tracking."""

    def _load_backtest_inputs(
        self,
        *,
        codes: list[str] | None,
        account_for_fees: str,
        initial_capital: float | None,
        empty_error_msg: str = "自选池为空，无法运行回测。",
        extra_pit_codes: list[str] | None = None,
    ) -> tuple[
        list[WatchlistItem],
        dict[str, pd.DataFrame],
        pd.DataFrame,
        dict[str, pd.DataFrame],
        dict[str, dict[str, CorporateAction]],
        dict[str, InstrumentMeta],
        FeeConfig,
        float,
    ]:
        items = self.list_watchlist(enabled_only=True)
        if codes:
            wanted = {normalize_code(c) for c in codes}
            items = [i for i in items if i.code in wanted]
        elif extra_pit_codes:
            existing_codes = {it.code for it in items}
            add_codes = [c for c in extra_pit_codes if c not in existing_codes]
            if add_codes:
                from astock_quant.data.symbol import (
                    default_limit_pct,
                    default_style_benchmark,
                    default_use_market_regime,
                    detect_asset_type,
                )

                extra_inst = self.db.get_instruments_batch(add_codes)
                for c in add_codes:
                    m = extra_inst.get(c)
                    if m is None:
                        continue
                    atype = m.asset_type
                    items.append(
                        WatchlistItem(
                            code=m.code,
                            name=m.name or m.code,
                            asset_type=atype,
                            limit_pct=m.limit_pct or default_limit_pct(m.code, atype, m.name),
                            use_market_regime=default_use_market_regime(m.code, atype),
                            enabled=True,
                            notes="pit_historical_delisted",
                            benchmark_code=m.benchmark_code
                            or default_style_benchmark(m.code, atype, m.name),
                        )
                    )
        if not items:
            raise ValueError(empty_error_msg)

        primary_bench, bench_codes = self._collect_benchmark_codes(items)
        item_codes = [it.code for it in items]
        all_bars = self.db.get_bars_batch_df([*bench_codes, *item_codes])
        style_benchmark_dfs = {bc: all_bars.get(bc, pd.DataFrame()) for bc in bench_codes}
        bench_df = style_benchmark_dfs.get(primary_bench, pd.DataFrame())
        bars_by_code = {it.code: all_bars.get(it.code, pd.DataFrame()) for it in items}
        ca_batch = self.db.list_corporate_actions_batch(item_codes)
        missing_ca_codes = [item.code for item in items if not ca_batch.get(item.code)]
        sync_states_batch = (
            self.db.get_sync_states_batch(missing_ca_codes) if missing_ca_codes else {}
        )
        from astock_quant.data.corporate_actions import (
            infer_corporate_actions_from_bars,
            merge_corporate_actions,
        )

        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] = {}
        need_infer_codes: list[str] = []
        for item in items:
            code = item.code
            stored = ca_batch.get(code)
            if stored:
                corporate_actions_by_code[code] = {a.ex_date: a for a in stored}
            else:
                sync_st = sync_states_batch.get(code)
                if sync_st is not None and sync_st.status == "ok":
                    corporate_actions_by_code[code] = {}
                else:
                    df_bar = bars_by_code[code]
                    if df_bar.empty:
                        corporate_actions_by_code[code] = {}
                    else:
                        need_infer_codes.append(code)

        if need_infer_codes:
            import os
            import pickle
            import sys
            import threading

            use_fork_ca = (
                os.name == "posix"
                and hasattr(os, "fork")
                and len(need_infer_codes) >= 24
                and threading.active_count() == 1
                and "lightgbm" not in sys.modules
                and os.environ.get("ASTOCK_DISABLE_FORK_NORM") != "1"
            )
            inferred_results: dict[str, list[CorporateAction]] | None = None
            if use_fork_ca:
                n_w = min(8, max(2, (os.cpu_count() or 4) - 2))
                buckets: list[list[str]] = [[] for _ in range(n_w)]
                for idx_c, c in enumerate(need_infer_codes):
                    buckets[idx_c % n_w].append(c)
                buckets = [b for b in buckets if b]
                pipes: list[tuple[int, int]] = []
                pids: list[int] = []
                try:
                    for b in buckets[:-1]:
                        r_fd, w_fd = os.pipe()
                        pid = os.fork()
                        if pid == 0:
                            os.close(r_fd)
                            try:
                                part = {c: infer_corporate_actions_from_bars(c, bars_by_code[c]) for c in b}
                                payload = pickle.dumps(part, protocol=pickle.HIGHEST_PROTOCOL)
                                with os.fdopen(w_fd, "wb") as wf:
                                    wf.write(payload)
                                os._exit(0)
                            except BaseException:
                                try:
                                    os.close(w_fd)
                                except OSError:
                                    pass
                                os._exit(1)
                        os.close(w_fd)
                        pipes.append((pid, r_fd))
                        pids.append(pid)
                    merged_inf: dict[str, list[CorporateAction]] = {
                        c: infer_corporate_actions_from_bars(c, bars_by_code[c]) for c in buckets[-1]
                    }
                    ok_all = True
                    for pid, r_fd in pipes:
                        with os.fdopen(r_fd, "rb") as rf:
                            raw_bytes = rf.read()
                        _, st = os.waitpid(pid, 0)
                        if st == 0 and raw_bytes:
                            merged_inf.update(pickle.loads(raw_bytes))
                        else:
                            ok_all = False
                    pids.clear()
                    if ok_all:
                        inferred_results = merged_inf
                except Exception:
                    inferred_results = None
                finally:
                    for pid in pids:
                        try:
                            os.waitpid(pid, 0)
                        except ChildProcessError:
                            pass

            if inferred_results is None:
                for code in need_infer_codes:
                    inferred = infer_corporate_actions_from_bars(code, bars_by_code[code])
                    corporate_actions_by_code[code] = merge_corporate_actions(inferred, [])
            else:
                from astock_quant.data.corporate_actions import _INFER_CA_CACHE

                for code in need_infer_codes:
                    inferred = inferred_results.get(code, [])
                    corporate_actions_by_code[code] = merge_corporate_actions(inferred, [])
                    # Populate parent process cache so engine._infer_actions_map hits cache
                    df_bar = bars_by_code[code]
                    if len(df_bar) >= 2:
                        rc_a = df_bar["raw_close"].to_numpy(dtype=float, copy=False)
                        ac_a = df_bar["adj_close"].to_numpy(dtype=float, copy=False)
                        td_a = df_bar["trade_date"].to_numpy()
                        ck = (
                            code, True, len(df_bar), str(td_a[0]), str(td_a[-1]),
                            float(rc_a[0]), float(rc_a[-1]), float(ac_a[0]), float(ac_a[-1]),
                        )
                        _INFER_CA_CACHE[ck] = list(inferred)
        instruments_by_code = self.db.get_instruments_batch(item_codes)
        fee_cfg: FeeConfig = self.ledger.get_account_fees(account_for_fees)
        capital = (
            float(initial_capital)
            if initial_capital is not None
            else self.config.get_account_config(account_for_fees).initial_capital
        )
        return (
            items,
            bars_by_code,
            bench_df,
            style_benchmark_dfs,
            corporate_actions_by_code,
            instruments_by_code,
            fee_cfg,
            capital,
        )

    def _load_pit_snapshots(
        self,
        *,
        use_pit_snapshots: bool = True,
        end_date: str | None = None,
    ) -> dict[str, dict[str, Any]] | None:
        if not use_pit_snapshots:
            return None
        snaps = self.db.list_universe_snapshots_range(end_date=end_date)
        return snaps or None

    def _load_pit_financials_if_needed(
        self,
        item_codes: list[str],
        scoring_mode: str | None = None,
    ) -> list[dict[str, object]] | None:
        if not hasattr(self.db, "list_pit_financials"):
            return None
        eff_cfg = self.config.resolve_effective_config(scoring_mode)
        fund_w = float(getattr(eff_cfg.strategy.weights, "fundamental_quality", 0.0))
        need_pit = (
            bool(eff_cfg.universe.use_float_mv_neutralize)
            or fund_w > 0.0
            or eff_cfg.strategy.scoring_mode == "alpha_ml"
        )
        if not need_pit:
            return None
        rows = self.db.list_pit_financials(codes=item_codes)
        return rows or None

    def _load_earnings_forecasts_if_needed(
        self,
        item_codes: list[str],
        scoring_mode: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, object]] | None:
        if not hasattr(self.db, "list_pit_earnings_forecasts"):
            return None
        eff_cfg = self.config.resolve_effective_config(scoring_mode)
        active_fac_map = getattr(eff_cfg.strategy, "active_factors", None) or {}
        need_ef = any(
            "earnings_surprise_pos" in (facs or [])
            for facs in active_fac_map.values()
        )
        if not need_ef:
            return None
        rows = self.db.list_pit_earnings_forecasts(codes=item_codes, end_announce_date=end_date)
        return rows or None

    def _collect_pit_delisted_codes(
        self,
        pit_snaps: dict[str, dict[str, Any]] | None,
    ) -> list[str]:
        if not pit_snaps:
            return []
        snap_codes: set[str] = set()
        for members in pit_snaps.values():
            snap_codes.update(members.keys())
        if not snap_codes:
            return []
        delisted_inst = [
            m.code
            for m in self.db.list_instruments()
            if m.delist_date and m.code in snap_codes
        ]
        if not delisted_inst:
            return []
        bar_codes = set(self.db.list_bar_codes())
        return sorted(c for c in delisted_inst if c in bar_codes)

    def _prepare_backtest_context(
        self,
        *,
        start_date: str | None,
        end_date: str | None,
        initial_capital: float | None,
        profile_name: str | None,
        account_for_fees: str,
        codes: list[str] | None,
        use_pit_snapshots: bool,
        scoring_mode: str | None = None,
        empty_error_msg: str = "自选池为空，无法运行回测。",
    ) -> dict[str, Any]:
        pit_snaps = self._load_pit_snapshots(use_pit_snapshots=use_pit_snapshots, end_date=end_date)
        extra_pit_codes = (
            self._collect_pit_delisted_codes(pit_snaps)
            if (use_pit_snapshots and not codes and pit_snaps)
            else None
        )
        (
            items,
            bars_by_code,
            bench_df,
            style_benchmark_dfs,
            corporate_actions_by_code,
            instruments_by_code,
            fee_cfg,
            capital,
        ) = self._load_backtest_inputs(
            codes=codes,
            account_for_fees=account_for_fees,
            initial_capital=initial_capital,
            empty_error_msg=empty_error_msg,
            extra_pit_codes=extra_pit_codes,
        )
        item_codes = [it.code for it in items]
        pit_fin = self._load_pit_financials_if_needed(item_codes, scoring_mode=scoring_mode)
        earnings_fc = self._load_earnings_forecasts_if_needed(
            item_codes, scoring_mode=scoring_mode, end_date=end_date
        )
        return {
            "items": items,
            "bars_by_code": bars_by_code,
            "benchmark_df": bench_df,
            "start_date": start_date or self.config.backtest.default_start_date,
            "end_date": end_date,
            "initial_capital": capital,
            "profile_name": profile_name or self.config.strategy.active_profile,
            "fee_config": fee_cfg,
            "style_benchmark_dfs": style_benchmark_dfs,
            "corporate_actions_by_code": corporate_actions_by_code,
            "instruments_by_code": instruments_by_code,
            "pit_snapshots": pit_snaps,
            "pit_financials": pit_fin,
            "earnings_forecasts": earnings_fc,
        }

    def _make_backtest_engine(self) -> Any:
        from astock_quant.backtest.engine import BacktestEngine

        status_history = self.db.list_security_status_history() or None
        industry_history = self.db.list_industry_history() or None
        ds_hash = str(self.db.compute_current_data_version().get("dataset_hash") or "") or None
        return BacktestEngine(
            self.config,
            security_status_history=status_history,
            industry_history=industry_history,
            dataset_hash=ds_hash,
        )

    def _is_etf_rotation_mode(self, scoring_mode: str | None) -> bool:
        if scoring_mode and str(scoring_mode).strip():
            return str(scoring_mode).strip().lower() == "etf_rotation"
        eff = (
            str(getattr(self, "strategy_key", "") or "").strip()
            or str(self.config.strategy.scoring_mode or "").strip()
        ).lower()
        return eff == "etf_rotation"

    def run_backtest(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        scoring_mode: str | None = None,
        enable_intraday_stop: bool | None = None,
        use_pit_snapshots: bool = True,
        etf_overrides: dict[str, Any] | None = None,
        use_splice: bool = False,
        with_stress: bool = True,
    ) -> BacktestResult:
        if self._is_etf_rotation_mode(scoring_mode):
            from astock_quant.services.etf_research_adapter import run_etf_backtest_adapter

            return run_etf_backtest_adapter(
                self,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=profile_name,
                etf_overrides=etf_overrides,
                use_splice=use_splice,
                with_stress=with_stress,
            )
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
        )
        return self._make_backtest_engine().run(
            **ctx,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
            enable_intraday_stop=enable_intraday_stop,
        )

    def run_layered_attribution_backtest(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        scoring_mode: str | None = None,
        enable_intraday_stop: bool | None = None,
        use_pit_snapshots: bool = True,
    ) -> Any:
        """Run 3-layer attribution backtest (L1_SIGNAL -> L2_RISK_OVERLAY -> L3_EXECUTION_NET) (P2-1)."""
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
        )
        return self._make_backtest_engine().run_layered_attribution_backtest(
            **ctx,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
            enable_intraday_stop=enable_intraday_stop,
        )

    def compare_scoring_modes(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        enable_intraday_stop: bool | None = None,
        use_pit_snapshots: bool = True,
    ) -> tuple[BacktestResult, BacktestResult]:
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
        )
        return self._make_backtest_engine().compare_scoring_modes(
            **ctx,
            fill_mode=fill_mode,
            enable_intraday_stop=enable_intraday_stop,
        )

    def compare_fill_modes(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        scoring_mode: str | None = None,
        enable_intraday_stop: bool | None = None,
        use_pit_snapshots: bool = True,
    ) -> tuple[BacktestResult, BacktestResult]:
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
        )
        return self._make_backtest_engine().compare_fill_modes(
            **ctx,
            scoring_mode=scoring_mode,
            enable_intraday_stop=enable_intraday_stop,
        )

    def compare_execution_modes(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        scoring_mode: str | None = None,
        use_pit_snapshots: bool = True,
        etf_overrides: dict[str, Any] | None = None,
        use_splice: bool = False,
        progress_cb: Any = None,
    ) -> ExecutionGapComparison:
        if self._is_etf_rotation_mode(scoring_mode):
            from astock_quant.services.etf_research_adapter import (
                compare_etf_execution_modes_adapter,
            )

            return compare_etf_execution_modes_adapter(
                self,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                profile_name=profile_name,
                etf_overrides=etf_overrides,
                use_splice=use_splice,
                progress_cb=progress_cb,
            )
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
            empty_error_msg="自选池为空，无法运行执行差距对照。",
        )
        return self._make_backtest_engine().compare_execution_modes(
            **ctx,
            scoring_mode=scoring_mode,
        )

    def run_walk_forward(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        train_days: int = 252,
        test_days: int = 126,
        step_days: int = 126,
        window_mode: str = "expanding",
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        scoring_mode: str | None = None,
        enable_intraday_stop: bool | None = None,
        use_pit_snapshots: bool = True,
        etf_overrides: dict[str, Any] | None = None,
        use_splice: bool = False,
        progress_cb: Any = None,
    ) -> WalkForwardResult:
        if self._is_etf_rotation_mode(scoring_mode):
            from astock_quant.services.etf_research_adapter import run_etf_walk_forward_adapter

            return run_etf_walk_forward_adapter(
                self,
                start_date=start_date,
                end_date=end_date,
                train_days=train_days,
                test_days=test_days,
                step_days=step_days,
                window_mode=window_mode,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=profile_name,
                etf_overrides=etf_overrides,
                use_splice=use_splice,
                progress_cb=progress_cb,
            )
        from astock_quant.research.validation import run_walk_forward_validation

        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
            empty_error_msg="自选池为空，无法运行 Walk-Forward 滚动验证。",
        )
        cur_ver = self.db.compute_current_data_version()
        ds_hash = str(cur_ver.get("dataset_hash") or "")
        trial_count = max(1, int(self.db.count_experiments(dataset_hash=ds_hash)))
        return run_walk_forward_validation(
            **ctx,
            config=self.config,
            train_days=train_days,
            test_days=test_days,
            step_days=step_days,
            window_mode=window_mode,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
            enable_intraday_stop=enable_intraday_stop,
            trial_count=trial_count,
        )

    def run_sensitivity_check(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        scoring_mode: str | None = None,
        codes: list[str] | None = None,
        use_pit_snapshots: bool = True,
        sweep_preset: str = "core_sat_ratio",
        etf_overrides: dict[str, Any] | None = None,
        use_splice: bool = False,
        progress_cb: Any = None,
    ) -> list[dict[str, Any]]:
        if self._is_etf_rotation_mode(scoring_mode):
            from astock_quant.services.etf_research_adapter import run_etf_sensitivity_adapter

            return run_etf_sensitivity_adapter(
                self,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                sweep_preset=sweep_preset,
                etf_overrides=etf_overrides,
                use_splice=use_splice,
                progress_cb=progress_cb,
            )
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
            empty_error_msg="自选池为空，无法运行参数敏感性检查。",
        )
        return self._make_backtest_engine().run_parameter_sensitivity(
            **ctx,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
        )

    def run_slippage_stress(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        scoring_mode: str | None = None,
        codes: list[str] | None = None,
        use_pit_snapshots: bool = True,
        multipliers: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 3.0),
    ) -> list[SlippageStressPoint]:
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
            empty_error_msg="自选池为空，无法运行滑点压力曲线测试。",
        )
        return self._make_backtest_engine().run_slippage_stress_curve(
            **ctx,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
            multipliers=multipliers,
        )

    def run_l3_robustness_audit(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        scoring_mode: str | None = None,
        codes: list[str] | None = None,
        use_pit_snapshots: bool = True,
        slippage_multipliers: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0, 3.0),
    ) -> L3RobustnessResult:
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
            empty_error_msg="自选池为空，无法运行 L3 鲁棒性审计。",
        )
        return self._make_backtest_engine().run_l3_robustness_audit(
            **ctx,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
            slippage_multipliers=slippage_multipliers,
        )

    def run_factor_lab(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        scoring_mode: str | None = None,
        codes: list[str] | None = None,
        account_for_fees: str = "paper",
        top_k: int | None = None,
        include_zoo: bool = False,
        use_pit_snapshots: bool = True,
        check_data_audit: bool = True,
    ) -> FactorLabResult:
        items = self.list_watchlist(enabled_only=True)
        if codes:
            wanted = {normalize_code(c) for c in codes}
            items = [i for i in items if i.code in wanted]
        if not items:
            raise ValueError("自选池为空，无法运行因子检验。")

        _, bench_codes = self._collect_benchmark_codes(items)
        item_codes = [it.code for it in items]
        all_bars = self.db.get_bars_batch_df([*bench_codes, *item_codes])
        benchmark_dfs = {bc: all_bars.get(bc, pd.DataFrame()) for bc in bench_codes}
        bars_by_code = {it.code: all_bars.get(it.code, pd.DataFrame()) for it in items}
        instruments_by_code = self.db.get_instruments_batch(item_codes)
        fee_cfg = self.ledger.get_account_fees(account_for_fees)
        eff_mode = scoring_mode or self.config.strategy.scoring_mode
        pit_snaps = self._load_pit_snapshots(use_pit_snapshots=use_pit_snapshots, end_date=end_date)
        pit_fin = self._load_pit_financials_if_needed(item_codes, scoring_mode=eff_mode)
        earnings_fc = self._load_earnings_forecasts_if_needed(item_codes, scoring_mode=eff_mode, end_date=end_date)
        ca_by_code: dict[str, dict[str, CorporateAction]] | None = None
        if pit_fin is not None:
            ca_batch = self.db.list_corporate_actions_batch(item_codes)
            ca_by_code = {
                item.code: (
                    {a.ex_date: a for a in ca_batch[item.code]}
                    if ca_batch.get(item.code)
                    else self._get_merged_corporate_actions(item.code, bars_by_code[item.code])
                )
                for item in items
            }
        audit_error_count: int | None = None
        if check_data_audit and hasattr(self, "audit_data_quality"):
            audit_report = self.audit_data_quality()
            audit_error_count = sum(1 for iss in audit_report.issues if iss.severity == "ERROR")
        return run_factor_research(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_dfs=benchmark_dfs,
            config=self.config,
            start_date=start_date or self.config.backtest.default_start_date,
            end_date=end_date,
            scoring_mode=eff_mode,
            instruments_by_code=instruments_by_code,
            fee_config=fee_cfg,
            top_k=top_k,
            include_zoo=include_zoo,
            pit_snapshots=pit_snaps,
            pit_financials=pit_fin,
            corporate_actions_by_code=ca_by_code,
            earnings_forecasts=earnings_fc,
            data_audit_error_count=audit_error_count,
        )

    def _resolve_current_config_content_hash(self) -> str:
        existing = str(getattr(self, "release_content_hash", "") or "").strip()
        if existing:
            return existing
        try:
            from astock_quant.storage.releases import (
                ReleaseRepository,
                compute_release_content_hash,
            )

            repo = ReleaseRepository(self.db)
            if getattr(self, "is_draft", False):
                draft = repo.get_draft()
                return compute_release_content_hash(
                    draft.strategy_json,
                    draft.profiles_json,
                    draft.universe_spec_json,
                    draft.resolved_universe_json,
                )
            active = repo.get_active_release()
            return str(active.content_hash or "")
        except Exception:
            return ""

    def save_experiment(
        self,
        res: BacktestResult,
        *,
        tag: str = "",
        split_type: str = "full",
        notes: str = "",
        extra_params: dict[str, Any] | None = None,
    ) -> ExperimentRecord:
        cur_ver = self.db.compute_current_data_version()
        ds_hash = str(cur_ver.get("dataset_hash") or "")
        eff_tag = tag.strip() or format_experiment_tag("bt", ds_hash, res.scoring_mode, res.fill_mode)
        trial_count = self.db.count_experiments(dataset_hash=ds_hash) + 1
        data_ver = self.db.save_data_version({"experiment_tag": eff_tag, "split_type": split_type})
        rec = build_experiment_record(
            res=res,
            config=self.config,
            tag=eff_tag,
            split_type=split_type,
            trial_count=trial_count,
            notes=notes,
            data_version=data_ver,
            config_content_hash=self._resolve_current_config_content_hash(),
            extra_params=extra_params,
        )
        return self.db.save_experiment(rec)

    def save_walk_forward_experiment(
        self,
        wf: WalkForwardResult,
        *,
        tag: str = "",
        notes: str = "",
        extra_params: dict[str, Any] | None = None,
    ) -> ExperimentRecord:
        """Persist stitched OOS walk-forward metrics + DSR as a `walk_forward` experiment."""
        from astock_quant.research.experiments import build_walk_forward_experiment_record

        cur_ver = self.db.compute_current_data_version()
        ds_hash = str(cur_ver.get("dataset_hash") or "")
        eff_tag = tag.strip() or format_experiment_tag("wf", ds_hash, wf.scoring_mode, wf.fill_mode)
        trial_count = self.db.count_experiments(dataset_hash=ds_hash) + 1
        data_ver = self.db.save_data_version({"experiment_tag": eff_tag, "split_type": "walk_forward"})
        rec = build_walk_forward_experiment_record(
            wf=wf,
            config=self.config,
            tag=eff_tag,
            trial_count=trial_count,
            notes=notes,
            data_version=data_ver,
            config_content_hash=self._resolve_current_config_content_hash(),
            extra_params=extra_params,
        )
        return self.db.save_experiment(rec)

    def build_release_evidence_pack(
        self,
        *,
        source: str = "draft",
        draft_id: str = "default",
        strategy_key: str | None = None,
        release_id: int | None = None,
        experiment_id: int | None = None,
        account: str = "paper",
        start_date: str | None = None,
        end_date: str | None = None,
        min_soak_days: int = 20,
        gate_summaries: dict[str, dict[str, Any]] | None = None,
    ) -> ReleaseEvidencePack:
        """Build a read-only L5 ReleaseEvidencePack with Paper Soak & Fail-Closed L5 Gate."""
        from astock_quant.research.evidence_pack import (
            build_release_evidence_pack as _build_pack,
        )

        return _build_pack(
            self,
            source=source,
            draft_id=draft_id,
            strategy_key=strategy_key,
            release_id=release_id,
            experiment_id=experiment_id,
            account=account,
            start_date=start_date,
            end_date=end_date,
            min_soak_days=min_soak_days,
            gate_summaries=gate_summaries,
        )

    def list_experiments(
        self,
        limit: int = 50,
        split_type: str | None = None,
        dataset_hash: str | None = None,
        current_dataset_only: bool = False,
    ) -> list[ExperimentRecord]:
        eff_hash = dataset_hash
        if current_dataset_only and eff_hash is None:
            eff_hash = str(self.db.compute_current_data_version().get("dataset_hash") or "") or None
        return self.db.list_experiments(limit=limit, split_type=split_type, dataset_hash=eff_hash)

    def get_global_bar_date_range(self) -> tuple[str | None, str | None]:
        """Return the earliest and latest local daily-bar dates."""
        return self.db.get_global_bar_date_range()

    def get_current_dataset_hash(self) -> str:
        """Return the deterministic dataset hash of the current local market dataset."""
        cur_ver = self.db.compute_current_data_version()
        return str(cur_ver.get("dataset_hash") or "")

    def delete_experiment(self, exp_id: int) -> bool:
        return self.db.delete_experiment(exp_id)

    # ---------- Strategy Evaluation System (Phase 1 & Phase 2) ----------

    def run_cscv_pbo(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        scoring_mode: str | None = None,
        codes: list[str] | None = None,
        use_pit_snapshots: bool = True,
        n_splits: int = 8,
        max_combinations: int = 1000,
    ) -> Any:
        """Phase 1.1: Run CSCV / Probability of Backtest Overfitting (PBO) audit."""
        from astock_quant.research.evaluation import run_cscv_pbo_backtest

        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
            empty_error_msg="自选池为空，无法运行 CSCV/PBO 过拟合检验。",
        )
        return run_cscv_pbo_backtest(
            self._make_backtest_engine(),
            **ctx,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
            n_splits=n_splits,
            max_combinations=max_combinations,
        )

    def run_capacity_estimation(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        scoring_mode: str | None = None,
        codes: list[str] | None = None,
        use_pit_snapshots: bool = True,
        capital_tiers: list[float] | tuple[float, ...] | None = None,
        impact_coeff: float = 0.5,
        max_adv_participation_limit: float = 0.10,
    ) -> Any:
        """Phase 1.2: Estimate square-root market impact drag and capital capacity ceiling."""
        from astock_quant.research.evaluation import estimate_strategy_capacity

        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            scoring_mode=scoring_mode,
            empty_error_msg="自选池为空，无法运行策略容量与冲击成本估算。",
        )
        res = self._make_backtest_engine().run(
            **ctx,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
        )
        return estimate_strategy_capacity(
            res,
            ctx["bars_by_code"],
            capital_tiers=capital_tiers,
            impact_coeff=impact_coeff,
            max_adv_participation_limit=max_adv_participation_limit,
        )

    def run_multi_strategy_evaluation(
        self,
        *,
        strategy_keys: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        use_pit_snapshots: bool = True,
    ) -> Any:
        """Phase 2.1: Evaluate multi-strategy correlation, tail correlation, marginal alpha & weights."""
        from astock_quant.research.evaluation import evaluate_multi_strategy_portfolio

        all_models, model_labels = self.list_alpha_models(factor_lab_only=False)
        keys = [str(k).strip() for k in (strategy_keys or all_models) if str(k).strip()]
        keys = list(dict.fromkeys(keys))
        if len(keys) < 2:
            raise ValueError("多策略评估至少需要 2 个不同的策略标识（例如 alpha_static_pit 与 alpha_ml）。")

        results_map: dict[str, BacktestResult] = {}
        if set(keys) == {"alpha_static_pit", "alpha_ml"} and len(keys) == 2:
            res_pit, res_ml = self.compare_scoring_modes(
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=profile_name,
                account_for_fees=account_for_fees,
                codes=codes,
                use_pit_snapshots=use_pit_snapshots,
            )
            results_map["alpha_static_pit"] = res_pit
            results_map["alpha_ml"] = res_ml
            ordered_results = {k: results_map[k] for k in keys}
        else:
            ordered_results = {}
            for sk in keys:
                ordered_results[sk] = self.run_backtest(
                    start_date=start_date,
                    end_date=end_date,
                    initial_capital=initial_capital,
                    fill_mode=fill_mode,
                    profile_name=profile_name,
                    account_for_fees=account_for_fees,
                    codes=codes,
                    scoring_mode=sk,
                    use_pit_snapshots=use_pit_snapshots,
                )

        return evaluate_multi_strategy_portfolio(
            ordered_results,
            labels=model_labels,
        )

    def run_paper_drift_monitor(
        self,
        *,
        account: str = "paper",
        start_date: str | None = None,
        end_date: str | None = None,
        fill_mode: str = "next_open",
        profile_name: str | None = None,
        scoring_mode: str | None = None,
        use_pit_snapshots: bool = True,
    ) -> Any:
        """Phase 2.2: Compare paper account NAV against shadow next_open backtest for drift & decay."""
        from astock_quant.models import PaperDriftMonitorResult
        from astock_quant.research.evaluation import evaluate_paper_drift_and_decay

        acct_row = self.db.get_account(account)
        if acct_row is None:
            raise ValueError(f"模拟盘账户不存在: {account!r}")

        eff_strategy = (
            scoring_mode
            or acct_row.get("strategy_key")
            or self.config.strategy.scoring_mode
        )
        eff_profile = (
            profile_name
            or acct_row.get("profile_name")
            or self.config.strategy.active_profile
        )
        assumed_slip_bps = float(self.config.backtest.slippage_rate) * 10000.0

        nav_df = self.db.list_nav(account)
        if nav_df is not None and not nav_df.empty:
            nav_df = nav_df.copy()
            nav_df["trade_date"] = nav_df["trade_date"].astype(str)
            if start_date:
                nav_df = nav_df[nav_df["trade_date"] >= start_date]
            if end_date:
                nav_df = nav_df[nav_df["trade_date"] <= end_date]

        if nav_df is None or len(nav_df) < 2:
            return PaperDriftMonitorResult(
                account=account,
                strategy_key=str(eff_strategy),
                profile_name=str(eff_profile),
                fill_mode=fill_mode,
                aligned_days=0 if nav_df is None else len(nav_df),
                assumed_slippage_bps=round(assumed_slip_bps, 2),
                status="INSUFFICIENT_DATA",
                summary=f"模拟盘账户 {account} 净值记录不足 2 个交易日，暂无法计算实盘漂移。",
            )

        eff_start = str(nav_df["trade_date"].iloc[0])
        eff_end = str(nav_df["trade_date"].iloc[-1])
        init_cap = float(acct_row.get("initial_capital") or nav_df["total_equity"].iloc[0] or 100000.0)

        shadow_bt = self.run_backtest(
            start_date=eff_start,
            end_date=eff_end,
            initial_capital=init_cap,
            fill_mode=fill_mode,
            profile_name=str(eff_profile),
            account_for_fees=account,
            scoring_mode=str(eff_strategy),
            use_pit_snapshots=use_pit_snapshots,
        )

        shortfall = None
        if hasattr(self, "compute_execution_shortfall"):
            try:
                shortfall = self.compute_execution_shortfall(
                    account=account,
                    start_date=eff_start,
                    end_date=eff_end,
                    mode=None,
                )
            except Exception:
                shortfall = None

        return evaluate_paper_drift_and_decay(
            account=account,
            strategy_key=str(eff_strategy),
            profile_name=str(eff_profile),
            fill_mode=fill_mode,
            paper_nav_df=nav_df,
            shadow_backtest=shadow_bt,
            shortfall_report=shortfall,
            assumed_slippage_bps=assumed_slip_bps,
        )
