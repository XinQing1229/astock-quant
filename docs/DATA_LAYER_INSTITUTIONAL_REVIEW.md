# AStock Quant 数据层机构级差距审查报告

> **审查日期**：2026-12-09  
> **审查对象**：`src/astock_quant/data/`、`src/astock_quant/storage/`、`config/default.yaml`、`README.md`、`docs/todo.md` 及 `data/quant.db` 实际数据  
> **对照基准**：专业量化机构数据层的通行做法（PIT 数据库、多源交叉校验、下单前数据门禁、内容级血缘、可回滚迁移）  
> **边界约束**：本项目定位为「10–50 万 RMB + 工作日 14:30 手工下单 + Top 5–8 集中持仓」的个人工具，本报告的改造建议以此为上限，不引入 Level-2、分钟历史、分布式存储等超出定位的组件。

---

## 0. 一句话结论

**数据层在个人工具里已属上游：复权重建、质量门禁、版本血缘都比一般散户工具强；但离机构级差在三件事——闸门没护住真正下单的那一步、多源冗余名存实亡、PIT 与终验没闭环。**

本报告不重复 `docs/todo.md` 已记录的 Phase D 修复叙事，而是基于**当前代码与数据库实证**，找出仍然存在的、会影响实盘资金安全与研究结论可信度的缺口。

---

## 1. 审查范围与方法

### 1.1 代码审查范围

| 模块 | 文件 | 规模 |
| :--- | :--- | ---: |
| 多源采集 | [providers.py](../src/astock_quant/data/providers.py) | 1,545 行 |
| 同步与增量编排 | [market_data.py](../src/astock_quant/data/market_data.py) | 1,483 行 |
| 股票池 / PIT 快照 | [universe.py](../src/astock_quant/data/universe.py) | 1,421 行 |
| 公司行为 | [corporate_actions.py](../src/astock_quant/data/corporate_actions.py) | 501 行 |
| 入库校验与巡检 | [quality.py](../src/astock_quant/data/quality.py) | 513 行 |
| 代码与规则 | [symbol.py](../src/astock_quant/data/symbol.py) | 363 行 |
| 持久化与血缘 | [db.py](../src/astock_quant/storage/db.py) | 2,516 行 |
| 迁移 | [migrations.py](../src/astock_quant/storage/migrations.py) | 550 行 |
| 调度 / 门禁 | [daily_runner.py](../src/astock_quant/scheduler/daily_runner.py)、[service.py](../src/astock_quant/service.py) | — |

### 1.2 数据库核验方法

本次**未重新运行** `astock data audit --strict`，而是直接对 `data/quant.db` 执行只读 SQL，核验关键指标的真实状态（见附录 A）。原因：文档记录的 audit 结论是 2026-12-09 早些时候的快照，而本审查需要确认「代码宣称」与「当前库状态」是否一致。

> 数据来源标注：凡引用 `docs/todo.md` 中的测试数、告警数（如 `175 passed`、`WARN=1829`），均标注为「文档记载」，不作为本次独立验证结果。

---

## 2. 现状核验

### 2.1 数据库实证（2026-12-09 直查）

| 指标 | 实测值 | 判读 |
| :--- | :--- | :--- |
| Schema 版本 | `user_version = 6` | 与文档一致 |
| 数据版本 | 2 条；最新 `bars_revision=7173`，`dataset_hash=005ed9ca97082459` | 血缘已落地 |
| 行情行数 / 最新日 | 2,825,131 行 / 2026-12-08 | 与文档一致 |
| 最新日脏复权（`dirty_af1`） | **0** | D0-1 门禁有效 |
| 负送转（`bonus_shares_ratio < 0`） | **0** | D0-4 门禁有效 |
| VWAP 单位越界 | **0** | D1-1 归一化有效 |
| 隔离表 `data_quarantine` | **0 行** | 当前无异常批次 |
| 交易日历 | 2020-01-02 ~ 2026-12-31，1,697 行 | 覆盖充分 |
| 数据源分布 | tencent **1,820** / 共 1,828；baostock 1；空 7 | **单点依赖，99.6%** |
| 公司行为来源 | provider 11,472 / inferred 2,250；负送转 0 | 官方源为主 |
| `universe_snapshots` | csi800 **28 期**（2020-01-01~2026-10-01）；csi800_liq1000 **1 期**（2026-12-08） | **PIT 稀疏** |
| 快照字段填充 | `float_mv > 0`：**0 / 49,368**；`industry` 非空：48,366；`fundamental_risk=1`：102（仅最新） | **PIT 字段缺失** |
| `instruments.delist_date` | **全空（0 / 1,828）** | **退市信息缺失** |
| 实验记录 | 27 条；新 `dataset_hash` 下仅 **1 条**（id=27） | **终验未闭环** |
| 新数据下 alpha_static/close | 年化 **2.99%**、夏普 **0.14**、IR **0.037**、最大回撤 21.4% | 与修复前 12.75%/0.75/0.30 **结论逆转** |

### 2.2 已经达到机构级水平的能力

这些不是「待办」，而是已经落地、应保持的能力：

1. **复权唯一真值源**：不复权 OHLC + 官方 CA 构造标准乘法复权因子，仅在除权日变化（[market_data.py:1151](../src/astock_quant/data/market_data.py#L1151)、[db.py:2245](../src/astock_quant/storage/db.py#L2245) 的 `adj_method`）。
2. **入库 fail-closed 校验**：VWAP 区间、脏复权归 1、无 CA 的因子崩塌均在摄入时拦截并写隔离表（[quality.py:20](../src/astock_quant/data/quality.py#L20)、[market_data.py:296](../src/astock_quant/data/market_data.py#L296)）。
3. **全库 audit 阻断复盘**：`audit --strict` 发现 ERROR 时 daily review 直接中止并推送告警（[daily_runner.py:118](../src/astock_quant/scheduler/daily_runner.py#L118)）。
4. **数据版本与实验血缘**：`dataset_hash` + `data_versions` + 实验 `params_json.data_version` 绑定（[db.py:2226](../src/astock_quant/storage/db.py#L2226)、[service.py:2575](../src/astock_quant/service.py#L2575)）。
5. **SQL 事务与 WAL**：可重入事务（`BEGIN IMMEDIATE` + SAVEPOINT）、WAL 模式、外键开启（[db.py:60](../src/astock_quant/storage/db.py#L60)）。
6. **规则 PIT 化**：`limit_rules` 已按 `board / effective_from / is_st` 记录 12 条涨跌停规则。

---

## 3. 对比矩阵：本项目 vs 机构级数据层

| 维度 | 本项目现状 | 机构级通行做法 | 差距等级 |
| :--- | :--- | :--- | :---: |
| 下单前数据门禁 | 仅 review 模式强制 | 所有产生交易指令的路径强制，失败即拒单/降级 | **P0** |
| 多源冗余 | 99.6% 单源，对账函数未接线 | 主源 + 对账源逐日交叉校验，差异自动隔离 | **P0** |
| 数据版本变更后的结论冻结 | 6 组终验只跑 1 组 | 全量重跑 + 冻结 + 新旧禁止混算 | **P0** |
| PIT 成分 / ST / 退市 / 停牌 | 快照稀疏，退市日期全空 | 按生效日存储，回测严格 as-of 取数 | **P1** |
| 基准口径 | 价格指数，股息计入 Alpha | 全收益指数，或拆列披露股息差 | **P1** |
| ETF 公司行为 | 跳过非个股，仍走 hfq | 与个股统一 CA 链路 | **P1** |
| 数据契约 | 7 标量 hash，无字段级 schema 版本 | 内容寻址 hash + schema 版本 + 空值语义 | **P1** |
| 存储引擎 | 单文件 SQLite，2.8M 行 | 列式存储 / 特征库（本项目明确暂缓） | P2 |
| 重试与限流 | 线性 sleep + 关键字冷却 | 指数退避 + 抖动 + 源配额 + 半开探测 | P2 |
| 告警分级 | 主路径有 webhook，preclose 仅 warnings | SLA 指标看板 + 分级告警 + 告警疲劳治理 | P2 |

---

## 4. P0 差距：直接影响实盘资金安全与结论可信度

### P0-1　数据闸门只护复盘，不护 14:30 下单

**证据**

- [service.py:1014](../src/astock_quant/service.py#L1014)：`validate_decision_data_readiness(...)` 被包在 `if mode == "review" and len(items) >= 20:` 内。
- [service.py:416](../src/astock_quant/service.py#L416)：该函数本身覆盖复权因子完整性、基准当日覆盖、非停牌池覆盖率 ≥98%，设计是完整的——只是没用在刀刃上。
- [daily_runner.py:118](../src/astock_quant/scheduler/daily_runner.py#L118)：全库 audit 只在 `eff_slot == "review"` 分支；preclose 分支直接 `generate_dual_decisions(mode="preclose", auto_sync=True)`，同步失败仅进 `warnings`，无 webhook。

**机构做法**：任何能够产生交易指令的路径，下单前必须通过同一套数据 SLA 检查（新鲜度、覆盖率、复权完整性、基准就绪）。未达标时系统应拒绝生成可执行清单或自动降级为「观望」，而不是带着脏数据出指令。

**建议改造**

1. 将 `validate_decision_data_readiness` 的调用从 `mode == "review"` 条件中移出，放到 `generate_dual_decisions` 的公共入口，对 review 与 preclose 一视同仁。
2. preclose 模式下，快照尚未收盘，覆盖率判定需使用「上一交易日收盘 bar + 当日实时快照拼 K」的组合口径，避免把正常的盘中未闭合误判为数据缺失。
3. 增加一个**轻量 audit**（只查最新日脏复权比例、日历新鲜度、基准覆盖，不做全库 280 万行扫描），在 preclose 前执行；全库 audit 仍保留在 review。
4. 仅显式 `--force` 可绕过，且必须在生成的报告中写入「数据门禁已绕过」水印。

**验收标准**：构造「最新日 1,482 只 `adj_factor=1` + 行情已到当日」的脏库，分别运行 review 与 preclose，两者都必须拒绝出指令；正常库下 preclose 不因盘中未闭合而误阻断。

---

### P0-2　双源对账是死代码，多源冗余名存实亡

**证据**

- [market_data.py:333](../src/astock_quant/data/market_data.py#L333) 定义 `reconcile_with_secondary_source`，全项目唯一调用点是 `tests/test_phase_d1_platform.py:266`；`cli/app.py`、`service.py`、`scheduler/daily_runner.py` 均未调用。
- DB 实证：`sync_state.last_source` 分布为 tencent 1,820 / 1,828（99.6%），baostock 1，空 7。
- [providers.py:1155](../src/astock_quant/data/providers.py#L1155) 的 fallback 链（tencent → akshare → baostock）只在主源**抛异常或返回空**时才切换，不做逐日一致性校验。
- README 第 11 行宣称「免费多源拉取……BaoStock 兜底」，容易让人误以为已有双源校验。

**机构做法**：行情主源和对账源必须独立，逐日比对价格、成交量、复权因子；差异超过阈值（如收盘价 0.5%、成交量 5%）自动隔离该标的并告警，同时记录源的覆盖率、延迟、成功率等健康指标。

**建议改造**

1. 把 `reconcile_with_secondary_source` 接入日常流程：每日 review 同步后对**全池近 5 个交易日**做对账，对**当前持仓 100%** 做近 20 日对账。
2. 对账差异写入 `data_quarantine`，并按标的汇总通过 webhook 推送；连续 N 日对账失败的源自动降权。
3. 在 `sync_all` 的 `last_sync_summary` 中增加 `reconcile_mismatched` 指标，纳入审计。
4. 文档措辞从「多源拉取」改为「主源 + 对账源」，避免能力夸大。

**验收标准**：人为把某标的收盘价改成主源值 ×1.05，对账必须识别为差异并落隔离表 + 告警；正常库对账误报率为 0。

---

### P0-3　终验只跑 1/6 组，且结论已逆转

**证据**

- `research_experiments` 共 27 条；按 `params_json.data_version.dataset_hash` 分组，新 hash `005ed9ca97082459` 下只有 1 条（id=27，`wf_final_4a3fa6_alpha_static_close`）。
- 该条指标：年化 **2.99%**、夏普 **0.14**、信息比率 **0.037**、最大回撤 21.4%、年化换手 10.3x。
- `docs/todo.md` 第六节「数据修复前」对照表中 `alpha_static/close` 为年化 12.75%、夏普 0.75、IR 0.30。
- [docs/todo.md:228](todo.md#L228) 仍写「实验 25 条历史记录，待重跑终版 Walk-Forward」，文档落后于数据库。
- 实验 id=27 的 tag 名为 `wf_final_4a3fa6_...`（含旧 hash 前缀 `4a3fa6`），但 `params_json.data_version.dataset_hash` 是 `005ed9ca...`，tag 命名与血缘字段不一致。

**机构做法**：数据版本是实验的一等公民。任一底层数据变更（行情重写、CA 补录、 Universe 快照更新）都必须触发全量重跑并冻结结论；不同数据版本的 DSR / trial_count 不可混算。

**建议改造**

1. 基于 `dataset_hash=005ed9ca97082459` 补齐 **3 引擎 × 2 撮合 = 6 组** Walk-Forward（`alpha_static` / `alpha_icir` / `alpha_ml` × `close` / `next_open`），全部 `--save-exp`。
2. 生成「修复前 vs 修复后」完整对照表，替换 `docs/todo.md` 第六节，并同步修正 Gate 0 状态描述。
3. 统一实验 tag 命名规则：`wf_<dataset_hash前8>_<engine>_<fill>_<yyyymmdd>`，与血缘字段同源生成。
4. 在新结论出来前，**不要按旧表调参**，也不要在 README 中保留旧收益数字。

**验收标准**：`research_experiments` 中新 hash 下恰有 6 条完整 OOS 记录，`docs/todo.md` 对照表与库内指标一致，所有 tag 与 `dataset_hash` 自洽。

---

## 5. P1 差距：PIT 口径、基准与可复现性

### P1-1　PIT 快照稀疏，关键字段系统性缺失

**证据**

- `universe_snapshots`：csi800 28 期（2020-01-01 至 2026-10-01，约年度/半年度），`csi800_liq1000` 仅 1 期（2026-12-08）。
- 49,368 行快照中 `float_mv > 0` 为 **0**，`fundamental_risk=1` 仅 102 行且只在最新快照，`industry` 非空 48,366 行。
- `instruments.delist_date` **全空**（0/1,828），历史退市标的无法在主数据中表达。
- [docs/todo.md:95](todo.md#L95) 的 D0-5 已识别该问题，短期以 `log(ADV20)` 中性化替代 `log(float_mv)`，但 PIT 本身仍未闭环。

**机构做法**：成分、行业、ST 状态、停牌/复牌、退市、财务报表均按 `effective_from / effective_to` 存储，每条带来源与公告日期；回测按 `as_of_date` 严格取当时可知信息，缺失显式标注而非静默丢弃。

**建议改造（最小闭环）**

1. 扩展已有的 `limit_rules` 思路，新增 `security_status_history(code, effective_from, effective_to, is_st, is_suspended, is_delisted, source)`，把 ST 变更、退市、长期停牌按日落表。
2. 快照中 `float_mv = 0` 的行必须明确标记为 `data_missing`，而不是伪装成合法的 0；回测启动时输出 PIT 覆盖率与缺失率。
3. 拿不到历史成分的区间，在回测报告中显式标注「非 PIT 区间 + 潜在生存偏差」，禁止用当前成分回填。
4. `fundamental_risk` 按季度公告日期写入快照，而非只标最新。

**验收标准**：随机抽 10 个历史日期，`backtest` 取到的 Universe 与快照表一致；任一 `float_mv=0` 的快照行在中性化时被跳过而非当作 0 值参与计算。

---

### P1-2　基准是价格指数，股息被计入 Alpha

**证据**：个股已切换为官方 CA 乘法复权，但 `SH000300` 等基准 `adj_factor=1`（指数价格收益）。[docs/todo.md:69](todo.md#L69) 的 D0-2 已明确识别：「用其做基准会把股息算成 Alpha，每年约 2% 量级」。

**机构做法**：使用全收益指数（如 `H00300`）作为业绩比较基准；若数据源不可用，必须在归因中拆分价格收益与股息收益并披露口径。

**建议改造**

1. 验证 AKShare / BaoStock 对全收益指数（H00300、H00906 等）的可用性与历史深度。
2. 可用则切换基准；不可用则在 `backtest/metrics.py` 与 Web 看板拆列「价格超额」「估算股息差」，并在报告中固定标注口径。
3. 不要在同一个对照表里混用价格基准与全收益基准。

---

### P1-3　ETF 公司行为未接入统一复权链路

**证据**：[market_data.py:1169](../src/astock_quant/data/market_data.py#L1169) 的 `rebuild_multiplicative_bars` 对 `atype != AssetType.STOCK` 直接 `continue`，4 只避险 ETF（国债/黄金/标普500/纳指）仍走旧 hfq 路径；对应 TODO 为 D2-3。

**机构做法**：ETF 分红、拆分与个股一样按除权除息日做乘法复权，避免分红日价格跳变触发假止损。

**建议改造**：建立 ETF 最小 CA 表（除息日、每份分红、拆分比例），先覆盖 4 只避险 ETF；若短期拿不到官方源，至少在除息日前后 1 日禁用硬止损触发并在报告中标注。

---

### P1-4　数据契约深度不足

**证据**：[db.py:2245](../src/astock_quant/storage/db.py#L2245) 的 `dataset_hash` 由 7 个标量字段（bars_revision / bars_count / bars_max_date / ca_count / calendar_max_date / universe_snapshot_date / adj_method）拼成。同一 hash 下逐标的 bar 仍可能被重写而不改变 hash。TODO D2-4（schema 版本与空值语义）仍为 `[ ]`。

**机构做法**：数据版本内容寻址（对实际内容做分片哈希），字段级 schema 版本，明确 0 / NULL / 缺失的语义并在写入前校验。

**建议改造**：在 `compute_current_data_version` 中增加按分片的内容哈希（如按 `code` 分桶后对 `(code, trade_date, raw_close, adj_factor, volume, amount)` 做 CRC32/SHA 聚合），并把 schema 版本写入 `DataBar` 模型；空值语义写入 `docs/` 数据字典。

---

## 6. P2 差距：工程与运维

### P2-1　重试与限流策略偏简单

[providers.py:1318](../src/astock_quant/data/providers.py#L1318) 的重试等待是 `request_delay_sec * attempt`（线性），冷却触发依赖错误文本关键字匹配（[providers.py:1315](../src/astock_quant/data/providers.py#L1315)，匹配「限流 / 断开了连接 / 429 / Too Many Requests」）。机构做法为指数退避 + 随机抖动、按源配额管理、冷却半开探测。建议做小幅改造，不影响现有接口。

### P2-2　告警噪音与覆盖缺口

- 同步失败 webhook 仅在 review 分支；preclose 失败只进 `warnings`。
- `docs/todo.md` 记载 audit `WARN=1829`，主要为交易日历预载至 2026-12-31 导致的 `stale_symbol` 提示——在 audit 中按「最近 N 日」而非全年日历判定陈旧，可显著降低噪音、避免告警疲劳。
- 建议增加轻量 SLA 指标（覆盖率 / 新鲜度 / 对账差异 / 源成功率）的周期性汇总推送。

### P2-3　特征重算成本

2.8M 行 × 29 因子 × 1,800 只，回测与 ML 每次从 SQLite 重建特征。尊重 `docs/todo.md` 的「暂缓 Parquet/DuckDB 双存储」决策，不建议引入新存储引擎；可按 `dataset_hash` 把已算好的因子矩阵缓存为 Parquet/NPZ，命中即复用，仅在新数据版本时失效。

---

## 7. README 与文档漂移

| README / 文档位置 | 现状 | 问题 |
| :--- | :--- | :--- |
| [README.md:26-52](../README.md#L26) 架构图 | 缺少 `data/quality.py`、`corporate_actions.py`、`universe.py`、`scheduler/`、`strategy/factors/`、`strategy/models/`、`research/experiments.py`、`research/validation.py`、`portfolio/conditional_orders.py` | 架构图落后于代码 |
| [README.md:132](../README.md#L132) 快速上手 | 写 `uv run astock sync` | 历史运行证实 `astock data sync` 不存在（`No such command 'sync'`）；实际入口是 `astock sync` |
| README 核心特性 | 宣称「双源拉取」 | 实际 99.6% 单源，对账未接线（见 P0-2） |
| README 未提及 | `audit --strict`、`data snapshot`、`data version`、1801 只宽池 | 已落地能力未被文档覆盖 |
| `docs/todo.md:228` Gate 0 状态 | 「25 条历史记录，待终验」 | 库内已有 27 条，其中 1 条新版本终验 |

文档宣称与代码能力错位，是机构评审中的扣分项。建议以本报告及库内实证为准，统一更新 README 架构图、命令表与特性边界。

---

## 8. 优先执行路线与验收

| 顺序 | 任务 | 对应差距 |  why now  | 验收 |
| :---: | :--- | :--- | :--- | :--- |
| 1 | preclose 强制数据门禁 + 轻量 audit | P0-1 | 直接保护 14:30 实盘下单 | 脏库下 review/preclose 均拒绝出指令 |
| 2 | 双源对账接入日常流程 + 源健康指标 | P0-2 | 发现静默数据错误，堵住单点 | 差异样本能被隔离并告警 |
| 3 | 补齐 6 组新数据 Walk-Forward + 更新文档 | P0-3 | 结论已逆转，旧表不可再用 | 6 条新 OOS 记录 + 文档同步 |
| 4 | PIT 最小闭环（ST/退市/停牌 + 缺失标注） | P1-1 | 回测可信度的根 | 历史 as-of 取数可复现 |
| 5 | 全收益基准验证 / 拆列披露 | P1-2 | 消除约 2%/年口径偏差 | 报告有明确基准口径 |
| 6 | ETF CA + 数据契约 + P2 优化 | P1-3, P1-4, P2-* | 按研究需求排期 | 逐项单测与对照 |

**明确不做**（维持 `docs/todo.md` 暂缓项）：分钟/Level-2 历史、QMT/PTrade 对接、CVXPY 凸优化、股指期货/期权对冲、SQLite → Parquet/DuckDB 双存储引擎迁移、每日 6 时点盘中快照采集。这些与「10–50 万手工下单 + 集中持仓」定位不匹配或收益低于维护成本。

---

## 附录 A：本次核验使用的只读 SQL

```sql
-- 数据版本与血缘
SELECT COUNT(*), MAX(bars_revision), MAX(bars_max_date) FROM data_versions;
SELECT created_at, bars_revision, dataset_hash, bars_count, bars_max_date
FROM data_versions ORDER BY version_id DESC LIMIT 1;

-- 实验按数据版本分组
SELECT CASE WHEN params_json LIKE '%005ed9ca%' THEN 'new' ELSE 'old' END, COUNT(*)
FROM research_experiments GROUP BY 1;

-- PIT 快照覆盖与字段填充
SELECT universe_name, COUNT(DISTINCT as_of_date), MIN(as_of_date), MAX(as_of_date)
FROM universe_snapshots GROUP BY universe_name;
SELECT COUNT(*), SUM(float_mv > 0), SUM(industry != ''), SUM(fundamental_risk = 1)
FROM universe_snapshots;

-- 主数据缺口
SELECT COUNT(*), SUM(list_date != ''), SUM(delist_date != ''), SUM(industry != ''),
       SUM(float_mv > 0), SUM(fundamental_risk)
FROM instruments;
SELECT source, COUNT(*), SUM(bonus_shares_ratio < 0) FROM corporate_actions GROUP BY source;
SELECT last_source, COUNT(*) FROM sync_state GROUP BY last_source;

-- 最新日复权与 VWAP 异常
SELECT COUNT(*) FROM daily_bars d
WHERE d.trade_date = (SELECT MAX(trade_date) FROM daily_bars)
  AND ABS(d.adj_factor - 1.0) < 1e-6
  AND EXISTS (SELECT 1 FROM daily_bars p
              WHERE p.code = d.code AND p.trade_date < d.trade_date AND p.adj_factor > 1.01);

SELECT COUNT(*) FROM daily_bars
WHERE code NOT LIKE 'SH000%' AND code NOT LIKE 'SZ399%'
  AND volume > 0 AND amount > 0 AND raw_low > 0 AND raw_high > 0
  AND (amount / (volume * 100.0) < raw_low * 0.98
       OR amount / (volume * 100.0) > raw_high * 1.02);
```

## 附录 B：关键代码位置索引

| 主题 | 位置 |
| :--- | :--- |
| 决策数据门禁（仅 review） | [service.py:1014](../src/astock_quant/service.py#L1014) |
| 门禁函数定义 | [service.py:416](../src/astock_quant/service.py#L416) |
| 全库 audit 阻断（仅 review） | [daily_runner.py:118](../src/astock_quant/scheduler/daily_runner.py#L118) |
| 双源对账函数（仅测试调用） | [market_data.py:333](../src/astock_quant/data/market_data.py#L333) |
| 对账调用点 | [tests/test_phase_d1_platform.py:266](../tests/test_phase_d1_platform.py#L266) |
| 线性重试等待 | [providers.py:1318](../src/astock_quant/data/providers.py#L1318) |
| 冷却关键字匹配 | [providers.py:1315](../src/astock_quant/data/providers.py#L1315) |
| 乘法复权重建（跳过非个股） | [market_data.py:1169](../src/astock_quant/data/market_data.py#L1169) |
| 数据版本 hash 计算 | [db.py:2245](../src/astock_quant/storage/db.py#L2245) |
| 实验写入数据版本 | [service.py:2575](../src/astock_quant/service.py#L2575) |
| Gate 0 状态（文档） | [docs/todo.md:228](todo.md#L228) |
| 全收益基准待验证（文档） | [docs/todo.md:69](todo.md#L69) |

---

> **免责声明**：本报告为工程与数据治理审查，不构成任何投资建议。所有实盘委托请在券商 App 中人工核对盘口与资金后确认下单。
