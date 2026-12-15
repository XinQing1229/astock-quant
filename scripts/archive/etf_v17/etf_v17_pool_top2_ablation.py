"""Satellite Top 2 + 相关性阈值 (0.60/0.70/0.80) 与扩充低相关标的池消融实验。

严格只读 `data/quant.db` 与 `config/etf_strategy.yaml`，保持：
- Core = [SH510880 红利, SH513500 标普500, SH518880 黄金] (75%, inv_var, cap 50%)
- Satellite = 25%, 20日 slope_r2 + 20% vol_weighted_ret + MA30 + 周五定频
- 统一对齐截止日 2026-12-11，消除不同 ETF 最新交易日差异；严格 next_open + 万2.5不免5 + 4bps/10bps 滑点。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from etf_quant.backtest import BacktestResult, evaluate_gates, run_backtest
from etf_quant.config import EtfStrategyConfig, load_etf_config
from etf_quant.data import MarketDataBundle, load_etf_data_from_sqlite


@dataclass(frozen=True)
class PoolExpSpec:
    tag: str
    pool_name: str
    top_k: int
    exit_rank: int
    corr_threshold: float
    desc: str


def _run_one(
    base_cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    spec: PoolExpSpec,
    end_date: str,
) -> tuple[BacktestResult, BacktestResult, int, int]:
    cfg = base_cfg.model_copy(deep=True)
    cfg.meta.end_date = end_date
    cfg.satellite.pool_name = spec.pool_name
    cfg.satellite.top_k = spec.top_k
    cfg.satellite.exit_rank = spec.exit_rank
    cfg.satellite.corr_threshold = spec.corr_threshold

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

    p3 = list(base_cfg.pools["P3_cross_equity"])
    # 扩池 A：原 P3 + 4 只长历史低相关行业（军工/消费/医药/证券），与 Core 严格 0 重叠
    p_a = p3 + ["SH512660", "SZ159928", "SH512010", "SH512880"]
    # 扩池 B：原 P3 + 全部 7 只行业池（+半导体/新能源车/机器人），与 Core 严格 0 重叠
    p_b = p_a + ["SH512480", "SH515030", "SH562500"]
    # 扩池 C：扩池 A + 十年国债（攻防混合池）
    p_c = p_a + ["SH511260"]

    base_cfg.pools["P_A_10"] = p_a
    base_cfg.pools["P_B_13"] = p_b
    base_cfg.pools["P_C_11_bond"] = p_c

    all_codes = sorted(
        set(base_cfg.all_required_codes()) | set(p_b) | {"SH511260"}
    )
    data = load_etf_data_from_sqlite(
        db_path=Path(base_cfg.meta.db_path),
        codes=all_codes,
        start_date=base_cfg.meta.start_date,
        end_date=end_date,
    )
    print(f"Loaded DB: {data.dates[0]} .. {data.dates[-1]} ({len(data.dates)} days, {len(all_codes)} ETFs)")

    specs = [
        # Baseline
        PoolExpSpec("B0", "P3_cross_equity", 1, 2, 0.80, "基准: P3(6只) Top1 进1出2"),
        # Group 1: P3 Top2 + corr sweep
        PoolExpSpec("T2_60", "P3_cross_equity", 2, 3, 0.60, "P3(6只) Top2 进2出3 corr<=0.60"),
        PoolExpSpec("T2_70", "P3_cross_equity", 2, 3, 0.70, "P3(6只) Top2 进2出3 corr<=0.70"),
        PoolExpSpec("T2_80", "P3_cross_equity", 2, 3, 0.80, "P3(6只) Top2 进2出3 corr<=0.80"),
        PoolExpSpec("T2_no", "P3_cross_equity", 2, 3, 1.00, "P3(6只) Top2 进2出3 无相关性去重"),
        PoolExpSpec("T2_60e4", "P3_cross_equity", 2, 4, 0.60, "P3(6只) Top2 进2出4 corr<=0.60"),
        # Group 2: P_A (10只: P3 + 军工/消费/医药/证券)
        PoolExpSpec("PA_T1", "P_A_10", 1, 2, 0.80, "扩池A(10只) Top1 进1出2"),
        PoolExpSpec("PA_T2_60", "P_A_10", 2, 3, 0.60, "扩池A(10只) Top2 进2出3 corr<=0.60"),
        PoolExpSpec("PA_T2_70", "P_A_10", 2, 3, 0.70, "扩池A(10只) Top2 进2出3 corr<=0.70"),
        PoolExpSpec("PA_T2_80", "P_A_10", 2, 3, 0.80, "扩池A(10只) Top2 进2出3 corr<=0.80"),
        # Group 3: P_B (13只: P3 + 全7行业)
        PoolExpSpec("PB_T1", "P_B_13", 1, 2, 0.80, "扩池B(13只) Top1 进1出2"),
        PoolExpSpec("PB_T2_60", "P_B_13", 2, 3, 0.60, "扩池B(13只) Top2 进2出3 corr<=0.60"),
        PoolExpSpec("PB_T2_70", "P_B_13", 2, 3, 0.70, "扩池B(13只) Top2 进2出3 corr<=0.70"),
        PoolExpSpec("PB_T2_80", "P_B_13", 2, 3, 0.80, "扩池B(13只) Top2 进2出3 corr<=0.80"),
        # Group 4: P_C (11只: P_A + 十年国债)
        PoolExpSpec("PC_T1", "P_C_11_bond", 1, 2, 0.80, "扩池C(11只含债) Top1 进1出2"),
        PoolExpSpec("PC_T2_60", "P_C_11_bond", 2, 3, 0.60, "扩池C(11只含债) Top2 进2出3 corr<=0.60"),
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
        res, stress_res, passed, total = _run_one(base_cfg, data, spec, end_date=end_date)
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

    # Print OOS (2023+) pairwise correlation highlights inside P_B
    oos_rets = data.adj_close.loc[data.adj_close.index >= "2023-01-01", p_b].pct_change().dropna(how="all")
    corr = oos_rets.corr()
    pairs: list[tuple[float, str, str]] = []
    for i, c1 in enumerate(p_b):
        for c2 in p_b[i + 1 :]:
            val = float(corr.loc[c1, c2])
            if np.isfinite(val):
                pairs.append((val, c1, c2))
    pairs.sort(reverse=True)
    print("\n=== 2023–2026 OOS 高相关对 (corr > 0.60) ===")
    for val, c1, c2 in pairs:
        if val > 0.60:
            n1 = base_cfg.instruments.get(c1, None)
            n2 = base_cfg.instruments.get(c2, None)
            l1 = n1.name if n1 else c1
            l2 = n2.name if n2 else c2
            print(f"  {c1}({l1}) <-> {c2}({l2}): {val:.2f}")


if __name__ == "__main__":
    main()
