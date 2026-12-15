# ETF v1.7 历史消融实验脚本归档

本目录归档了 2026-12 期间针对 `v1.6.0-aggressive` 冻结基线开展的一系列离线消融实验脚本，以便保持 `scripts/` 根目录整洁并保留完整实验复现记录。

## 归档清单

- `etf_v17_ablation.py`：v1.7 综合消融对照实验
- `etf_v17_core_logic_ablation.py`：Core 底仓定权与再平衡逻辑消融
- `etf_v17_dir1_mean_reversion.py`：方向 1（均值回归叠加）探索实验
- `etf_v17_dir2_mtrp_bond.py`：方向 2（债券/MTRP 底仓增强）探索实验
- `etf_v17_pool_top2_ablation.py`：Satellite 标的池与 Top-1 vs Top-2 消融
- `etf_v17_satellite_logic_ablation.py`：Satellite 动量/均线/量价逻辑消融
- `etf_v17_timing_luck_ensemble.py`：调仓日择时运气与多窗口集成验证

> 后续新增消融实验请优先通过 `src/etf_quant/experiments.py` 或 `StrategyPlugin.run_research_study()` 参数化执行，不再在 `scripts/` 根目录散落一次性副本脚本。
