"""Core 子引擎量化选股与定权逻辑升级消融实验。

严格只读 `data/quant.db` 与 `config/etf_strategy.yaml`：
- 保持 Satellite 25% (`P3_cross_equity`, Top 1, 20d slope_r2 + 20% vol_weighted_ret, MA30, 周五定频) 完全不变；
- 统一截止日 2026-12-11、严格 next_open 成交、万 2.5 不免 5、4bps / 10bps 滑点加压；
- 系统测试 4 类 Core 量化逻辑升级：
  C1) 桶内量化优选（CN权益桶 / 避险桶 动量优选）
  C2) 风险度量升级（下行半方差倒数 inv_downvar / Ledoit-Wolf ERC）
  C3) Core 内部风险预算动态倾斜（满仓不空仓，弱势底仓预算自动转移给强势底仓）
  C4) Core 扩桶（加入长债桶 / 消费桶）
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
    CoreRiskParityEngine,
    DualEngineCombiner,
    EngineDecision,
    register_etf_engine,
)
from etf_quant.indicators import (
    annualized_volatility_arr,
    downside_volatility_arr,
    momentum_score_arr,
    solve_erc_weights,
    solve_inv_var_weights,
)


@dataclass(frozen=True)
class CoreExpSpec:
    tag: str
    desc: str
    # mode:
    #   "baseline"
    #   "cn_bucket_rot" | "def_bucket_rot" | "both_bucket_rot"
    #   "inv_downvar" | "erc"
    #   "tilt_rank" | "tilt_ma" | "tilt_score_exp"
    #   "add_bond_4" | "add_cons_4"
    mode: str
    mom_win: int = 60
    ma_win: int = 60
    max_cap: float = 0.50
    tilt_high: float = 1.5
    tilt_low: float = 0.5
    allow_nearest_lot: bool = False


class _ExpCoreEngine(CoreRiskParityEngine):
    def __init__(self, cfg: EtfStrategyConfig, spec: CoreExpSpec) -> None:
        super().__init__(cfg)
        self.spec = spec

    def _pick_bucket_winner(
        self,
        data: MarketDataBundle,
        date_idx: int,
        bucket: list[str],
        default_code: str,
        min_days: int,
    ) -> str:
        best_c = default_code
        best_sc = -math.inf
        for c in bucket:
            if not data.is_eligible_pit(date_idx, c, min_listing_days=min_days):
                continue
            clean_c = data.get_clean_close_prefix(date_idx, c)
            if clean_c is None or len(clean_c) < self.spec.mom_win + 1:
                continue
            sc = momentum_score_arr(clean_c, method="sharpe", lookback_days=self.spec.mom_win)
            if sc is not None and math.isfinite(sc) and sc > best_sc:
                best_sc = sc
                best_c = c
        return best_c

    def compute_target_weights(
        self,
        data: MarketDataBundle,
        date_idx: int,
        current_core_weights: dict[str, float] | None = None,
        force: bool = False,
    ) -> EngineDecision:
        spec = self.spec
        if spec.mode in ("baseline", "erc", "add_bond_4"):
            return super().compute_target_weights(
                data, date_idx, current_core_weights=current_core_weights, force=force
            )

        if not self.core_cfg.enabled:
            return EngineDecision(weights={}, rebalanced=False, reason="core_disabled")

        is_first = not self._last_weights
        is_sched = data.is_period_end(date_idx, self.core_cfg.rebalance_freq)
        if not (force or is_first or is_sched):
            return EngineDecision(
                weights=dict(self._last_weights),
                rebalanced=False,
                reason="hold_between_periods",
            )

        min_days = max(
            self.cfg.portfolio.min_listing_days,
            self.core_cfg.vol_window + 1,
            spec.mom_win + 1,
            spec.ma_win + 1,
        )

        # 1) Determine candidate Core codes
        if spec.mode == "cn_bucket_rot":
            cn_pick = self._pick_bucket_winner(
                data, date_idx, ["SH510880", "SH510050", "SH510500"], "SH510880", min_days
            )
            raw_codes = [cn_pick, self.core_cfg.overseas_code, self.core_cfg.gold_code]
        elif spec.mode == "def_bucket_rot":
            # Defensive bucket: Gold vs 10Y/5Y Treasury
            def_pick = self._pick_bucket_winner(
                data, date_idx, ["SH518880", "SH511260", "SH511010"], "SH518880", min_days
            )
            raw_codes = [self.core_cfg.cn_dividend_code, self.core_cfg.overseas_code, def_pick]
        elif spec.mode == "both_bucket_rot":
            cn_pick = self._pick_bucket_winner(
                data, date_idx, ["SH510880", "SH510050", "SH510500"], "SH510880", min_days
            )
            def_pick = self._pick_bucket_winner(
                data, date_idx, ["SH518880", "SH511260", "SH511010"], "SH518880", min_days
            )
            raw_codes = [cn_pick, self.core_cfg.overseas_code, def_pick]
        elif spec.mode == "add_cons_4":
            raw_codes = [
                self.core_cfg.cn_dividend_code,
                self.core_cfg.overseas_code,
                self.core_cfg.gold_code,
                "SZ159928",
            ]
        else:
            raw_codes = list(self.core_cfg.active_codes())

        candidates = [
            c
            for c in dict.fromkeys(raw_codes)
            if data.is_eligible_pit(date_idx, c, min_listing_days=min_days)
        ]
        if not candidates:
            return EngineDecision(
                weights=dict(self._last_weights),
                rebalanced=False,
                reason="no_eligible_core_assets",
            )

        # 2) Compute risk metric (regular vol vs downside vol)
        vols: dict[str, float] = {}
        for code in candidates:
            clean_c = data.get_clean_close_prefix(date_idx, code)
            if clean_c is None:
                continue
            if spec.mode == "inv_downvar":
                vol = downside_volatility_arr(clean_c, self.core_cfg.vol_window)
            else:
                vol = annualized_volatility_arr(clean_c, self.core_cfg.vol_window)
            if vol is not None and math.isfinite(vol) and vol > 1e-8:
                vols[code] = vol

        valid_codes = [c for c in candidates if c in vols]
        if not valid_codes:
            return EngineDecision(
                weights=dict(self._last_weights),
                rebalanced=False,
                reason="insufficient_vol_history",
            )

        # 3) Compute risk budgets (equal vs momentum/trend tilted)
        budgets: dict[str, float] = {c: 1.0 for c in valid_codes}
        if spec.mode == "tilt_rank":
            scores: dict[str, float] = {}
            for c in valid_codes:
                clean_c = data.get_clean_close_prefix(date_idx, c)
                sc = (
                    momentum_score_arr(clean_c, method="sharpe", lookback_days=spec.mom_win)
                    if clean_c is not None
                    else None
                )
                scores[c] = sc if (sc is not None and math.isfinite(sc)) else 0.0
            ranked = sorted(valid_codes, key=lambda c: scores[c], reverse=True)
            if len(ranked) >= 3:
                budgets[ranked[0]] = spec.tilt_high
                budgets[ranked[1]] = 1.0
                budgets[ranked[-1]] = spec.tilt_low
            elif len(ranked) == 2:
                budgets[ranked[0]] = spec.tilt_high
                budgets[ranked[1]] = spec.tilt_low
        elif spec.mode == "tilt_ma":
            for c in valid_codes:
                clean_c = data.get_clean_close_prefix(date_idx, c)
                if clean_c is not None and len(clean_c) >= spec.ma_win:
                    ma_val = float(np.mean(clean_c[-spec.ma_win :]))
                    budgets[c] = spec.tilt_high if float(clean_c[-1]) > ma_val else spec.tilt_low
        elif spec.mode == "tilt_score_exp":
            # Smooth exponential momentum tilt: budget_i = exp(0.5 * clip(sharpe_60d, -2, 2))
            for c in valid_codes:
                clean_c = data.get_clean_close_prefix(date_idx, c)
                sc = (
                    momentum_score_arr(clean_c, method="sharpe", lookback_days=spec.mom_win)
                    if clean_c is not None
                    else 0.0
                )
                sc_clamped = max(-2.0, min(2.0, sc if (sc is not None and math.isfinite(sc)) else 0.0))
                budgets[c] = math.exp(0.5 * sc_clamped)

        caps = {c: spec.max_cap for c in valid_codes}
        target = solve_inv_var_weights(vols, caps=caps, risk_budgets=budgets)

        # Drift deadband check
        if not force and not is_first and current_core_weights:
            all_keys = set(target.keys()) | set(current_core_weights.keys())
            max_drift = max(
                abs(target.get(k, 0.0) - current_core_weights.get(k, 0.0)) for k in all_keys
            )
            if max_drift < self.core_cfg.drift_deadband:
                return EngineDecision(
                    weights=dict(self._last_weights),
                    rebalanced=False,
                    reason=f"within_deadband(max_drift={max_drift:.4f})",
                    diagnostics={"vols": vols},
                )

        self._last_weights = dict(target)
        return EngineDecision(
            weights=dict(target),
            rebalanced=True,
            reason="initial_build" if is_first else f"core_{spec.mode}",
            diagnostics={"vols": vols, "budgets": budgets},
        )


class _CoreExpCombiner(DualEngineCombiner):
    SPEC: CoreExpSpec = CoreExpSpec(tag="B0", desc="baseline", mode="baseline")

    def __init__(self, cfg: EtfStrategyConfig) -> None:
        super().__init__(cfg)
        self.core_engine = _ExpCoreEngine(cfg, self.SPEC)


def _run_spec(
    base_cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    spec: CoreExpSpec,
    end_date: str,
) -> tuple[BacktestResult, BacktestResult, int, int]:
    eng_key = f"v1.7-{spec.tag}"

    class _DynCombiner(_CoreExpCombiner):
        SPEC = spec

    register_etf_engine(eng_key, overwrite=True)(_DynCombiner)

    cfg = base_cfg.model_copy(deep=True)
    cfg.meta.engine_version = eng_key
    cfg.meta.end_date = end_date
    cfg.portfolio.allow_nearest_lot_for_high_price = spec.allow_nearest_lot

    if spec.mode == "erc":
        cfg.core.weighting_method = "erc"
    elif spec.mode == "add_bond_4":
        cfg.core.bond_code = "SH511010"
        cfg.core.max_asset_weight = spec.max_cap
        cfg.core.bond_weight_cap = 0.35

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
    extra_codes = ["SH510050", "SH510500", "SH511010", "SH511260", "SZ159928"]
    all_codes = sorted(set(base_cfg.all_required_codes()) | set(extra_codes))
    data = load_etf_data_from_sqlite(
        db_path=Path(base_cfg.meta.db_path),
        codes=all_codes,
        start_date=base_cfg.meta.start_date,
        end_date=end_date,
    )
    print(f"Loaded DB: {data.dates[0]} .. {data.dates[-1]} ({len(data.dates)} days, {len(all_codes)} ETFs)")

    specs = [
        CoreExpSpec("B0", "v1.6.0 基准: 红利+标普+黄金 (60d inv_var, cap50%)", "baseline"),
        # C1: 桶内量化优选
        CoreExpSpec("C1_cn60", "CN桶优选(红利/上证50/中证500 60d夏普选1)", "cn_bucket_rot", mom_win=60),
        CoreExpSpec("C1_cn120", "CN桶优选(红利/上证50/中证500 120d夏普选1)", "cn_bucket_rot", mom_win=120),
        CoreExpSpec("C1_def60", "避险桶优选(黄金 vs 十年/五年国债 60d夏普选1)", "def_bucket_rot", mom_win=60, allow_nearest_lot=True),
        CoreExpSpec("C1_both", "CN桶 + 避险桶 双桶同时优选 (60d夏普)", "both_bucket_rot", mom_win=60, allow_nearest_lot=True),
        # C2: 风险度量升级
        CoreExpSpec("C2_dnvar", "下行半方差倒数 (inv_downvar 60d, 只惩罚下跌波动)", "inv_downvar"),
        CoreExpSpec("C2_erc", "Ledoit-Wolf 收缩协方差 ERC (考虑相关性)", "erc"),
        # C3: Core 内部满仓风险预算倾斜 (不空仓，弱势预算自动流向强势)
        CoreExpSpec("C3_rk_m", "内部排名倾斜 (1.5 / 1.0 / 0.5, 60d夏普, cap50%)", "tilt_rank", mom_win=60, tilt_high=1.5, tilt_low=0.5, max_cap=0.50),
        CoreExpSpec("C3_rk_s", "内部排名强倾斜 (2.0 / 1.0 / 0.3, 60d夏普, cap55%)", "tilt_rank", mom_win=60, tilt_high=2.0, tilt_low=0.3, max_cap=0.55),
        CoreExpSpec("C3_rk120", "内部排名倾斜 (1.5 / 1.0 / 0.5, 120d夏普, cap50%)", "tilt_rank", mom_win=120, tilt_high=1.5, tilt_low=0.5, max_cap=0.50),
        CoreExpSpec("C3_ma60", "内部均线倾斜 (>MA60预算1.5 vs <MA60预算0.5, cap50%)", "tilt_ma", ma_win=60, tilt_high=1.5, tilt_low=0.5, max_cap=0.50),
        CoreExpSpec("C3_ma120", "内部均线倾斜 (>MA120预算1.5 vs <MA120预算0.5, cap55%)", "tilt_ma", ma_win=120, tilt_high=1.5, tilt_low=0.5, max_cap=0.55),
        CoreExpSpec("C3_exp", "内部平滑指数倾斜 exp(0.5*sharpe_60d), cap55%", "tilt_score_exp", mom_win=60, max_cap=0.55),
        # C4: 扩桶
        CoreExpSpec("C4_bond", "Core 4桶: +国债ETF (cap40%, bond<=35%)", "add_bond_4", max_cap=0.40, allow_nearest_lot=True),
        CoreExpSpec("C4_cons", "Core 4桶: +消费ETF (cap40%)", "add_cons_4", max_cap=0.40),
    ]

    header = (
        f"{'Tag':<9} | {'Full CAGR':>9} | {'Sharpe':>6} | {'MaxDD':>7} | {'Calmar':>6} | "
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
            f"{spec.tag:<9} | {fm.cagr:>8.2%} | {fm.sharpe:>6.2f} | {fm.max_drawdown:>6.2%} | "
            f"{fm.calmar:>6.2f} | {fm.annual_turnover:>5.2f}x | {fm.worst_year_return:>6.2%} | "
            f"{(ism.sharpe if ism else 0.0):>6.2f} | {(oom.cagr if oom else 0.0):>7.2%} | "
            f"{(oom.sharpe if oom else 0.0):>7.2f} | {(oom.max_drawdown if oom else 0.0):>6.2%} | "
            f"{sm.sharpe:>5.2f} | {passed}/{total:>1} | {spec.desc}"
        )

    print("\n=== 分年度收益对比 (B0 vs Core 升级最优代表) ===")
    years = list(res_map["B0"].full_metrics.yearly_returns.keys())
    pick = ["B0", "C2_dnvar", "C3_rk_s", "C3_ma60", "C3_exp", "C1_def60"]
    print(f"{'Year':<6} | " + " | ".join(f"{t:>8}" for t in pick))
    for yr in years:
        vals = [res_map[t].full_metrics.yearly_returns.get(yr, 0.0) for t in pick]
        print(f"{yr:<6} | " + " | ".join(f"{v:>+8.2%}" for v in vals))


if __name__ == "__main__":
    main()
