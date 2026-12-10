# AStock Quant 路线图与待办（v10）

- **更新日期**：2026-12-10
- **系统定位**：个人 A 股日频研究 + 双账本（`paper` / `live`）+ 14:30–14:55 手工执行决策（10 万–50 万 RMB，1,800 纯 A 股 + 4 跨类避险 ETF，持仓 Top 5–8，默认引擎 `alpha_static_pit`）。
- **当前进度**：前期基线、Phase D（D0/D1）、Phase 1–4、Phase 5（5A–5D）、Phase 6（Web 前后台与发布治理）、Phase 7（模块化、提速与事件排雷）、Phase 8（P0–P2 交易规则、回测真实性与实盘闭环）已完成；ETF 官方公司行为数据仍有覆盖缺口，`[D2-4]` 数据契约也待办。最近一次全量回归记录为 `283 passed`，发生在当前这批未提交源码修改之前。

## 一、当前待办（D2 规划项，P2）

- [~] **[D2-3] ETF 公司行为完整化**（2026-12-10 同步器已运行，数据未完全补齐）：`astock watchlist sync-etf-ca` 写入官方记录 7 条，全部属于国债 ETF `SH511010`；黄金 `SH518880`、标普 `SH513500`、纳指 `SH513100` 本次均未返回记录，失败数为 0。需继续核对官方源覆盖与解析适配，不能据此视为四只 ETF 已齐全。
- [x] **[D2-1] 基本面 PIT**（2026-12-09 完成，2026-12-10 扩展历史）：升级 Schema v9 新增 `pit_financials(code, report_date, announce_date)` 保留重述版本，当前库已同步 2013Q1–2026Q3 共 55 报告期 `169,686` 行，并完成严格因果 `fundamental_quality` 因子家族接入与阶段 3 9/9 门禁验证（`S3-Fund20-F3`）。
- [x] **[D2-2] 行业历史**（2026-12-09 完成）：升级 Schema v9 新增 `industry_history(code, effective_from, industry)`，已初始化同步 `1,856` 行（`1,856` 只标的）并接入 PIT 行业与真实市值中性化链路。
- [ ] **[D2-4] 数据契约**：为 `DailyBar` / `CorporateAction` / `UniverseSnapshot` 定义 schema 版本与空值语义（`0` vs `NULL` vs 缺失），写入前强制校验。

## 二、已完成阶段归档（交付状态；测试状态见下文）

| 阶段 | 状态 | 核心交付与闭环内容 |
| --- | --- | --- |
| 前期基线（P0–P2） | `[x]` | 在线交易日历门禁、14:30/15:35 自动工作流、L1 盘口限价建议、双账本快照复用与一键确认、Top-K 分位数防抖、PnL/Delta 复盘、Newey-West HAC / Walk-Forward / DSR、29 经典因子库与 `alpha_static`/`alpha_icir`、连续市场宽度择时 |
| Phase D（D0/D1） | `[x]` | `[D0-0]`–`[D0-5]`、`[D1-1]`–`[D1-7]`：清理 12-08 脏 K 与负送转、标准乘法复权（`multiplicative_ca`）、交易日历硬门禁与 98% 覆盖率、负送转阻断、PIT 快照与 `log(ADV20)` 统一中性化、VWAP 单位归一化与 `turnover_rate` 处置、PIT 涨跌停规则表、`data_quarantine` + `audit --strict`、`data_versions` 数据血缘、SQLite 列裁剪与批量事务、双源对账与节假日 / 双周调仓对齐 |
| Phase 1–4（股池与 ML） | `[x]` | `[U1-1]`–`[U3-2]`、`[ML-1]`–`[ML-3]`：1,800 纯 A 股 + 4 跨类避险 ETF（`SH511010`/`SH518880`/`SH513500`/`SH513100`，`use_market_regime=false`）、31 类申万一级行业 0 空值、打分前 `valid_mask(t)` 与季度排雷（102 只）、PIT 历史快照回测；`alpha_ml`（LightGBM + Ridge，Embargo `H+2`）通过因果门禁但样本外未胜出 |
| Phase 5A–5D（全六层整改） | `[x]` | `[R0-1]`–`[R0-11]`、`[R1-1]`–`[R1-6]`、`[R2-1]`–`[R2-4]`、`[R3-1]`–`[R3-6]`（共 27 项）：`preclose` 强制门禁与双源对账、DSR 按 `dataset_hash` 隔离、实盘 / 回测纯函数风控与 `PanelBuilder` 统一、双边换手 / 波动率主动减仓 / 买费资本化 / `raw_close` 保护、`daily_signals` zlib 压缩与轻量账本热备、原子迁移与 `fcntl.flock`、`apply_fill` 共享成交内核、运维 CLI（`restore`/`prune`/`vacuum`/`health`）与 `scripts/launchd/install.sh`、README 同步、编排层 `eff_config` 统一、盘中只读隔离与复盘单一事务、指纹 v2、双账本共享 `MarketContext`、高危写前强制备份与原子批量确认 |
| Phase 6（P0–P3 前后台双端重构） | `[x]` | Schema v8 发布治理与控制面/数据面分离、无损 `v1` 导入、独立 `data/ops.db` 作业队列与 `JobWorker`、`astock ui` 双子进程托管器、FastAPI `/api/front/*` & `/api/admin/*`（含 `Last-Event-ID` SSE）、React 前后台工程、全面下线 Streamlit |
| Phase 7（2026-12-10 模块化、提速与风控增强） | `[x]` | 核心模块拆分（`core/`、`services/`、仓储层、React 前后台）；5 大无损性能优化落地（Parquet 侧车缓存 `db_load 24.54x`、端到端回测 `4.46x`、Golden Snapshot 0 diff）；完成三阶段 45 组因子/策略消融，产出 9/9 门禁晋级候选 `alpha_static_pit`（`S3-Fund20-F3`，当前默认配置为 `alpha_static_pit`）；升级 Schema v10 补齐集中持仓事件排雷（`astock watchlist sync-events` + `pretrade_gate` 未来 15 交易日 `>5%` 大额解禁拦截与业绩预告首亏/续亏/预减超 50% 预警）；回测与 Walk-Forward 固化 4 个 A 股极端压力情景切片 |
| Phase 8（2026-12-10 P0–P2 真实性与实盘闭环） | `[x]` | 清理残留股 `SH600487` 并补强季度基本面排雷（审计意见解析、覆盖率告警与本地 PIT 回退，实库命中 102 只）；全链路统一板块 `LotRule`（科创板 200+1、北交所 100+1、主板/ETF 100+100 与零股整卖）；轻量执行缺口统计（`astock account slippage`）；回测可选 FIFO 红利税与跌停/停牌卖单 TTL 跨日续挂；接入 ETF 官方公司行为同步器（当前仅 `SH511010` 有 7 条返回记录，其他 3 只覆盖待核）；`csi800_liq1000` 历史 PIT 代理快照因果回填（`astock watchlist backfill-pit-proxy`，49 期 `76,454` 条）；三层归因回测（`astock backtest-layered`）；宽池过滤漏斗、fail-closed 运维自检（`astock ops premarket-check` / `unfilled-reminder`）与券商交割单 CSV 导入（`astock account import-csv`） |

## 三、继续暂缓项（防过度工程化）

- CVXPY / OSQP 凸优化器（Top 5–8 持仓规模下启发式规则已足够）
- QMT / PTrade 自动拆单与分钟 / L2 高频冲击模型
- 股指期货 / ETF 期权对冲
- SQLite 迁 Parquet / DuckDB 双引擎
- 每日 6 时点盘中采集校准 U 型曲线
- `[ML-2]` 面板预测持久化缓存（待 `alpha_ml` 通过 Gate 3 后再立项）

## 四、当前核验快照（2026-12-10）

- **测试与 Schema**：历史回归记录 `.venv/bin/pytest --basetemp=.pytest_tmp -q` 为 **283 passed, 0 failed**；该结果早于当前工作区后续源码修改，本次文档更新未运行测试。最近核对的 Schema 为 `user_version = 10`（含 `pit_financials`、`industry_history`、`restricted_unlocks`、`earnings_forecasts`）。
- **当前默认配置**：行情历史同步起点为 `2015-01-01`，默认打分模型为 `alpha_static_pit`；限售解禁门禁默认开启，检查未来 15 个交易日且流通股比例超过 5% 时拦截新开仓；业绩预告风险提示默认开启，同比预减阈值为 `-50%`。
- **Web 入口**：`uv run astock ui [--host 127.0.0.1] [--port 8000]` 启动 `ProcessSupervisor` 双子进程托管器，访问 `http://127.0.0.1:8000/front` 与 `/admin`。
- **本地生产库（`data/quant.db`，2026-12-10 实查）**：`daily_bars = 4,212,587` 行（`2015-01-05` ~ `2026-12-10`，启用个股 `1,800`、ETF `4`，基本面排雷命中 `102` 只），`corporate_actions = 18,833`，`pit_financials = 169,686`（55 报告期 `2013-03-31` ~ `2026-09-30`），`industry_history = 1,856`，`universe_snapshots`（`csi800` 48 期 `63,568` 条、`csi800_liq1000` 49 期 `76,454` 条 `2015-01-01` ~ `2026-12-08`），`restricted_unlocks = 58`，`earnings_forecasts = 97`，`trading_calendar = 2,916`（至 `2026-12-31`），`limit_rules = 12`，`data_quarantine = 2,371`。
- **三层归因回测（历史运行：2026-12-10，`astock backtest-layered --pit`）**：区间 `2023-01-03` ~ `2026-12-10`。L1 信号层年化 `17.37%` / Sharpe `0.71` / 最大回撤 `23.21%`；L2 信号+风控年化 `13.13%` / Sharpe `0.78` / 最大回撤 `13.35%`；L3 执行层年化 `9.94%` / Sharpe `0.61` / 最大回撤 `15.00%`，含费用 `¥9,539`。此运行输出多条越界推断送转比例警告，且早于当前工作区回测代码修改，不应视为当前代码的回归结果。
- **运维**：`launchd` 模板已就绪（当前未安装，见 `scripts/launchd/install.sh`）；建议每周或财报季运行 `astock watchlist sync-events` 刷新事件排雷库。
