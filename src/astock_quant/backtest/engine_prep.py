from __future__ import annotations

from bisect import bisect_left, bisect_right
from itertools import repeat
import math
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.backtest.prepared_data import (
    _BenchArrays,
    _PreparedBacktestData,
    _SymbolArrays,
    _build_bench_arrays,
    _build_symbol_arrays,
    _infer_actions_map,
    _merge_actions_map,
    _one_way_cost_rate,
    _prepare_backtest_symbol_fast,
    _prepare_indicator_df,
    _to_float_array,
)
from astock_quant.config import AppConfig, FeeConfig
from astock_quant.data.symbol import (
    default_style_benchmark,
    normalize_code,
    resolve_slippage_rate,
)
from astock_quant.models import (
    CorporateAction,
    InstrumentMeta,
    OrderSide,
    SecurityStatusRecord,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.strategy.pipeline import DecisionPipeline


class BacktestPrepMixin:
    """Data preparation, panel score caching, and comparison curve builders for BacktestEngine."""

    config: AppConfig
    _default_industry_history: list[dict[str, str]] | None

    def _prepare_data(
        self,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        start_date: str,
        end_date: str | None,
        style_benchmark_dfs: dict[str, pd.DataFrame] | None = None,
        corporate_actions_by_code: dict[str, dict[str, CorporateAction]] | None = None,
    ) -> _PreparedBacktestData:
        normalized_lookup: dict[str, pd.DataFrame] = {}
        for k, v in bars_by_code.items():
            normalized_lookup[k] = v
            try:
                normalized_lookup.setdefault(normalize_code(k), v)
            except ValueError:
                pass

        normalized_ca_lookup: dict[str, dict[str, CorporateAction]] = {}
        for k, v in (corporate_actions_by_code or {}).items():
            normalized_ca_lookup[k] = v
            try:
                normalized_ca_lookup.setdefault(normalize_code(k), v)
            except ValueError:
                pass

        symbol_dfs: dict[str, pd.DataFrame] = {}
        symbol_date_to_pos: dict[str, dict[str, int]] = {}
        symbol_dates: dict[str, list[str]] = {}
        symbol_arrays: dict[str, _SymbolArrays] = {}
        corporate_actions: dict[str, dict[str, CorporateAction]] = {}
        all_dates: set[str] = set()

        for item in items:
            raw_df = bars_by_code.get(item.code)
            if raw_df is None:
                raw_df = normalized_lookup.get(item.code)
            ind_df, ma20_arr, ma60_arr, atr_raw_arr = _prepare_backtest_symbol_fast(raw_df)
            symbol_dfs[item.code] = ind_df
            if not ind_df.empty:
                dates = ind_df["trade_date"].tolist()
                d2p = {d: idx for idx, d in enumerate(dates)}
                symbol_dates[item.code] = dates
                symbol_date_to_pos[item.code] = d2p
                all_dates.update(dates)
            else:
                dates = []
                d2p = {}
                symbol_dates[item.code] = dates
                symbol_date_to_pos[item.code] = d2p

            explicit_ca = normalized_ca_lookup.get(item.code)
            has_provider_ca = bool(
                explicit_ca and any(a.source == "provider" for a in explicit_ca.values())
            )
            if has_provider_ca and explicit_ca is not None:
                ca_map = {
                    dt: act
                    for dt, act in explicit_ca.items()
                    if act.source in ("provider", "manual")
                }
            else:
                inferred_ca = _infer_actions_map(item.code, ind_df)
                ca_map = _merge_actions_map(inferred_ca, explicit_ca)
            corporate_actions[item.code] = ca_map
            symbol_arrays[item.code] = _build_symbol_arrays(
                df=ind_df,
                dates=dates,
                date_to_pos=d2p,
                ca_map=ca_map,
                limit_pct=item.limit_pct,
                ma20_in=ma20_arr,
                ma60_in=ma60_arr,
                atr_raw_in=atr_raw_arr,
            )

        bench_ind = _prepare_indicator_df(benchmark_df)
        bench_dates = bench_ind["trade_date"].tolist() if not bench_ind.empty else []
        all_dates.update(bench_dates)

        primary_bm = normalize_code(self.config.market.benchmark_code, is_index=True)
        style_bench_dfs: dict[str, pd.DataFrame] = {primary_bm: bench_ind}
        style_bench_dates: dict[str, list[str]] = {primary_bm: bench_dates}
        bench_arrays: dict[str, _BenchArrays] = {
            primary_bm: _build_bench_arrays(bench_ind, bench_dates)
        }

        for k, sdf in (style_benchmark_dfs or {}).items():
            try:
                norm_k = normalize_code(k, is_index=True)
            except ValueError:
                norm_k = k
            ind_sdf = _prepare_indicator_df(sdf)
            if norm_k == primary_bm and ind_sdf.empty and not bench_ind.empty:
                continue
            s_dates = ind_sdf["trade_date"].tolist() if not ind_sdf.empty else []
            style_bench_dfs[norm_k] = ind_sdf
            style_bench_dates[norm_k] = s_dates
            bench_arrays[norm_k] = _build_bench_arrays(ind_sdf, s_dates)

        item_bm_codes: dict[str, str] = {}
        for item in items:
            raw_bm = (item.benchmark_code or "").strip()
            if raw_bm:
                try:
                    item_bm_codes[item.code] = normalize_code(raw_bm, is_index=True)
                except ValueError:
                    item_bm_codes[item.code] = primary_bm
            else:
                item_bm_codes[item.code] = default_style_benchmark(
                    item.code,
                    item.asset_type,
                    item.name,
                    self.config.market.style_benchmarks,
                )

        calendar = sorted(
            d
            for d in all_dates
            if d >= start_date and (end_date is None or d <= end_date)
        )

        # Precompute aligned daily adj_close return matrix up to end_date for O(1) causal slicing
        all_cal = sorted(d for d in all_dates if end_date is None or d <= end_date)
        all_cal_idx = {d: idx for idx, d in enumerate(all_cal)}
        item_codes = [item.code for item in items]
        return_matrix = np.full((len(all_cal), len(item_codes)), np.nan, dtype=float)

        for col_idx, code in enumerate(item_codes):
            arr = symbol_arrays[code]
            dates = arr.dates
            n_d = len(dates)
            if n_d < 2:
                continue
            adj = arr.adj_close
            prev_adj = adj[:-1]
            cur_adj = adj[1:]
            valid = (cur_adj > 0.0) & (prev_adj > 0.0)
            if not np.any(valid):
                continue
            sub_d = dates[1:]
            c_indices = np.fromiter(
                map(all_cal_idx.get, sub_d, repeat(-1)), dtype=np.intp, count=len(sub_d)
            )
            ok = valid & (c_indices >= 0)
            if np.any(ok):
                return_matrix[c_indices[ok], col_idx] = (cur_adj[ok] / prev_adj[ok]) - 1.0

        # Build preindexed_risk_bars directly from symbol_arrays (exact match to index_bars_for_risk_attribution)
        preindexed_risk_bars: dict[str, tuple[list[str], list[float], dict[str, int]]] = {}
        for code, arr in symbol_arrays.items():
            if not arr.dates:
                continue
            px_arr = np.where(arr.adj_close > 0.0, arr.adj_close, arr.raw_close)
            valid_px = np.isfinite(px_arr) & (px_arr > 0.0)
            if not np.any(valid_px):
                continue
            if np.all(valid_px):
                entry = (arr.dates, px_arr.tolist(), arr.date_to_pos)
            else:
                v_idx = np.flatnonzero(valid_px)
                v_dates = [arr.dates[int(k)] for k in v_idx]
                v_prices = px_arr[v_idx].tolist()
                entry = (v_dates, v_prices, {d: i for i, d in enumerate(v_dates)})
            preindexed_risk_bars[code] = entry
            try:
                preindexed_risk_bars.setdefault(normalize_code(code), entry)
            except ValueError:
                pass

        # Fast vectorized market breadth matching compute_market_breadth_series bit-for-bit
        regime_codes = [it.code for it in items if it.use_market_regime]
        breadth_span = max(1, int(getattr(self.config.strategy, "regime_breadth_ema_span", 3)))
        reg_valid_codes = [
            c
            for c in regime_codes
            if (c in symbol_dfs)
            and (not symbol_dfs[c].empty)
            and ("adj_close" in symbol_dfs[c].columns)
        ]
        if not reg_valid_codes:
            breadth_df = pd.DataFrame(columns=["breadth_ma20", "breadth_ma60", "breadth_ma20_chg5"])
        else:
            full_dates = sorted(all_dates)
            full_date_map = {d: i for i, d in enumerate(full_dates)}
            n_full = len(full_dates)
            n_reg = len(reg_valid_codes)
            close_mat = np.full((n_full, n_reg), np.nan, dtype=float)
            for r_col, r_code in enumerate(reg_valid_codes):
                r_arr = symbol_arrays[r_code]
                if not r_arr.dates:
                    continue
                pos_idx = np.fromiter(
                    map(full_date_map.__getitem__, r_arr.dates),
                    dtype=np.intp,
                    count=len(r_arr.dates),
                )
                ac_v = _to_float_array(symbol_dfs[r_code], "adj_close")
                close_mat[pos_idx, r_col] = ac_v
            has_any_reg = np.any(np.isfinite(close_mat), axis=1)
            if not np.all(has_any_reg):
                close_mat = close_mat[has_any_reg]
                reg_dates = [full_dates[int(k)] for k in np.flatnonzero(has_any_reg)]
            else:
                reg_dates = full_dates
            reg_idx = pd.Index(reg_dates, name="trade_date")
            close_df_b = pd.DataFrame(close_mat, index=reg_idx)
            ma20_b = close_df_b.rolling(window=20, min_periods=20).mean().to_numpy(dtype=float, copy=False)
            ma60_b = close_df_b.rolling(window=60, min_periods=60).mean().to_numpy(dtype=float, copy=False)
            fin_m = np.isfinite(close_mat)
            ok20 = fin_m & np.isfinite(ma20_b)
            den20 = np.sum(ok20, axis=1)
            num20 = np.sum(ok20 & (close_mat > ma20_b), axis=1)
            raw_b20_arr = np.where(den20 > 0, num20 / np.where(den20 > 0, den20, 1), np.nan)
            ok60 = fin_m & np.isfinite(ma60_b)
            den60 = np.sum(ok60, axis=1)
            num60 = np.sum(ok60 & (close_mat > ma60_b), axis=1)
            raw_b60_arr = np.where(den60 > 0, num60 / np.where(den60 > 0, den60, 1), np.nan)
            raw_b20 = pd.Series(raw_b20_arr, index=reg_idx)
            raw_b60 = pd.Series(raw_b60_arr, index=reg_idx)
            b20 = (
                raw_b20.ewm(span=breadth_span, min_periods=1, adjust=False).mean()
                if breadth_span > 1
                else raw_b20
            )
            b60 = (
                raw_b60.ewm(span=breadth_span, min_periods=1, adjust=False).mean()
                if breadth_span > 1
                else raw_b60
            )
            breadth_df = pd.DataFrame(
                {
                    "breadth_ma20": b20,
                    "breadth_ma60": b60,
                    "breadth_ma20_chg5": b20 - b20.shift(5),
                }
            )

        return _PreparedBacktestData(
            symbol_dfs=symbol_dfs,
            symbol_date_to_pos=symbol_date_to_pos,
            symbol_dates=symbol_dates,
            bench_df=bench_ind,
            bench_dates=bench_dates,
            calendar=calendar,
            style_bench_dfs=style_bench_dfs,
            style_bench_dates=style_bench_dates,
            corporate_actions=corporate_actions,
            item_codes=item_codes,
            all_cal_idx=all_cal_idx,
            return_matrix=return_matrix,
            symbol_arrays=symbol_arrays,
            bench_arrays=bench_arrays,
            item_bm_codes=item_bm_codes,
            preindexed_risk_bars=preindexed_risk_bars,
            breadth_df=breadth_df,
        )

    def _get_or_compute_scores(
        self,
        prepared: _PreparedBacktestData,
        items: list[WatchlistItem],
        scoring_mode: str,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        eff_config: AppConfig | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        industry_history: list[dict[str, str]] | None = None,
    ) -> dict[str, np.ndarray]:
        cfg = eff_config or self.config.resolve_effective_config(scoring_mode)
        w = cfg.strategy.weights
        eff_industry_history = (
            industry_history
            if industry_history is not None
            else self._default_industry_history
        )
        pit_key = (
            (len(pit_snapshots), max(pit_snapshots.keys()))
            if pit_snapshots
            else None
        )
        status_key = len(security_status_history) if security_status_history else 0
        ih_key = len(eff_industry_history) if eff_industry_history else 0
        pit_fin_key = len(pit_financials) if pit_financials else 0
        ef_key = len(earnings_forecasts) if earnings_forecasts else 0
        fam_neut_key = tuple(
            sorted(
                (str(k), float(v))
                for k, v in (getattr(cfg.strategy, "family_neutralize_strength", None) or {}).items()
            )
        )
        active_fac_key = tuple(
            sorted(
                (str(k), tuple(v))
                for k, v in (getattr(cfg.strategy, "active_factors", None) or {}).items()
            )
        )
        mode_ov = (getattr(cfg.strategy, "model_overrides", None) or {}).get(scoring_mode) or {}
        mode_ov_key = tuple(sorted((str(k), repr(v)) for k, v in mode_ov.items()))
        uni_cfg = getattr(cfg, "universe", None)
        cache_key = (
            scoring_mode,
            (
                float(w.trend_quality),
                float(w.tail_stability),
                float(w.volume_price_alpha),
                float(w.pullback_control),
                float(getattr(w, "fundamental_quality", 0.0)),
            ),
            active_fac_key,
            float(getattr(cfg.strategy, "neutralize_strength", 0.70)),
            fam_neut_key,
            int(getattr(cfg.strategy, "alpha_ema_span", 5)),
            int(getattr(cfg.strategy, "icir_lookback_days", 120)),
            bool(getattr(cfg.strategy, "icir_use_neutralized_label", False)),
            mode_ov_key,
            str(getattr(cfg.strategy, "score_calibration", "logistic")),
            float(getattr(uni_cfg, "min_avg_daily_amount", 0.0)) if uni_cfg else 0.0,
            float(getattr(uni_cfg, "liquidity_bottom_pct", 0.0)) if uni_cfg else 0.0,
            bool(getattr(uni_cfg, "use_float_mv_neutralize", True)) if uni_cfg else True,
            pit_key,
            status_key,
            ih_key,
            pit_fin_key,
            ef_key,
            bool(getattr(cfg.strategy, "enable_pit_financial_risk_mask", False)),
            float(getattr(cfg.strategy, "missing_fundamental_penalty", 0.0) or 0.0),
            str(getattr(cfg.strategy, "defensive_etf_scoring_mode", "legacy") or "legacy"),
        )
        with prepared.score_cache_lock:
            cached = prepared.score_cache.get(cache_key)
        if cached is not None:
            return cached

        ts_df: pd.DataFrame | None = None
        score_disk_sig: str | None = None
        if dataset_hash:
            import hashlib
            from astock_quant.strategy.alpha_engine import (
                get_cached_factor_matrix,
                set_cached_factor_matrix,
            )

            score_disk_sig = (
                "total_scores_v1_"
                + hashlib.sha256(f"{cache_key!r}|{len(items)}".encode("utf-8")).hexdigest()[:16]
            )
            cached_ts = get_cached_factor_matrix(dataset_hash, score_disk_sig)
            if cached_ts is not None and "total_scores" in cached_ts:
                ts_df = cached_ts["total_scores"]

        if ts_df is None:
            ca_lists = (
                {c: list(m.values()) for c, m in prepared.corporate_actions.items() if m}
                if pit_financials
                else None
            )
            pipeline = DecisionPipeline.from_config(cfg)
            panel = pipeline.compute_panel_scores(
                items=items,
                bars_by_code=prepared.symbol_dfs,
                benchmark_df=prepared.bench_df,
                instruments_by_code=instruments_by_code,
                scoring_mode=scoring_mode,
                compute_barra=False,
                pit_snapshots=pit_snapshots,
                security_status_history=security_status_history,
                dataset_hash=dataset_hash,
                pit_financials=pit_financials,
                corporate_actions_by_code=ca_lists,
                earnings_forecasts=earnings_forecasts,
                industry_history=eff_industry_history,
                only_total_scores=True,
            )
            ts_df = panel.total_scores
            if dataset_hash and score_disk_sig and not ts_df.empty:
                set_cached_factor_matrix(dataset_hash, score_disk_sig, {"total_scores": ts_df})

        scores_by_code: dict[str, np.ndarray] = {}
        if ts_df.empty:
            for item in items:
                scores_by_code[item.code] = np.zeros(
                    len(prepared.symbol_arrays[item.code].dates), dtype=float
                )
        else:
            ts_vals = ts_df.to_numpy(dtype=float, copy=False)
            ts_date_map = {str(d): i for i, d in enumerate(ts_df.index)}
            ts_col_map = {str(c): i for i, c in enumerate(ts_df.columns)}
            for item in items:
                arr = prepared.symbol_arrays[item.code]
                n = len(arr.dates)
                col_j = ts_col_map.get(item.code)
                if n == 0 or col_j is None:
                    scores_by_code[item.code] = np.zeros(n, dtype=float)
                    continue
                pos = np.fromiter(
                    map(ts_date_map.get, arr.dates, repeat(-1)), dtype=np.intp, count=n
                )
                out = np.zeros(n, dtype=float)
                ok = pos >= 0
                if np.any(ok):
                    vals = ts_vals[pos[ok], col_j]
                    out[ok] = np.where(np.isfinite(vals), vals, 0.0)
                scores_by_code[item.code] = out

        with prepared.score_cache_lock:
            prepared.score_cache[cache_key] = scores_by_code
        return scores_by_code

    def _build_comparison_curves(
        self,
        items: list[WatchlistItem],
        prepared: _PreparedBacktestData,
        fill_mode: str,
        fee_config: FeeConfig,
        slippage_rate: float,
    ) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
        """Compute benchmark_nav, buy_hold_nav, and ma20_nav normalized to 1.0 on calendar[0]."""
        calendar = prepared.calendar
        if not calendar:
            return {}, {}, {}

        n_days = len(calendar)

        # 1. Benchmark NAV (CSI 300 adj_close)
        bench_nav: dict[str, float] = {}
        bench_base: float | None = None
        primary_bm = normalize_code(self.config.market.benchmark_code, is_index=True)
        bench_arr = prepared.bench_arrays.get(primary_bm)
        bench_dates = bench_arr.dates if bench_arr is not None else prepared.bench_dates
        bench_close = bench_arr.close if bench_arr is not None else np.empty(0, dtype=float)
        for d in calendar:
            val: float | None = None
            if bench_dates:
                pos = bisect_right(bench_dates, d) - 1
                if pos >= 0:
                    px = float(bench_close[pos])
                    if px > 0.0:
                        val = px
            if val is not None:
                if bench_base is None:
                    bench_base = val
                bench_nav[d] = val / bench_base
            else:
                bench_nav[d] = 1.0

        # 2 & 3. Equal-weight Buy & Hold NAV + MA20 trend baseline sharing one (n_days, n_act) alignment
        active_items = [item for item in items if len(prepared.symbol_arrays[item.code].dates) > 0]
        n_act = len(active_items)
        if n_act == 0:
            ones = {d: 1.0 for d in calendar}
            return bench_nav, ones, dict(ones)

        first_day = calendar[0]
        last_day = calendar[-1]
        act_arrays = [prepared.symbol_arrays[item.code] for item in active_items]

        prev_adj_close = np.zeros(n_act, dtype=float)
        has_prev_adj = np.zeros(n_act, dtype=bool)
        item_nav = np.ones(n_act, dtype=float)
        in_pos = np.zeros(n_act, dtype=bool)
        prev_signal = np.zeros(n_act, dtype=bool)
        ma_prev_close = np.zeros(n_act, dtype=float)
        buy_cost_arr = np.empty(n_act, dtype=float)
        sell_cost_arr = np.empty(n_act, dtype=float)

        # Pre-align (n_days, n_act) matrices once for both BH and MA20 vectorized stepping
        has_bar_mat = np.zeros((n_days, n_act), dtype=bool)
        adj_c_mat = np.zeros((n_days, n_act), dtype=float)
        adj_o_mat = np.zeros((n_days, n_act), dtype=float)
        ma20_mat = np.full((n_days, n_act), np.nan, dtype=float)
        susp_mat = np.zeros((n_days, n_act), dtype=bool)
        cal_map = {d: i for i, d in enumerate(calendar)}

        for j, (item, arr) in enumerate(zip(active_items, act_arrays)):
            item_slip = resolve_slippage_rate(
                item.code, item.asset_type, item.limit_pct, self.config.backtest
            )
            buy_cost_arr[j] = max(
                0.0, 1.0 - _one_way_cost_rate(item.asset_type, OrderSide.BUY, fee_config, item_slip)
            )
            sell_cost_arr[j] = max(
                0.0, 1.0 - _one_way_cost_rate(item.asset_type, OrderSide.SELL, fee_config, item_slip)
            )
            pos = bisect_right(arr.dates, first_day) - 1
            if pos >= 0:
                adj_c = float(arr.adj_close[pos])
                ma20_val = float(arr.ma20[pos])
                if adj_c > 0.0:
                    prev_adj_close[j] = adj_c
                    has_prev_adj[j] = True
                    ma_prev_close[j] = adj_c
                if adj_c > 0.0 and math.isfinite(ma20_val) and ma20_val > 0.0:
                    prev_signal[j] = adj_c > ma20_val

            # Slice only dates within [first_day, last_day] to skip warmup history
            lo = bisect_left(arr.dates, first_day)
            hi = bisect_right(arr.dates, last_day)
            if lo < hi:
                sub_dates = arr.dates[lo:hi]
                c_indices = np.fromiter(
                    map(cal_map.get, sub_dates, repeat(-1)), dtype=np.intp, count=hi - lo
                )
                valid_c = c_indices >= 0
                if np.all(valid_c):
                    has_bar_mat[c_indices, j] = True
                    adj_c_mat[c_indices, j] = arr.adj_close[lo:hi]
                    adj_o_mat[c_indices, j] = arr.adj_open_or_close[lo:hi]
                    ma20_mat[c_indices, j] = arr.ma20[lo:hi]
                    susp_mat[c_indices, j] = arr.is_exec_suspended[lo:hi]
                elif np.any(valid_c):
                    ci = c_indices[valid_c]
                    src = np.flatnonzero(valid_c) + lo
                    has_bar_mat[ci, j] = True
                    adj_c_mat[ci, j] = arr.adj_close[src]
                    adj_o_mat[ci, j] = arr.adj_open_or_close[src]
                    ma20_mat[ci, j] = arr.ma20[src]
                    susp_mat[ci, j] = arr.is_exec_suspended[src]

        bh_nav: dict[str, float] = {first_day: 1.0}
        cur_bh = 1.0
        for idx in range(1, n_days):
            has_bar = has_bar_mat[idx]
            adj_c = adj_c_mat[idx]
            has_px = has_bar & (adj_c > 0.0)
            ret_mask = has_px & has_prev_adj
            if np.any(ret_mask):
                ret_sum = float(np.sum((adj_c[ret_mask] / prev_adj_close[ret_mask]) - 1.0))
            else:
                ret_sum = 0.0
            ret_cnt = int(
                np.count_nonzero(ret_mask) + np.count_nonzero((~has_bar) & has_prev_adj)
            )
            if np.any(has_px):
                prev_adj_close[has_px] = adj_c[has_px]
                has_prev_adj[has_px] = True
            avg_ret = (ret_sum / float(ret_cnt)) if ret_cnt > 0 else 0.0
            cur_bh *= max(0.0, 1.0 + avg_ret)
            bh_nav[calendar[idx]] = cur_bh

        ma20_nav: dict[str, float] = {first_day: 1.0}

        is_next_open = fill_mode in ("next_open", "next_vwap")
        for idx in range(1, n_days):
            d = calendar[idx]
            has_bar = has_bar_mat[idx]
            adj_c = adj_c_mat[idx]
            adj_o = adj_o_mat[idx]
            ma20_v = ma20_mat[idx]
            tradable = has_bar & (~susp_mat[idx]) & (adj_c > 0.0)

            hold_mask = tradable & in_pos & prev_signal & (ma_prev_close > 0.0)
            if np.any(hold_mask):
                item_nav[hold_mask] *= adj_c[hold_mask] / ma_prev_close[hold_mask]

            enter_mask = tradable & (~in_pos) & prev_signal
            if np.any(enter_mask):
                item_nav[enter_mask] *= buy_cost_arr[enter_mask]
                if is_next_open:
                    ok_o = enter_mask & (adj_o > 0.0)
                    if np.any(ok_o):
                        item_nav[ok_o] *= adj_c[ok_o] / adj_o[ok_o]
                else:
                    ok_p = enter_mask & (ma_prev_close > 0.0)
                    if np.any(ok_p):
                        item_nav[ok_p] *= adj_c[ok_p] / ma_prev_close[ok_p]
                in_pos[enter_mask] = True

            exit_mask = tradable & in_pos & (~prev_signal)
            if np.any(exit_mask):
                if is_next_open:
                    ok_exit = exit_mask & (ma_prev_close > 0.0) & (adj_o > 0.0)
                    if np.any(ok_exit):
                        item_nav[ok_exit] *= adj_o[ok_exit] / ma_prev_close[ok_exit]
                item_nav[exit_mask] *= sell_cost_arr[exit_mask]
                in_pos[exit_mask] = False

            upd_close = has_bar & (adj_c > 0.0)
            if np.any(upd_close):
                ma_prev_close[upd_close] = adj_c[upd_close]

            sig_true = (
                has_bar
                & (adj_c > 0.0)
                & np.isfinite(ma20_v)
                & (ma20_v > 0.0)
                & (adj_c > ma20_v)
            )
            sig_false = has_bar & (~sig_true)
            prev_signal[sig_true] = True
            prev_signal[sig_false] = False

            ma20_nav[d] = float(np.sum(item_nav)) / float(n_act)

        return bench_nav, bh_nav, ma20_nav
