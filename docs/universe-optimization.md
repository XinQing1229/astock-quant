# AStock Quant 股票池优化方案

- **整理日期**：2026-12-09
- **用途**：针对当前生产股票池 `csi800_liq1000`（`v1`）梳理现状基线、口径隐患与分阶段优化方案，与 `docs/optimization.md` 中的 PIT 与回测真实性主线衔接。
- **适用约束**：个人 A 股纯多头账户（模拟盘 20 万 / 实盘 10 万），周频截面量价 Alpha，最多 8 只集中持仓，弱势期切换跨类避险 ETF。
- **状态说明**：本文为待执行优化方案。基线数据采样自 `2026-12-09` 本地 `data/quant.db` 与 `config/default.yaml`，实施前应在当前环境复核。

## 1. 现状诊断与核心基线

当前生产发布 `v1` 采用 `csi800_liq1000` 宽池预设（定义见 `src/astock_quant/data/universe.py` 与 `config/default.yaml`），由 **沪深300 + 中证500 + 中证1000** 叠加 **4 只跨类避险 ETF** 构成。

### 1.1 当前股票池构成（采样自 `data/quant.db`）

| 类别 | 标的标签 / 来源 | 启用数量 | 说明 |
|---|---|---:|---|
| 沪深300 | `universe:hs300` | 300 | 大盘核心成分股 |
| 中证500 | `universe:zz500` | 500 | 中盘成长/周期成分股 |
| 中证1000 | `universe:zz1000` | 1,000 | 中小盘高弹性成分股 |
| 跨类避险 ETF | `universe:defensive_etf` | 4 | 国债 `SH511010`、黄金 `SH518880`、标普500 `SH513500`、纳指 `SH513100` |
| 手动残留个股 | 无 `universe:*` 标签 | 1 | 亨通光电 `SH600487`（当前无持仓） |
| **合计启用** | — | **1,805** | 另有 20 只 A 股宽基/行业 ETF 处于停用状态 |

### 1.2 数据质量与过滤基线

- **行情覆盖**：1,801 只启用股票 100% 有日线数据（最新交易日 `2026-12-09`），无缺失标的，无不足 65 根 K 线的标的；申万一级行业与流通市值（`float_mv`）覆盖率均为 100%。
- **流动性分布**：近 20 日日均成交额（ADV20）低于 5,000 万元的仅 56 只（3.1%）；全池 20 分位 ADV20 为 **1.11 亿元**，中位数 **2.49 亿元**。按 `liquidity_bottom_pct: 0.20` 剔除尾部 20% 后，每日有效打分池约 **1,440 只**，对 10–20 万资金无冲击成本压力。
- **风险标记现状**：尽管 `enable_fundamental_filter: true`，当前 `instruments` 表中启用股的 `fundamental_risk = 1` 与 `is_st = 1` 均为 **0 只**。
- **PIT 快照现状**：`universe_snapshots` 中 `csi800` 有 28 期历史季度快照（`2020-01-01` ~ `2026-10-01`，共 47,568 条），但 `csi800_liq1000` 仅有 `2026-12-08` 最新 1 期（1,800 条）。

### 1.3 总体评估

整体架构合理：1,800 只宽池与截面量价/尾部稳健因子（`volume_price_alpha` 35% + `tail_stability` 30% + `trend_quality` 20% + `pullback_control` 15%）高度匹配；`defensive_etfs_only: true` 将 A 股 ETF 与个股截面彻底解耦，避免了重复暴露。主要短板集中在 **PIT 回测口径错位、基本面排雷未生效、大池排名门槛过陡、池子治理细节** 四个方面。

## 2. 优先级优化清单

### P0：消除口径错位与踩雷风险

#### 2.1 对齐实盘股票池与历史 PIT 快照口径

- **问题**：`src/astock_quant/data/universe.py` 中的 `fetch_historical_index_constituents` 依赖 BaoStock，仅支持 `hs300`、`zz500`、`sz50`，不支持中证1000（`000852`）历史成分拉取。这导致历史 PIT 快照只覆盖 `csi800`（800 只），而实盘运行的是 `csi800_liq1000`（1,800 只）：
  - 若开启 `--pit` 回测，测试的是中证800 池，无法反映实盘中证1000 成分的表现；
  - 若关闭 `--pit` 直接回测当前 1,800 池，中证1000 部分会引入严重的幸存者偏差。
- **方案（二选一明确主口径）**：
  1. **路线 A（推荐，保留 1,800 宽池）**：为中证1000 补充历史季度成分数据源（或引入“中证800 PIT 成分 + 全市场按 `list_date`/`delist_date` 与当时流动性/成交额动态筛选的次 1,000 只可交易池”作为因果 PIT 代理池），并回填至 `universe_snapshots`（`universe_name="csi800_liq1000"`），同时联动退市股历史补录（对应 `docs/optimization.md` 第 3.10 节）。
  2. **路线 B（快速收口，先求口径严格一致）**：在补齐中证1000 历史 PIT 数据前，将生产与研究统一收敛到 `csi800`（800 只，28 期历史 PIT 已齐备），待中证1000 历史成分与退市数据补齐后再切回 `csi800_liq1000`。
- **验收**：
  - 回测与实盘使用同一 `universe_name`；
  - 调用 `audit_pit_snapshot_coverage` 检查，历史每期快照的 `data_missing_ratio` 处于可接受水平，且 `non_pit_dates` 有明确披露而非静默用今日成分回填。

#### 2.2 核查并固化季度基本面排雷链路

- **问题**：配置已开启 `enable_fundamental_filter: true`，但库内 1,801 只启用股票中 `fundamental_risk = 1` 为 **0 只**。在 8 只集中持仓结构下，中证1000 若缺乏有效基本面排雷（连续两年亏损、每股净资产为负、非标审计意见），单票暴雷会直接击穿组合风控。
- **方案**：
  1. 立即执行一次 `astock watchlist screen-fundamentals`，核查 `fetch_fundamental_risk_map`（AKShare `stock_yjbb_em`）是否因接口变动或限流导致静默返回空字典 `{}`。
  2. 补强 `src/astock_quant/data/universe.py` 中 `fetch_fundamental_risk_map` 的可观测性与容错：接口失败或覆盖率低于阈值（例如 `< 80%`）时输出 `WARNING` 并记录在巡检告警中，不再静默将风险标记保持为 `False`。
  3. 增加审计意见非标与 ST 状态历史同步（当前 `fetch_fundamental_risk_map` 只拉了每股净资产和净利润，未实际填充 `audit_opinion` 参数）。
  4. 将基本面排雷纳入财报季后的定期维护 SOP（每年 5 月初年报/一季报、9 月初中报、11 月初三季报后各执行一次）。
- **验收**：
  - `astock watchlist screen-fundamentals` 评估覆盖率 `>= 90%`，明确输出命中排雷标的清单与原因；
  - 命中 `fundamental_risk = 1` 的标的在 `preclose` / `review` 与回测中被稳定拦截新开仓。

### P1：参数与截面过滤适配 1,800 宽池

#### 2.3 将排名防抖门槛从绝对值切换为分位数口径

- **问题**：`config/default.yaml` 当前使用绝对排名 `enter_rank_top_k: 12`、`exit_rank_top_k: 85`。在约 1,440 只有效股票池中，这等价于前 **0.8%** 开仓、跌出前 **5.9%** 轮出；相比 300/800 池显著收紧，容易导致持仓向极少数短期高波动小盘股集中并推高换手。
- **方案**：`src/astock_quant/portfolio/allocator.py` 已内置 `enter_rank_pct` 与 `exit_rank_pct` 逻辑（当非空时按有效池数量动态换算 `top_k`）。建议在 Walk-Forward 样本外对照实验中测试以下候选组合，替代写死的绝对值：
  - 方案 1（紧开宽留）：`enter_rank_pct: 0.015`（约 Top 22）、`exit_rank_pct: 0.12`（约 Top 173）
  - 方案 2（适中换手）：`enter_rank_pct: 0.02`（约 Top 29）、`exit_rank_pct: 0.15`（约 Top 216）
- **验收**：在相同 PIT 样本与 `next_open` 撮合下做 Walk-Forward 对比，确认年化换手率下降且样本外 Sharpe / 最大回撤未恶化后，再通过草稿发布中心升级。

#### 2.4 统一双处流动性门槛参数，避免语义混淆

- **问题**：`config/default.yaml` 中同时存在两处 `min_avg_daily_amount`：
  - `universe.min_avg_daily_amount: 50000000.0`（宽池打分前硬下限 5,000 万）
  - `strategy.min_avg_daily_amount: 30000000.0`（事前风控网关下限 3,000 万）
  并且当前全池 20 分位 ADV20 已达 1.11 亿元，`liquidity_bottom_pct: 0.20` 实际远比 5,000 万硬下限更严格（低于 5,000 万的仅 3.1%）。
- **方案**：
  1. 明确分工：`universe.min_avg_daily_amount` 保持为绝对流动性底线（防止熊市成交萎缩期全市场缩量时，仅靠 20% 分位仍放入低流动性小票），`strategy.min_avg_daily_amount` 作为单标事前风控兜底（仅在手动标的或脱池保护态生效），在配置注释中写明层级关系。
  2. 在 `data audit` 或 `preclose` 报告中展示当日宽池过滤漏斗（原始启用数 -> 流动性过滤后 -> 基本面/ST 过滤后 -> 实际参与打分数），便于观察牛熊切换期有效池收缩幅度。
- **验收**：每次决策与回测日志可清晰追溯有效打分池数量变化。

#### 2.5 清理手动残留标的并规范池子治理流程

- **问题**：`SH600487`（亨通光电）无 `universe:*` 标签且当前无持仓，属于历史手动添加后的残留启用标的。在规则化宽池中保留无标签个股会破坏池子纯净度，且在自动同步指数成分时不会被 `deactivate_removed` 清理。
- **方案**：
  1. 确认无需单独跟踪后，执行 `astock watchlist remove SH600487`（或在 Web 后台 `/admin/universe` 草稿股票池移除并发布新版本）。
  2. 约定治理规范：原则上不向规则化宽池手动塞入零散个股；确需临时观察的个股在 `notes` 中显式标注 `manual:<reason>`，由发布中心审计留痕。
- **验收**：生产发布版本 `resolved_universe_json` 中除 4 只避险 ETF 外，全部股票均具备明确的 `universe:*` 成分标签。

### P2：中长期增强（按收益验证推进）

#### 2.6 风格与大小盘暴露监控

- **背景**：引入 1,000 只中证1000 后，中小盘标的在数量上占 55.6%。虽然已有 `neutralize_strength: 0.70`（行业 + `log(ADV20)` 中性化）与 `style_benchmarks`（`SH000300` / `SZ399006` / `SH000852`），但当小盘量价因子占优时，组合仍可能阶段性集中在中证1000。
- **建议**：
  - 定期通过 `astock factor-lab` 检查 Top-K 组合的 Barra 风格暴露（重点看 `Size` 与 `Volatility`）；
  - 待 `float_mv` 历史 PIT 快照补齐后，再评估是否将 `universe.use_float_mv_neutralize` 从 `false` 切为 `true`（当前为保证回测与实盘一致，保持 `log(ADV20)` 中性化是正确的，切勿单独在实盘开启）。

#### 2.7 避险 ETF 池定期复核

- **背景**：当前 4 只跨类避险 ETF（国债 `SH511010`、黄金 `SH518880`、标普500 `SH513500`、纳指 `SH513100`）覆盖利率债、商品、美股，结构简洁。
- **建议**：
  - 结合 `etf_max_premium_rate: 0.03` 持续监控跨境 ETF（`SH513500`、`SH513100`）的高溢价拒买频率；若因持续高溢价导致弱势期避险仓位打不满，可评估增加流动性好、溢价率低的替代跨境/红利低波或短融/政金债 ETF（如 30 年国债/短融 ETF），但避险池总数建议控制在 4–6 只以内，避免分散。

## 3. 推荐实施顺序

| 阶段 | 动作 | 对应命令 / 代码位置 | 预期产出 |
|---|---|---|---|
| **第 1 步（立即可做）** | 清理手动残留标的 `SH600487`；运行并核查基本面排雷 | `astock watchlist remove SH600487`；`astock watchlist screen-fundamentals` | 池子纯净；确认基本面排雷是否生效及命中名单 |
| **第 2 步（短期优先）** | 决定回测/实盘口径对齐方案（补齐中证1000 PIT 代理快照，或暂收敛至 `csi800`） | `src/astock_quant/data/universe.py`；`astock watchlist backfill-snapshots` | 消除回测与实盘池错位及幸存者偏差 |
| **第 3 步（研究验证）** | 在对齐后的 PIT 数据上做 `enter_rank_pct` / `exit_rank_pct` Walk-Forward 对照 | `config/default.yaml`；`astock walk-forward --fill next_open --pit` | 选出换手与收益更均衡的大池排名阈值并发布 `v2` |
| **第 4 步（持续治理）** | 补强排雷失败告警、增加过滤漏斗统计、每季度财报季后定时刷新 | `src/astock_quant/data/universe.py`；`src/astock_quant/cli/app.py` | 股票池维护自动化、异常可观测 |

## 4. 不建议做的事项

- **不建议盲目扩大到全 A 股（5,000+ 只）**：当前 1,800 池已覆盖沪深核心大中小盘，再纳入微盘股和北交所会显著增加停牌、退市、滑点与数据同步耗时（当前 1,808 标的增量同步约 95 秒），性价比低。
- **不建议将 A 股宽基/行业 ETF 混回个股截面池**：继续坚持 `defensive_etfs_only: true`，避免与个股重复计提风险暴露。
- **不建议在未补齐历史 `float_mv` PIT 前开启 `use_float_mv_neutralize: true`**：否则会导致实盘用流通市值中性化、回测用 `log(ADV20)` 中性化的口径分裂。
