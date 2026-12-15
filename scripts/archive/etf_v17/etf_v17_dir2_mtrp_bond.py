"""方向二实验原型：打破静态 75/25 边界 —— 国债久期避风港、动态配比与统一动量倾斜风险平价 (MTRP)。

严格只读 `data/quant.db` 与 `config/etf_strategy.yaml`，保持：
- 统一截止日 2026-12-11（覆盖所有国债久期 ETF：511010/511260/511090/511360）；
- 严格 PIT 上市过滤、严格 next_open 成交、万 2.5 不免 5、单边 4bps / 10bps 滑点加压。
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
    register_etf_engine,
)
from etf_quant.indicators import (
    annualized_volatility_arr,
    momentum_score_arr,
    solve_inv_var_weights,
)

BOND_LADDER = ["SH511090", "SH511260", "SH511010", "SH511360"]
MTRP_UNIVERSE_8 = [
    "SH510880",  # 红利
    "SH513500",  # 标普500
    "SH518880",  # 黄金
    "SH513100",  # 纳指
    "SH513180",  # 恒生科技
    "SZ159915",  # 创业板
    "SH512100",  # 中证1000
    "SH588000",  # 科创50
]


@dataclass(frozen=True)
class Dir2Spec:
    tag: str
    desc: str
    # mode:
    #   "baseline"
    #   "bond_def_ma30" | "bond_def_mom" | "spill_core" | "spill_gold"
    #   "dyn_breadth" | "inv_vol_alloc"
    #   "mtrp_tilt" | "mtrp_haa"
    mode: str
    rebal_freq: str = "monthly"  # for mtrp modes: "monthly" | "weekly"
    max_asset_cap: float = 0.35
    ma_win: int = 60
    deadband: float = 0.03
    top_k: int = 4
    allow_nearest_lot: bool = True


def _pick_best_bond(
    data: MarketDataBundle,
    date_idx: int,
    *,
    require_ma30: bool,
    min_listing_days: int = 60,
) -> str | None:
    best_code: str | None = None
    best_score = -math.inf
    for code in BOND_LADDER:
        if not data.is_eligible_pit(date_idx, code, min_listing_days=max(min_listing_days, 31)):
            continue
        clean_c = data.get_clean_close_prefix(date_idx, code)
        if clean_c is None or len(clean_c) < 31:
            continue
        sc = momentum_score_arr(clean_c, method="slope_r2", lookback_days=20)
        if sc is None or not math.isfinite(sc):
            continue
        if require_ma30:
            ma30 = float(np.mean(clean_c[-30:]))
            if float(clean_c[-1]) <= ma30 or sc <= 0.0:
                continue
        else:
            if sc <= 0.0:
                continue
        if sc > best_score:
            best_score = sc
            best_code = code
    return best_code


class Dir2Combiner(DualEngineCombiner):
    SPEC: Dir2Spec = Dir2Spec(tag="B0", desc="baseline", mode="baseline")

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        super().__init__(cfg)
        self.spec = self.SPEC
        self._mtrp_last_w: dict[str, float] = {}

    def reset(self) -> None:
        super().reset()
        self._mtrp_last_w = {}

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

    def _step_mtrp(
        self,
        data: MarketDataBundle,
        date_idx: int,
        cur_w: dict[str, float],
        force: bool,
    ) -> CombinedDecision:
        spec = self.spec
        is_first = not self._mtrp_last_w
        if spec.rebal_freq == "monthly":
            is_sched = data.is_period_end(date_idx, "monthly")
        else:
            is_sched = data.is_week_rebalance_day(date_idx, 4)

        if not (force or is_first or is_sched):
            empty = EngineDecision(weights={}, rebalanced=False, reason="mtrp_hold")
            return CombinedDecision(
                target_weights=dict(self._mtrp_last_w),
                core_decision=empty,
                satellite_decision=empty,
                core_alloc=1.0,
                satellite_alloc=0.0,
                risk_scale=1.0,
                drawdown_halted=False,
            )

        min_days = max(self.cfg.portfolio.min_listing_days, spec.ma_win + 1, 61)
        vols: dict[str, float] = {}
        scores: dict[str, float] = {}
        above_ma: dict[str, bool] = {}

        for code in MTRP_UNIVERSE_8:
            if not data.is_eligible_pit(date_idx, code, min_listing_days=min_days):
                continue
            clean_c = data.get_clean_close_prefix(date_idx, code)
            if clean_c is None or len(clean_c) < min_days:
                continue
            v = annualized_volatility_arr(clean_c, 60)
            if v is None:
                continue
            vols[code] = v
            if spec.mode == "mtrp_haa":
                # Multi-horizon equal average of 20/60/120d returns (A-share fast HAA)
                r20 = float(clean_c[-1]) / float(clean_c[-21]) - 1.0
                r60 = float(clean_c[-1]) / float(clean_c[-61]) - 1.0
                if len(clean_c) >= 121:
                    r120 = float(clean_c[-1]) / float(clean_c[-121]) - 1.0
                    sc = (r20 + r60 + r120) / 3.0
                else:
                    sc = 0.5 * (r20 + r60)
            else:
                sc_val = momentum_score_arr(clean_c, method="slope_r2", lookback_days=20)
                sc = sc_val if sc_val is not None else -1.0
            scores[code] = sc
            ma_val = float(np.mean(clean_c[-spec.ma_win :]))
            above_ma[code] = float(clean_c[-1]) > ma_val

        target: dict[str, float] = {}
        if spec.mode == "mtrp_tilt":
            # Unified Risk Parity tilted by momentum & trend:
            # Top 3 trending -> budget 2.0; other trending -> budget 1.0; below MA -> budget 0.25 (freed budget -> best bond / cash)
            ranked_up = sorted(
                [c for c in vols if above_ma.get(c, False) and scores.get(c, -1.0) > 0.0],
                key=lambda c: scores[c],
                reverse=True,
            )
            top3 = set(ranked_up[:3])
            budgets: dict[str, float] = {}
            down_count = 0
            for c in vols:
                if c in top3:
                    budgets[c] = 2.0
                elif above_ma.get(c, False):
                    budgets[c] = 1.0
                else:
                    budgets[c] = 0.25
                    down_count += 1
            caps = {c: spec.max_asset_cap for c in vols}
            raw_w = solve_inv_var_weights(vols, caps=caps, risk_budgets=budgets)
            # Scale equity/gold sleeve down slightly when >half of universe is in downtrend, parking residual in bond/cash
            risk_frac = max(0.40, 1.0 - 0.08 * down_count) if vols else 0.0
            for c, w in raw_w.items():
                target[c] = w * risk_frac
            def_w = max(0.0, 1.0 - sum(target.values()))
            if def_w > 0.05:
                bond_c = _pick_best_bond(data, date_idx, require_ma30=True)
                if bond_c is not None:
                    target[bond_c] = target.get(bond_c, 0.0) + def_w
        elif spec.mode == "mtrp_haa":
            # A-share HAA-inv_var hybrid: pick Top K by 20/60/120d score; each slot with score > 0 gets inv_var share,
            # negative slots rotate into best trending bond (or cash)
            ranked = sorted(scores.keys(), key=lambda c: scores[c], reverse=True)
            top_slice = ranked[: spec.top_k]
            winners = [c for c in top_slice if scores[c] > 0.0]
            win_frac = len(winners) / float(spec.top_k) if spec.top_k > 0 else 0.0
            if winners:
                sub_vols = {c: vols[c] for c in winners}
                sub_caps = {c: min(1.0, spec.max_asset_cap / max(win_frac, 1e-6)) for c in winners}
                rel_w = solve_inv_var_weights(sub_vols, caps=sub_caps)
                for c, w in rel_w.items():
                    target[c] = w * win_frac
            def_w = max(0.0, 1.0 - sum(target.values()))
            if def_w > 0.05:
                bond_c = _pick_best_bond(data, date_idx, require_ma30=False)
                if bond_c is not None:
                    target[bond_c] = target.get(bond_c, 0.0) + def_w

        # Drift deadband check
        if not force and not is_first and cur_w:
            all_k = set(target.keys()) | set(cur_w.keys())
            max_drift = max(abs(target.get(k, 0.0) - cur_w.get(k, 0.0)) for k in all_k)
            if max_drift < spec.deadband:
                empty = EngineDecision(weights=dict(self._mtrp_last_w), rebalanced=False, reason="mtrp_deadband")
                return CombinedDecision(
                    target_weights=dict(self._mtrp_last_w),
                    core_decision=empty,
                    satellite_decision=EngineDecision(weights={}, rebalanced=False, reason="disabled"),
                    core_alloc=1.0,
                    satellite_alloc=0.0,
                    risk_scale=1.0,
                    drawdown_halted=False,
                )

        merged, prem_events = self._apply_premium_gate(data, date_idx, target, cur_w)
        merged = {k: v for k, v in merged.items() if v > 1e-6}
        self._mtrp_last_w = dict(merged)
        c_dec = EngineDecision(weights=dict(merged), rebalanced=True, reason=f"{spec.mode}_rebal")
        return CombinedDecision(
            target_weights=merged,
            core_decision=c_dec,
            satellite_decision=EngineDecision(weights={}, rebalanced=False, reason="disabled"),
            core_alloc=1.0,
            satellite_alloc=0.0,
            risk_scale=1.0,
            drawdown_halted=False,
            premium_events=prem_events,
        )

    def step(
        self,
        data: MarketDataBundle,
        date_idx: int,
        current_weights: dict[str, float] | None = None,
        current_drawdown: float = 0.0,
        force: bool = False,
        live_mode: bool = False,
    ) -> CombinedDecision:
        spec = self.spec
        cur_w = current_weights or {}

        if spec.mode in ("baseline", "inv_vol_alloc"):
            return super().step(
                data,
                date_idx=date_idx,
                current_weights=current_weights,
                current_drawdown=current_drawdown,
                force=force,
                live_mode=live_mode,
            )

        if spec.mode in ("mtrp_tilt", "mtrp_haa"):
            return self._step_mtrp(data, date_idx, cur_w, force=force)

        base_dec = super().step(
            data,
            date_idx=date_idx,
            current_weights=current_weights,
            current_drawdown=current_drawdown,
            force=force,
            live_mode=live_mode,
        )

        core_alloc = base_dec.core_alloc
        sat_alloc = base_dec.satellite_alloc
        sat_w = dict(base_dec.satellite_decision.weights)
        core_w = dict(base_dec.core_decision.weights)
        sat_used = sum(sat_w.values())
        idle_sat = max(0.0, sat_alloc * (1.0 - sat_used))
        extra_rebal = False

        if spec.mode == "dyn_breadth":
            # Evaluate dynamic top-level split on weekly satellite schedule
            if data.is_week_rebalance_day(date_idx, self.cfg.satellite.rebalance_weekday) or force:
                b = self._compute_sat_breadth(data, date_idx)
                if b >= 4:
                    core_alloc, sat_alloc = 0.55, 0.45
                elif b >= 2:
                    core_alloc, sat_alloc = 0.75, 0.25
                else:
                    core_alloc, sat_alloc = 0.85, 0.15
                extra_rebal = True

        merged: dict[str, float] = {}
        for c, w in core_w.items():
            if w > 1e-8:
                merged[c] = merged.get(c, 0.0) + core_alloc * w
        for c, w in sat_w.items():
            if w > 1e-8:
                merged[c] = merged.get(c, 0.0) + sat_alloc * w

        if idle_sat > 0.01:
            if spec.mode == "bond_def_ma30":
                bc = _pick_best_bond(data, date_idx, require_ma30=True)
                if bc is not None:
                    merged[bc] = merged.get(bc, 0.0) + idle_sat
            elif spec.mode == "bond_def_mom":
                bc = _pick_best_bond(data, date_idx, require_ma30=False)
                if bc is not None:
                    merged[bc] = merged.get(bc, 0.0) + idle_sat
            elif spec.mode == "spill_core":
                # Spill idle Satellite 25% directly into Core (100% invested in Core's inv_var weights!)
                for c, w in core_w.items():
                    if w > 1e-8:
                        merged[c] = merged.get(c, 0.0) + idle_sat * w
            elif spec.mode == "spill_gold":
                gold = self.cfg.core.gold_code
                clean_g = data.get_clean_close_prefix(date_idx, gold)
                if clean_g is not None and len(clean_g) >= 30 and float(clean_g[-1]) > float(np.mean(clean_g[-30:])):
                    merged[gold] = merged.get(gold, 0.0) + idle_sat

        merged, prem_events = self._apply_premium_gate(data, date_idx, merged, cur_w)
        merged = {k: v for k, v in merged.items() if v > 1e-6}

        # Check if merged differs from previous target when satellite is idle
        rebal_flag = base_dec.satellite_decision.rebalanced or extra_rebal
        if not rebal_flag and idle_sat > 0.01 and data.is_week_rebalance_day(date_idx, 4):
            rebal_flag = True

        sat_out = EngineDecision(
            weights=sat_w,
            rebalanced=rebal_flag,
            reason=base_dec.satellite_decision.reason,
            diagnostics=base_dec.satellite_decision.diagnostics,
        )
        return CombinedDecision(
            target_weights=merged,
            core_decision=base_dec.core_decision,
            satellite_decision=sat_out,
            core_alloc=core_alloc,
            satellite_alloc=sat_alloc,
            risk_scale=base_dec.risk_scale,
            drawdown_halted=base_dec.drawdown_halted,
            premium_events=prem_events,
        )


def _run_spec(
    base_cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    spec: Dir2Spec,
    end_date: str,
) -> tuple[BacktestResult, BacktestResult, int, int]:
    eng_key = f"v1.7-{spec.tag}"

    class _DynCombiner(Dir2Combiner):
        SPEC = spec

    register_etf_engine(eng_key, overwrite=True)(_DynCombiner)

    cfg = base_cfg.model_copy(deep=True)
    cfg.meta.engine_version = eng_key
    cfg.meta.end_date = end_date
    cfg.portfolio.allow_nearest_lot_for_high_price = spec.allow_nearest_lot
    if spec.mode == "inv_vol_alloc":
        cfg.portfolio.allocation_mode = "inv_vol"

    res = run_backtest(cfg, data, end_date=end_date)

    stress_cfg = cfg.model_copy(deep=True)
    stress_cfg.execution.slippage_rate = 0.0010
    stress_res = run_backtest(stress_cfg, data, end_date=end_date)

    gate = evaluate_gates(res, stress_result=stress_res)
    passed = sum(1 for c in gate.checks if c.passed)
    total = len(gate.checks)
    return res, stress_res, passed, total


def main() -> None:
    base_cfg = load_etf_config(Path("config/etf_strategy.yaml"))
    end_date = "2026-12-11"
    all_codes = sorted(set(base_cfg.all_required_codes()) | set(BOND_LADDER) | set(MTRP_UNIVERSE_8))
    data = load_etf_data_from_sqlite(
        db_path=Path(base_cfg.meta.db_path),
        codes=all_codes,
        start_date=base_cfg.meta.start_date,
        end_date=end_date,
    )
    print(f"Loaded DB: {data.dates[0]} .. {data.dates[-1]} ({len(data.dates)} days, {len(all_codes)} ETFs)")

    specs = [
        Dir2Spec("B0", "v1.6.0-aggressive 基准 (75/25 静态, 空仓现金)", "baseline", allow_nearest_lot=False),
        # 2A: Satellite 空仓资金动态激活
        Dir2Spec("2A_bond30", "空仓切国债久期轮动 (511090/260/010/360, MA30)", "bond_def_ma30"),
        Dir2Spec("2A_bondM", "空仓切国债久期轮动 (仅动量>0)", "bond_def_mom"),
        Dir2Spec("2A_spillC", "空仓 25% 资金自动溢流回 Core (100% 吃满 Core)", "spill_core", allow_nearest_lot=False),
        Dir2Spec("2A_spillG", "空仓 25% 溢流给黄金 (仅黄金>MA30)", "spill_gold", allow_nearest_lot=False),
        # 2B: 动态顶层配比
        Dir2Spec("2B_bread", "广度驱动动态配比 (55/45 vs 75/25 vs 85/15)", "dyn_breadth", allow_nearest_lot=False),
        Dir2Spec("2B_ivol", "Core/Sat 60日影子波动率倒数动态配比", "inv_vol_alloc", allow_nearest_lot=False),
        # 2C: 彻底打破 75/25 墙 — 统一动量倾斜风险平价 (MTRP) & A股本土化 HAA
        Dir2Spec("2C_mtrpM", "统一动量倾斜风险平价 (8大类+国债, 月频, cap35%)", "mtrp_tilt", rebal_freq="monthly", max_asset_cap=0.35, ma_win=60),
        Dir2Spec("2C_mtrpW", "统一动量倾斜风险平价 (8大类+国债, 周频, cap35%)", "mtrp_tilt", rebal_freq="weekly", max_asset_cap=0.35, ma_win=60),
        Dir2Spec("2C_haa4", "本土化 HAA-inv_var (8大类Top4 20/60/120d + 国债防御, 月频)", "mtrp_haa", rebal_freq="monthly", max_asset_cap=0.35, top_k=4),
        Dir2Spec("2C_haa3", "本土化 HAA-inv_var (8大类Top3 20/60/120d + 国债防御, 月频)", "mtrp_haa", rebal_freq="monthly", max_asset_cap=0.40, top_k=3),
        Dir2Spec("2C_haa3W", "本土化 HAA-inv_var (8大类Top3 + 国债防御, 周频)", "mtrp_haa", rebal_freq="weekly", max_asset_cap=0.40, top_k=3),
    ]

    header = (
        f"{'Tag':<10} | {'Full CAGR':>9} | {'Sharpe':>6} | {'MaxDD':>7} | {'Calmar':>6} | "
        f"{'Turn':>6} | {'WorstYr':>7} | {'IS Shp':>6} | {'OOS CAGR':>8} | {'OOS Shp':>7} | "
        f"{'OOS DD':>7} | {'10bps':>5} | {'Gate':>4} | Desc"
    )
    print(header)
    print("-" * len(header))

    res_map: dict[str, BacktestResult] = {}
    for spec in specs:
        res, stress_res, passed, total = _run_spec(base_cfg, data, spec, end_date=end_date)
        res_map[spec.tag] = res
        fm = res.full_metrics
        ism = res.is_metrics
        oom = res.oos_metrics
        sm = stress_res.full_metrics
        print(
            f"{spec.tag:<10} | {fm.cagr:>8.2%} | {fm.sharpe:>6.2f} | {fm.max_drawdown:>6.2%} | "
            f"{fm.calmar:>6.2f} | {fm.annual_turnover:>5.2f}x | {fm.worst_year_return:>6.2%} | "
            f"{(ism.sharpe if ism else 0.0):>6.2f} | {(oom.cagr if oom else 0.0):>7.2%} | "
            f"{(oom.sharpe if oom else 0.0):>7.2f} | {(oom.max_drawdown if oom else 0.0):>6.2%} | "
            f"{sm.sharpe:>5.2f} | {passed}/{total:>1} | {spec.desc}"
        )

    print("\n=== 分年度收益对比 (B0 vs 方向二最优代表) ===")
    years = list(res_map["B0"].full_metrics.yearly_returns.keys())
    pick = ["B0", "2A_bond30", "2A_spillC", "2A_spillG", "2C_mtrpM", "2C_haa4"]
    print(f"{'Year':<6} | " + " | ".join(f"{t:>9}" for t in pick))
    for yr in years:
        vals = [res_map[t].full_metrics.yearly_returns.get(yr, 0.0) for t in pick]
        print(f"{yr:<6} | " + " | ".join(f"{v:>+9.2%}" for v in vals))


if __name__ == "__main__":
    main()
