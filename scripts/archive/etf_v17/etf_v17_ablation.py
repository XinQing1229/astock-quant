"""v1.7.0 候选机制单模块消融实验脚本（B0 基准 + A1 / A2 / A3 参数高原测试）。

严格只读 `data/quant.db` 与 `config/etf_strategy.yaml`，不修改任何生产文件或数据库。
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path

import numpy as np

from etf_quant.backtest import BacktestResult, evaluate_gates, run_backtest
from etf_quant.config import EtfStrategyConfig, load_etf_config
from etf_quant.data import MarketDataBundle, load_etf_data_from_sqlite
from etf_quant.engines import (
    CombinedDecision,
    DualEngineCombiner,
    EngineDecision,
    SatelliteMomentumEngine,
    register_etf_engine,
)
from etf_quant.indicators import (
    annualized_volatility_arr,
    momentum_score_arr,
    regression_slope_r2_arr,
    volume_price_flow_arr,
)


@dataclass(frozen=True)
class VariantSpec:
    tag: str
    group: str
    desc: str
    # M1 params
    m1_short_w: float | None = None
    m1_long_win: int = 60
    m1_score_cap: float | None = None
    m1_score_method_override: str | None = None
    # M2 params
    m2_core_ma: int | None = None
    m2_max_breadth: int | None = None  # None = independent of breadth; 0 = 0/6; 1 = <=1/6
    m2_cut_scale: float = 0.5
    # M3 params
    m3_trailing_stop: float | None = None
    m3_cooldown_days: int = 10


class _AblationSatelliteEngine(SatelliteMomentumEngine):
    def __init__(self, cfg: EtfStrategyConfig, spec: VariantSpec) -> None:
        super().__init__(cfg)
        self.spec = spec
        self.peak_price_by_code: dict[str, float] = {}
        self.cooldown_until_idx: dict[str, int] = {}
        self.stop_trigger_count: int = 0

    def reset(self) -> None:
        super().reset()
        self.peak_price_by_code = {}
        self.cooldown_until_idx = {}
        self.stop_trigger_count = 0

    def _update_peaks(self, data: MarketDataBundle, date_idx: int) -> None:
        for code in self.state.held_risk_codes:
            col_i = data._code_to_idx.get(code)
            if col_i is None:
                continue
            px = float(data._adj_close_np[date_idx, col_i])
            if not math.isfinite(px) or px <= 0.0:
                continue
            prev = self.peak_price_by_code.get(code, px)
            self.peak_price_by_code[code] = max(prev, px)

    def _is_trailing_stopped(self, data: MarketDataBundle, date_idx: int, code: str) -> bool:
        th = self.spec.m3_trailing_stop
        if th is None:
            return False
        peak = self.peak_price_by_code.get(code)
        col_i = data._code_to_idx.get(code)
        if not peak or peak <= 0.0 or col_i is None:
            return False
        cur_px = float(data._adj_close_np[date_idx, col_i])
        if not math.isfinite(cur_px) or cur_px <= 0.0:
            return False
        return (cur_px / peak - 1.0) <= -th

    def _compute_m1_raw_score(self, clean_c: np.ndarray) -> float | None:
        spec = self.spec
        if spec.m1_score_method_override:
            sc = momentum_score_arr(
                clean_c,
                method=spec.m1_score_method_override,
                lookback_days=self.sat_cfg.lookback_days,
            )
        elif spec.m1_short_w is not None:
            s1 = regression_slope_r2_arr(clean_c, window=self.sat_cfg.lookback_days)
            s2 = regression_slope_r2_arr(clean_c, window=spec.m1_long_win)
            if s1 is None or s2 is None:
                return None
            sc1 = s1[0] * s1[1]
            sc2 = s2[0] * s2[1]
            sc = spec.m1_short_w * sc1 + (1.0 - spec.m1_short_w) * sc2
        else:
            sc = momentum_score_arr(
                clean_c,
                method=self.sat_cfg.score_method,
                lookback_days=self.sat_cfg.lookback_days,
            )
        if sc is None or not math.isfinite(sc):
            return None
        if spec.m1_score_cap is not None and sc > spec.m1_score_cap:
            sc = spec.m1_score_cap
        return sc

    def _evaluate_pool(
        self,
        data: MarketDataBundle,
        date_idx: int,
        min_adv20: float | None = None,
    ) -> tuple[dict[str, float], dict[str, bool], dict[str, bool], dict[str, float]]:
        use_m1 = (
            self.spec.m1_short_w is not None
            or self.spec.m1_score_cap is not None
            or self.spec.m1_score_method_override is not None
        )
        if not use_m1 and self.spec.m3_trailing_stop is None:
            return super()._evaluate_pool(data, date_idx, min_adv20=min_adv20)

        pool_codes = self.cfg.satellite_pool_codes()
        extra_win = self.spec.m1_long_win if self.spec.m1_short_w is not None else 0
        if self.spec.m1_score_method_override == "composite_20_60":
            extra_win = max(extra_win, 61)
        min_days = max(
            self.cfg.portfolio.min_listing_days,
            self.sat_cfg.lookback_days + 1,
            self.sat_cfg.ma_window,
            extra_win,
        )
        adv_floor = self.sat_cfg.min_adv20_backtest if min_adv20 is None else float(min_adv20)
        amt_np = data._amount_np
        code_to_idx = data._code_to_idx

        raw_mom: dict[str, float] = {}
        raw_vp: dict[str, float] = {}
        trend_ok: dict[str, bool] = {}
        entry_ok: dict[str, bool] = {}
        vols: dict[str, float] = {}

        lookback = self.sat_cfg.lookback_days
        vol_win = self.sat_cfg.vol_window
        ma_win = self.sat_cfg.ma_window
        tf_mode = self.sat_cfg.trend_filter
        vol_factor_mode = self.sat_cfg.volume_factor

        for code in pool_codes:
            if not data.is_eligible_pit(date_idx, code, min_listing_days=min_days):
                continue
            clean_c = data.get_clean_close_prefix(date_idx, code)
            if clean_c is None or len(clean_c) == 0:
                continue
            sc = self._compute_m1_raw_score(clean_c)
            if sc is None:
                continue
            raw_mom[code] = sc

            vol = annualized_volatility_arr(clean_c, vol_win)
            if vol is not None:
                vols[code] = vol

            if tf_mode == "none":
                t_ok = True
            elif tf_mode == "score_only":
                t_ok = sc > 0.0
            else:
                ma_val = float(np.mean(clean_c[-ma_win:]))
                t_ok = (sc > 0.0) and (float(clean_c[-1]) > ma_val)

            liq_ok = True
            if adv_floor > 0.0:
                col_i = code_to_idx.get(code)
                if col_i is not None:
                    start_i = max(0, date_idx - 19)
                    adv_slice = amt_np[start_i : date_idx + 1, col_i]
                    adv20 = float(np.nanmean(adv_slice)) if len(adv_slice) > 0 else 0.0
                    liq_ok = math.isfinite(adv20) and adv20 >= adv_floor

            in_cooldown = date_idx < self.cooldown_until_idx.get(code, -1)
            e_ok = t_ok and liq_ok and (not in_cooldown)

            if vol_factor_mode != "none":
                ca_pair = data.get_clean_ca_prefix(date_idx, code)
                if ca_pair is not None:
                    vf = volume_price_flow_arr(
                        ca_pair[0], ca_pair[1], window=lookback, mode=vol_factor_mode
                    )
                    if vf is not None and math.isfinite(vf):
                        raw_vp[code] = vf

            trend_ok[code] = t_ok
            entry_ok[code] = e_ok

        scores: dict[str, float] = dict(raw_mom)
        if (
            self.sat_cfg.volume_factor != "none"
            and self.sat_cfg.volume_factor_weight > 0.0
            and len(raw_mom) >= 3
            and len(raw_vp) >= 3
        ):
            common = [c for c in raw_mom if c in raw_vp]
            if len(common) >= 3:
                m_arr = np.array([raw_mom[c] for c in common], dtype=float)
                v_arr = np.array([raw_vp[c] for c in common], dtype=float)
                m_sd = float(np.std(m_arr))
                v_sd = float(np.std(v_arr))
                if m_sd > 1e-8 and v_sd > 1e-8:
                    m_mu = float(np.mean(m_arr))
                    v_mu = float(np.mean(v_arr))
                    w_v = float(self.sat_cfg.volume_factor_weight)
                    w_m = 1.0 - w_v
                    for c in common:
                        scores[c] = w_m * ((raw_mom[c] - m_mu) / m_sd) + w_v * (
                            (raw_vp[c] - v_mu) / v_sd
                        )
        return scores, trend_ok, entry_ok, vols

    def compute_target_weights(
        self,
        data: MarketDataBundle,
        date_idx: int,
        force: bool = False,
        min_adv20: float | None = None,
    ) -> EngineDecision:
        if self.spec.m3_trailing_stop is not None:
            self._update_peaks(data, date_idx)
            stopped = [
                c
                for c in self.state.held_risk_codes
                if self._is_trailing_stopped(data, date_idx, c)
            ]
            if stopped:
                for c in stopped:
                    self.cooldown_until_idx[c] = date_idx + self.spec.m3_cooldown_days
                    self.peak_price_by_code.pop(c, None)
                    self.stop_trigger_count += 1
                remaining = [c for c in self.state.held_risk_codes if c not in stopped]
                is_sched = data.is_week_rebalance_day(date_idx, self.sat_cfg.rebalance_weekday)
                if not is_sched and not force:
                    new_w = {c: w for c, w in self.state.last_weights.items() if c not in stopped}
                    self.state.held_risk_codes = remaining
                    for c in stopped:
                        self.state.entry_idx_by_code.pop(c, None)
                        self.state.entry_price_by_code.pop(c, None)
                        self.state.entry_atr_by_code.pop(c, None)
                    self.state.last_weights = dict(new_w)
                    return EngineDecision(
                        weights=dict(new_w),
                        rebalanced=True,
                        reason=f"m3_trailing_stop({','.join(stopped)})",
                        diagnostics={"stopped": stopped},
                    )
                self.state.held_risk_codes = remaining
                for c in stopped:
                    self.state.entry_idx_by_code.pop(c, None)
                    self.state.entry_price_by_code.pop(c, None)
                    self.state.entry_atr_by_code.pop(c, None)

        prev_held = set(self.state.held_risk_codes)
        dec = super().compute_target_weights(data, date_idx, force=force, min_adv20=min_adv20)
        if self.spec.m3_trailing_stop is not None:
            cur_held = set(self.state.held_risk_codes)
            for c in prev_held - cur_held:
                self.peak_price_by_code.pop(c, None)
            for c in cur_held - prev_held:
                col_i = data._code_to_idx.get(c)
                if col_i is not None:
                    px = float(data._adj_close_np[date_idx, col_i])
                    if math.isfinite(px) and px > 0.0:
                        self.peak_price_by_code[c] = px
        return dec


class _AblationCombiner(DualEngineCombiner):
    SPEC: VariantSpec = VariantSpec(tag="B0", group="B0", desc="baseline")

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        super().__init__(cfg)
        self.spec = self.SPEC
        self.sat_engine = _AblationSatelliteEngine(cfg, self.spec)
        self._m2_active_cuts: dict[str, float] = {}
        self.m2_cut_days: int = 0

    def reset(self) -> None:
        super().reset()
        self._m2_active_cuts = {}
        self.m2_cut_days = 0

    def _compute_sat_breadth(self, data: MarketDataBundle, date_idx: int) -> int:
        ma_win = self.cfg.satellite.ma_window
        lb = self.cfg.satellite.lookback_days
        min_days = max(self.cfg.portfolio.min_listing_days, lb + 1, ma_win)
        passed = 0
        for code in self.cfg.satellite_pool_codes():
            if not data.is_eligible_pit(date_idx, code, min_listing_days=min_days):
                continue
            clean_c = data.get_clean_close_prefix(date_idx, code)
            if clean_c is None or len(clean_c) < ma_win:
                continue
            sc = momentum_score_arr(clean_c, method="slope_r2", lookback_days=lb)
            ma_val = float(np.mean(clean_c[-ma_win:]))
            if sc is not None and sc > 0.0 and float(clean_c[-1]) > ma_val:
                passed += 1
        return passed

    def step(
        self,
        data: MarketDataBundle,
        date_idx: int,
        current_weights: dict[str, float] | None = None,
        current_drawdown: float = 0.0,
        force: bool = False,
        live_mode: bool = False,
    ) -> CombinedDecision:
        dec = super().step(
            data,
            date_idx=date_idx,
            current_weights=current_weights,
            current_drawdown=current_drawdown,
            force=force,
            live_mode=live_mode,
        )
        ma_win = self.spec.m2_core_ma
        if ma_win is None:
            return dec

        is_monthly = data.is_period_end(date_idx, self.cfg.core.rebalance_freq)
        is_first = dec.core_decision.reason == "initial_build"
        if is_monthly or is_first or force:
            breadth_ok = True
            if self.spec.m2_max_breadth is not None:
                breadth = self._compute_sat_breadth(data, date_idx)
                breadth_ok = breadth <= self.spec.m2_max_breadth

            new_cuts: dict[str, float] = {}
            for code in self.cfg.core.active_codes():
                clean_c = data.get_clean_close_prefix(date_idx, code)
                if clean_c is None or len(clean_c) < ma_win:
                    new_cuts[code] = 1.0
                    continue
                ma_val = float(np.mean(clean_c[-ma_win:]))
                if breadth_ok and float(clean_c[-1]) < ma_val:
                    new_cuts[code] = self.spec.m2_cut_scale
                else:
                    new_cuts[code] = 1.0

            cut_changed = new_cuts != self._m2_active_cuts
            self._m2_active_cuts = new_cuts
        else:
            cut_changed = False

        if any(v < 0.999 for v in self._m2_active_cuts.values()):
            self.m2_cut_days += 1
            adj_core_w = {
                c: w * self._m2_active_cuts.get(c, 1.0)
                for c, w in dec.core_decision.weights.items()
            }
            merged: dict[str, float] = {}
            for c, w in adj_core_w.items():
                if w > 1e-8:
                    merged[c] = merged.get(c, 0.0) + dec.core_alloc * w
            eff_sat_alloc = (
                dec.satellite_alloc * self.cfg.portfolio.drawdown_satellite_scale
                if dec.drawdown_halted
                else dec.satellite_alloc
            )
            for c, w in dec.satellite_decision.weights.items():
                if w > 1e-8:
                    merged[c] = merged.get(c, 0.0) + eff_sat_alloc * w
            merged, prem_events = self._apply_premium_gate(
                data, date_idx, merged, current_weights or {}
            )
            merged = {k: v for k, v in merged.items() if v > 1e-6}
            new_core_dec = EngineDecision(
                weights=adj_core_w,
                rebalanced=dec.core_decision.rebalanced or cut_changed,
                reason=f"{dec.core_decision.reason}+m2_cut" if cut_changed else dec.core_decision.reason,
                diagnostics=dec.core_decision.diagnostics,
            )
            return CombinedDecision(
                target_weights=merged,
                core_decision=new_core_dec,
                satellite_decision=dec.satellite_decision,
                core_alloc=dec.core_alloc,
                satellite_alloc=dec.satellite_alloc,
                risk_scale=dec.risk_scale,
                drawdown_halted=dec.drawdown_halted,
                premium_events=prem_events,
            )
        if cut_changed:
            new_core_dec = EngineDecision(
                weights=dec.core_decision.weights,
                rebalanced=True,
                reason=f"{dec.core_decision.reason}+m2_restore",
                diagnostics=dec.core_decision.diagnostics,
            )
            return CombinedDecision(
                target_weights=dec.target_weights,
                core_decision=new_core_dec,
                satellite_decision=dec.satellite_decision,
                core_alloc=dec.core_alloc,
                satellite_alloc=dec.satellite_alloc,
                risk_scale=dec.risk_scale,
                drawdown_halted=dec.drawdown_halted,
                premium_events=dec.premium_events,
            )
        return dec


def _run_variant(
    base_cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    spec: VariantSpec,
) -> tuple[BacktestResult, BacktestResult, int, int]:
    eng_key = f"v1.7-{spec.tag}"

    class _DynamicCombiner(_AblationCombiner):
        SPEC = spec

    register_etf_engine(eng_key, overwrite=True)(_DynamicCombiner)

    cfg = base_cfg.model_copy(deep=True)
    cfg.meta.engine_version = eng_key
    res = run_backtest(cfg, data)

    stress_cfg = cfg.model_copy(deep=True)
    stress_cfg.execution.slippage_rate = 0.0010
    stress_res = run_backtest(stress_cfg, data)

    gate = evaluate_gates(res, stress_result=stress_res)
    passed = sum(1 for c in gate.checks if c.passed)
    total = len(gate.checks)
    return res, stress_res, passed, total


def main() -> None:
    base_cfg = load_etf_config(Path("config/etf_strategy.yaml"))
    codes = base_cfg.all_required_codes()
    data = load_etf_data_from_sqlite(
        db_path=Path(base_cfg.meta.db_path),
        codes=codes,
        start_date=base_cfg.meta.start_date,
        end_date=base_cfg.meta.end_date,
    )
    print(f"Loaded DB: {data.dates[0]} .. {data.dates[-1]} ({len(data.dates)} trading days, {len(codes)} ETFs)")

    variants = [
        VariantSpec("B0", "B0", "v1.6.0-aggressive 基准"),
        # A1: M1 多周期动量共振 + 过热封顶
        VariantSpec("A1a", "A1", "0.5*slope(20d)+0.5*slope(60d)", m1_short_w=0.5, m1_long_win=60),
        VariantSpec("A1b", "A1", "0.5*slope(20d)+0.5*slope(60d)+cap5", m1_short_w=0.5, m1_long_win=60, m1_score_cap=5.0),
        VariantSpec("A1c", "A1", "0.6*slope(20d)+0.4*slope(60d)+cap5", m1_short_w=0.6, m1_long_win=60, m1_score_cap=5.0),
        VariantSpec("A1d", "A1", "composite_20_60(vol-norm)", m1_score_method_override="composite_20_60"),
        VariantSpec("A1e", "A1", "slope(20d)+cap5 (仅封顶)", m1_score_cap=5.0),
        # A2: M2 Core 广度 + 趋势软降档 (月频)
        VariantSpec("A2a", "A2", "广度=0 & Core<MA120 减半", m2_core_ma=120, m2_max_breadth=0),
        VariantSpec("A2b", "A2", "广度=0 & Core<MA200 减半", m2_core_ma=200, m2_max_breadth=0),
        VariantSpec("A2c", "A2", "广度<=1 & Core<MA120 减半", m2_core_ma=120, m2_max_breadth=1),
        VariantSpec("A2d", "A2", "独立 Core<MA200 减半(无广度)", m2_core_ma=200, m2_max_breadth=None),
        # A3: M3 Satellite 周内峰顶追踪止损 + 冷却期
        VariantSpec("A3a", "A3", "追踪止损12% + 冷却10d", m3_trailing_stop=0.12, m3_cooldown_days=10),
        VariantSpec("A3b", "A3", "追踪止损15% + 冷却10d", m3_trailing_stop=0.15, m3_cooldown_days=10),
        VariantSpec("A3c", "A3", "追踪止损18% + 冷却15d", m3_trailing_stop=0.18, m3_cooldown_days=15),
        VariantSpec("A3d", "A3", "追踪止损22% + 冷却15d", m3_trailing_stop=0.22, m3_cooldown_days=15),
    ]

    header = (
        f"{'Tag':<5} | {'Full CAGR':>9} | {'Sharpe':>6} | {'MaxDD':>7} | {'Calmar':>6} | "
        f"{'Turn':>6} | {'WorstYr':>7} | {'IS Shp':>6} | {'OOS CAGR':>8} | {'OOS Shp':>7} | "
        f"{'OOS DD':>7} | {'10bps':>5} | {'Gate':>4} | Desc"
    )
    print(header)
    print("-" * len(header))

    results_map: dict[str, BacktestResult] = {}
    for spec in variants:
        res, stress_res, passed, total = _run_variant(base_cfg, data, spec)
        results_map[spec.tag] = res
        fm = res.full_metrics
        ism = res.is_metrics
        oom = res.oos_metrics
        sm = stress_res.full_metrics
        print(
            f"{spec.tag:<5} | {fm.cagr:>8.2%} | {fm.sharpe:>6.2f} | {fm.max_drawdown:>6.2%} | "
            f"{fm.calmar:>6.2f} | {fm.annual_turnover:>5.2f}x | {fm.worst_year_return:>6.2%} | "
            f"{(ism.sharpe if ism else 0.0):>6.2f} | {(oom.cagr if oom else 0.0):>7.2%} | "
            f"{(oom.sharpe if oom else 0.0):>7.2f} | {(oom.max_drawdown if oom else 0.0):>6.2%} | "
            f"{sm.sharpe:>5.2f} | {passed}/{total:>1} | {spec.desc}"
        )

    print("\n=== 分年度收益对比 (B0 vs A1/A2/A3 最优代表) ===")
    years = list(results_map["B0"].full_metrics.yearly_returns.keys())
    pick = ["B0", "A1b", "A1e", "A2a", "A2d", "A3b"]
    print(f"{'Year':<6} | " + " | ".join(f"{t:>7}" for t in pick))
    for yr in years:
        vals = [results_map[t].full_metrics.yearly_returns.get(yr, 0.0) for t in pick]
        print(f"{yr:<6} | " + " | ".join(f"{v:>+7.2%}" for v in vals))


if __name__ == "__main__":
    main()
