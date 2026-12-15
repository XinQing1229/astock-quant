"""方向一实验原型：三引擎正交架构（Core + 右侧动量 Satellite + 左侧超跌均值回归引擎）。

严格只读 `data/quant.db` 与 `config/etf_strategy.yaml`，保持：
- 严格无前视 T+1 `next_open` 成交、万 2.5 不免 5、单边 4bps / 10bps 滑点加压；
- 独立检验左侧超跌引擎自身胜率/夏普/与右侧动量的日收益相关性；
- 对比测试两种融合模式：
  1) 闲置资金激活模式（Core 75% 不动，Satellite 破位空仓时由左侧引擎接管最多 25% 闲置资金吃反抽）；
  2) 三引擎固定/动态配比模式（Core 65% + Mom 20% + MR 15%，以及 MR 无信号时资金自动回流 Core 80%）。
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path

import numpy as np
import pandas as pd

from etf_quant.backtest import BacktestResult, evaluate_gates, run_backtest
from etf_quant.config import EtfStrategyConfig, load_etf_config
from etf_quant.data import MarketDataBundle, load_etf_data_from_sqlite
from etf_quant.engines import (
    CombinedDecision,
    DualEngineCombiner,
    EngineDecision,
    register_etf_engine,
)


@dataclass(frozen=True)
class MRSpec:
    tag: str
    desc: str
    # Mode: "baseline" | "mr_only" | "idle_overlay" | "three_engine_cash" | "three_engine_spill_core"
    mode: str
    trigger: str = "rsi2"  # "rsi2" | "bb20" | "drop5d"
    rsi_thresh: float = 10.0
    bb_z_thresh: float = -2.0
    drop5_thresh: float = -0.06
    exit_ma: int = 5
    max_hold_days: int = 5
    require_ma200: bool = False
    mr_top_k: int = 1
    core_w: float = 0.75
    sat_w: float = 0.25
    mr_w: float = 0.15


def _rsi_arr(clean_c: np.ndarray, period: int = 2) -> float | None:
    if len(clean_c) < period + 2:
        return None
    diffs = np.diff(clean_c[-(period + 1) :])
    gains = np.maximum(diffs, 0.0)
    losses = np.maximum(-diffs, 0.0)
    avg_gain = float(np.mean(gains))
    avg_loss = float(np.mean(losses))
    if avg_loss <= 1e-12:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


class OversoldMeanReversionEngine:
    """第三引擎：左侧超跌均值回归（日频评估，快进快出）。"""

    def __init__(self, cfg: EtfStrategyConfig, spec: MRSpec) -> None:
        self.cfg = cfg
        self.spec = spec
        self.held_codes: list[str] = []
        self.entry_idx_by_code: dict[str, int] = {}
        self.last_weights: dict[str, float] = {}
        self.trigger_count: int = 0

    def reset(self) -> None:
        self.held_codes = []
        self.entry_idx_by_code = {}
        self.last_weights = {}
        self.trigger_count = 0

    def compute_target_weights(
        self,
        data: MarketDataBundle,
        date_idx: int,
        exclude_codes: set[str] | None = None,
    ) -> EngineDecision:
        spec = self.spec
        pool = self.cfg.satellite_pool_codes()
        excl = exclude_codes or set()
        min_days = max(self.cfg.portfolio.min_listing_days, 200 if spec.require_ma200 else 25)

        # 1) Check exits for currently held MR positions
        retained: list[str] = []
        for code in self.held_codes:
            if code in excl:
                continue
            held_days = date_idx - self.entry_idx_by_code.get(code, date_idx)
            if held_days >= spec.max_hold_days:
                continue
            clean_c = data.get_clean_close_prefix(date_idx, code)
            if clean_c is None or len(clean_c) < spec.exit_ma:
                continue
            ma_exit = float(np.mean(clean_c[-spec.exit_ma :]))
            if float(clean_c[-1]) >= ma_exit:
                # Target rebound reached -> take profit / exit
                continue
            retained.append(code)

        # 2) Scan for new oversold entries if slots remain
        selected = list(retained)
        if len(selected) < spec.mr_top_k:
            candidates: list[tuple[float, str]] = []
            for code in pool:
                if code in selected or code in excl:
                    continue
                if not data.is_eligible_pit(date_idx, code, min_listing_days=min_days):
                    continue
                clean_c = data.get_clean_close_prefix(date_idx, code)
                if clean_c is None or len(clean_c) < 25:
                    continue
                px = float(clean_c[-1])
                if spec.require_ma200:
                    if len(clean_c) < 200:
                        continue
                    if px < float(np.mean(clean_c[-200:])):
                        continue

                if spec.trigger == "rsi2":
                    rsi = _rsi_arr(clean_c, period=2)
                    if rsi is not None and rsi < spec.rsi_thresh:
                        candidates.append((rsi, code))  # lower RSI = more oversold
                elif spec.trigger == "bb20":
                    tail20 = clean_c[-20:]
                    mu = float(np.mean(tail20))
                    sd = float(np.std(tail20, ddof=1))
                    if sd > 1e-12:
                        z = (px - mu) / sd
                        if z < spec.bb_z_thresh:
                            candidates.append((z, code))  # lower Z = more oversold
                elif spec.trigger == "drop5d":
                    if len(clean_c) >= 6:
                        r5 = px / float(clean_c[-6]) - 1.0
                        r1 = px / float(clean_c[-2]) - 1.0
                        if r5 <= spec.drop5_thresh and r1 < -0.01:
                            candidates.append((r5, code))

            candidates.sort(key=lambda x: x[0])
            for _, code in candidates:
                if len(selected) >= spec.mr_top_k:
                    break
                selected.append(code)

        # 3) Equal-weight per slot (empty slots stay cash)
        weights: dict[str, float] = {}
        if selected:
            w_each = 1.0 / float(spec.mr_top_k)
            for c in selected:
                weights[c] = w_each

        prev_w = self.last_weights
        all_keys = set(prev_w.keys()) | set(weights.keys())
        changed = any(abs(prev_w.get(k, 0.0) - weights.get(k, 0.0)) > 1e-6 for k in all_keys)

        new_entry_idx: dict[str, int] = {}
        for c in selected:
            if c in self.entry_idx_by_code:
                new_entry_idx[c] = self.entry_idx_by_code[c]
            else:
                new_entry_idx[c] = date_idx
                self.trigger_count += 1

        self.held_codes = selected
        self.entry_idx_by_code = new_entry_idx
        self.last_weights = dict(weights)

        return EngineDecision(
            weights=dict(weights),
            rebalanced=changed,
            reason="mr_signal" if changed else "mr_hold",
            diagnostics={"selected": selected},
        )


class ThreeEngineCombiner(DualEngineCombiner):
    SPEC: MRSpec = MRSpec(tag="B0", desc="baseline", mode="baseline")

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        super().__init__(cfg)
        self.spec = self.SPEC
        self.mr_engine = OversoldMeanReversionEngine(cfg, self.spec)

    def reset(self) -> None:
        super().reset()
        self.mr_engine.reset()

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
        if spec.mode == "baseline":
            return super().step(
                data,
                date_idx=date_idx,
                current_weights=current_weights,
                current_drawdown=current_drawdown,
                force=force,
                live_mode=live_mode,
            )

        cur_w = current_weights or {}

        if spec.mode == "mr_only":
            mr_dec = self.mr_engine.compute_target_weights(data, date_idx)
            merged, prem_events = self._apply_premium_gate(data, date_idx, mr_dec.weights, cur_w)
            merged = {k: v for k, v in merged.items() if v > 1e-6}
            empty_core = EngineDecision(weights={}, rebalanced=False, reason="disabled")
            return CombinedDecision(
                target_weights=merged,
                core_decision=empty_core,
                satellite_decision=mr_dec,
                core_alloc=0.0,
                satellite_alloc=1.0,
                risk_scale=1.0,
                drawdown_halted=False,
                premium_events=prem_events,
            )

        # Compute base Core + Right-Side Satellite first
        base_dec = super().step(
            data,
            date_idx=date_idx,
            current_weights=current_weights,
            current_drawdown=current_drawdown,
            force=force,
            live_mode=live_mode,
        )

        # Avoid duplicating an ETF already held by right-side Satellite
        sat_held = set(self.sat_engine.state.held_risk_codes)
        mr_dec = self.mr_engine.compute_target_weights(data, date_idx, exclude_codes=sat_held)

        sat_used = sum(base_dec.satellite_decision.weights.values())
        mr_used = sum(mr_dec.weights.values())

        if spec.mode == "idle_overlay":
            # Core stays 75%; MR only borrows Satellite's idle cash (when Satellite is empty/partial)
            core_alloc = spec.core_w
            sat_alloc = spec.sat_w
            idle_sat_budget = max(0.0, sat_alloc * (1.0 - sat_used))
            mr_alloc = min(spec.mr_w, idle_sat_budget)
        elif spec.mode == "three_engine_cash":
            # Fixed sleeve budgets: Core + Sat + MR (idle MR stays cash)
            core_alloc = spec.core_w
            sat_alloc = spec.sat_w
            mr_alloc = spec.mr_w
        elif spec.mode == "three_engine_spill_core":
            # When MR is inactive, its budget spills into Core (so Core runs at core_w + mr_w)
            sat_alloc = spec.sat_w
            if mr_used > 1e-6:
                core_alloc = spec.core_w
                mr_alloc = spec.mr_w
            else:
                core_alloc = spec.core_w + spec.mr_w
                mr_alloc = 0.0
        else:
            raise ValueError(f"Unknown mode: {spec.mode}")

        merged: dict[str, float] = {}
        for c, w in base_dec.core_decision.weights.items():
            if w > 1e-8:
                merged[c] = merged.get(c, 0.0) + core_alloc * w
        for c, w in base_dec.satellite_decision.weights.items():
            if w > 1e-8:
                merged[c] = merged.get(c, 0.0) + sat_alloc * w
        if mr_alloc > 1e-8:
            for c, w in mr_dec.weights.items():
                if w > 1e-8:
                    merged[c] = merged.get(c, 0.0) + mr_alloc * w

        merged, prem_events = self._apply_premium_gate(data, date_idx, merged, cur_w)
        merged = {k: v for k, v in merged.items() if v > 1e-6}

        # Trigger rebalance if MR changed or if spill-core changed effective allocation
        combined_sat_rebal = base_dec.satellite_decision.rebalanced or mr_dec.rebalanced
        sat_dec_out = EngineDecision(
            weights=base_dec.satellite_decision.weights,
            rebalanced=combined_sat_rebal,
            reason=f"{base_dec.satellite_decision.reason}+{mr_dec.reason}" if mr_dec.rebalanced else base_dec.satellite_decision.reason,
            diagnostics=base_dec.satellite_decision.diagnostics,
        )

        return CombinedDecision(
            target_weights=merged,
            core_decision=base_dec.core_decision,
            satellite_decision=sat_dec_out,
            core_alloc=core_alloc,
            satellite_alloc=sat_alloc + mr_alloc,
            risk_scale=base_dec.risk_scale,
            drawdown_halted=base_dec.drawdown_halted,
            premium_events=prem_events,
        )


def _run_spec(
    base_cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    spec: MRSpec,
) -> tuple[BacktestResult, BacktestResult, int, int]:
    eng_key = f"v1.7-{spec.tag}"

    class _DynCombiner(ThreeEngineCombiner):
        SPEC = spec

    register_etf_engine(eng_key, overwrite=True)(_DynCombiner)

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
    print(f"Loaded DB: {data.dates[0]} .. {data.dates[-1]} ({len(data.dates)} days, {len(codes)} ETFs)")

    # Also run pure right-side Satellite (Core disabled) to measure correlation with MR sleeve
    sat_only_cfg = base_cfg.model_copy(deep=True)
    sat_only_cfg.core.enabled = False
    sat_only_cfg.portfolio.core_weight = 0.0
    sat_only_cfg.portfolio.satellite_weight = 1.0
    sat_only_res = run_backtest(sat_only_cfg, data)
    sat_rets = sat_only_res.nav_series.pct_change().dropna()

    specs = [
        MRSpec("B0", "v1.6.0-aggressive 基准 (Core75/Mom25)", "baseline"),
        # 1) Standalone MR engine diagnostics (100% sleeve, cash when idle)
        MRSpec("MR_rsi10", "纯左侧: RSI2<10 -> MA5/5d (无MA200)", "mr_only", trigger="rsi2", rsi_thresh=10.0, exit_ma=5, max_hold_days=5),
        MRSpec("MR_rsi10M", "纯左侧: RSI2<10 + Close>MA200 -> MA5/5d", "mr_only", trigger="rsi2", rsi_thresh=10.0, exit_ma=5, max_hold_days=5, require_ma200=True),
        MRSpec("MR_bb2", "纯左侧: BB20(-2σ) -> MA10/7d", "mr_only", trigger="bb20", bb_z_thresh=-2.0, exit_ma=10, max_hold_days=7),
        MRSpec("MR_drop6", "纯左侧: 5日急跌<=-6% -> MA5/5d", "mr_only", trigger="drop5d", drop5_thresh=-0.06, exit_ma=5, max_hold_days=5),
        # 2) Idle-cash overlay (Core 75% untouched; MR borrows Satellite's idle 25% when Satellite is empty)
        MRSpec("OV_rsi10", "闲置激活: Core75 + Mom25 + 空仓借用RSI2<10", "idle_overlay", trigger="rsi2", rsi_thresh=10.0, exit_ma=5, max_hold_days=5, core_w=0.75, sat_w=0.25, mr_w=0.25),
        MRSpec("OV_rsi10M", "闲置激活: Core75 + Mom25 + 空仓借用RSI2<10(MA200)", "idle_overlay", trigger="rsi2", rsi_thresh=10.0, exit_ma=5, max_hold_days=5, require_ma200=True, core_w=0.75, sat_w=0.25, mr_w=0.25),
        MRSpec("OV_bb2", "闲置激活: Core75 + Mom25 + 空仓借用BB20(-2σ)", "idle_overlay", trigger="bb20", bb_z_thresh=-2.0, exit_ma=10, max_hold_days=7, core_w=0.75, sat_w=0.25, mr_w=0.25),
        MRSpec("OV_drop6", "闲置激活: Core75 + Mom25 + 空仓借用5日急跌-6%", "idle_overlay", trigger="drop5d", drop5_thresh=-0.06, exit_ma=5, max_hold_days=5, core_w=0.75, sat_w=0.25, mr_w=0.25),
        # 3) Three-engine fixed sleeve (Core 65 / Mom 20 / MR 15, idle MR stays cash)
        MRSpec("3E_rsi10", "三引擎固定: Core65/Mom20/MR15 (RSI2<10)", "three_engine_cash", trigger="rsi2", rsi_thresh=10.0, exit_ma=5, max_hold_days=5, core_w=0.65, sat_w=0.20, mr_w=0.15),
        MRSpec("3E_bb2", "三引擎固定: Core65/Mom20/MR15 (BB20 -2σ)", "three_engine_cash", trigger="bb20", bb_z_thresh=-2.0, exit_ma=10, max_hold_days=7, core_w=0.65, sat_w=0.20, mr_w=0.15),
        # 4) Three-engine spill-to-core (Core 75 when MR idle, Core 60 + MR 15 when MR fires, Mom 25 always)
        MRSpec("SP_rsi10", "三引擎溢流: Core60+15/Mom25/MR15 (RSI2<10)", "three_engine_spill_core", trigger="rsi2", rsi_thresh=10.0, exit_ma=5, max_hold_days=5, core_w=0.60, sat_w=0.25, mr_w=0.15),
        MRSpec("SP_rsi10M", "三引擎溢流: Core60+15/Mom25/MR15 (RSI2<10+MA200)", "three_engine_spill_core", trigger="rsi2", rsi_thresh=10.0, exit_ma=5, max_hold_days=5, require_ma200=True, core_w=0.60, sat_w=0.25, mr_w=0.15),
        MRSpec("SP_bb2", "三引擎溢流: Core60+15/Mom25/MR15 (BB20 -2σ)", "three_engine_spill_core", trigger="bb20", bb_z_thresh=-2.0, exit_ma=10, max_hold_days=7, core_w=0.60, sat_w=0.25, mr_w=0.15),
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
        res, stress_res, passed, total = _run_spec(base_cfg, data, spec)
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

    print("\n=== 左侧超跌引擎 vs 右侧动量引擎 正交性检验（日收益率相关系数）===")
    for tag in ["MR_rsi10", "MR_rsi10M", "MR_bb2", "MR_drop6"]:
        mr_rets = res_map[tag].nav_series.pct_change().dropna()
        aligned = pd.concat([sat_rets, mr_rets], axis=1).dropna()
        corr = float(aligned.iloc[:, 0].corr(aligned.iloc[:, 1]))
        trades_n = res_map[tag].full_metrics.trade_count
        print(f"  {tag:<10} vs Right-Side Satellite: corr = {corr:+.3f}, total_trades = {trades_n}")


if __name__ == "__main__":
    main()
