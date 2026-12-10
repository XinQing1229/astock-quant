# AStock Quant 路线图与待办（v9）

- **更新日期**：2026-12-10
- **系统定位**：个人 A 股日频研究 + 双账本（`paper` / `live`）+ 14:30–14:55 手工执行决策（10 万–50 万 RMB，1,801 纯 A 股 + 4 跨类避险 ETF，持仓 Top 5–8，默认引擎 `alpha_static`）。
- **当前进度**：前期基线、Phase D（D0/D1）、Phase 1–4、Phase 5（5A–5D）、Phase 6（Web 前后台与发布治理）及 Phase 7（核心工具、服务、仓储和前端模块化）已完成代码拆分；当前仍有 D2 数据纵深规划项。Phase 7 新增回归用例，本次文档更新未复跑测试套件。

## 一、当前待办（D2 规划项，P2）

- [ ] **[D2-3] ETF 公司行为完整化（优先）**：接入基金公告 / 交易所官方分红拆分数据，与个股完全统一乘法复权链路。*（2026-12-09 抽查：`SH513500`、`SH513100` 仅有 `inferred` 来源；`SH518880` 无 CA 记录且复权因子存在日常微小变化；补齐前样本外 ETF 调整需谨慎解释。）*
- [x] **[D2-1] 基本面 PIT**（2026-12-09 完成）：升级 Schema v9 新增 `pit_financials(code, report_date, announce_date)` 保留重述版本，已全量同步 2018Q1–2026Q3 共 35 报告期 `59,922` 行（0 错误），并完成严格因果 `fundamental_quality` 因子家族接入与阶段 3 9/9 门禁验证（`S3-Fund20-F3`）。
- [x] **[D2-2] 行业历史**（2026-12-09 完成）：升级 Schema v9 新增 `industry_history(code, effective_from, industry)`，已初始化同步 `1,856` 行（`1,856` 只标的）并接入 PIT 行业与真实市值中性化链路。
- [ ] **[D2-4] 数据契约**：为 `DailyBar` / `CorporateAction` / `UniverseSnapshot` 定义 schema 版本与空值语义（`0` vs `NULL` vs 缺失），写入前强制校验。

## 二、已完成阶段归档（交付状态；测试状态见下文）

| 阶段 | 状态 | 核心交付与闭环内容 |
| --- | --- | --- |
| 前期基线（P0–P2） | `[x]` | 在线交易日历门禁、14:30/15:35 自动工作流、L1 盘口限价建议、双账本快照复用与一键确认、Top-K 分位数防抖、PnL/Delta 复盘、Newey-West HAC / Walk-Forward / DSR、29 经典因子库与 `alpha_static`/`alpha_icir`、连续市场宽度择时 |
| Phase D（D0/D1） | `[x]` | `[D0-0]`–`[D0-5]`、`[D1-1]`–`[D1-7]`：清理 12-08 脏 K 与负送转、标准乘法复权（`multiplicative_ca`）、交易日历硬门禁与 98% 覆盖率、负送转阻断、PIT 快照与 `log(ADV20)` 统一中性化、VWAP 单位归一化与 `turnover_rate` 处置、PIT 涨跌停规则表、`data_quarantine` + `audit --strict`、`data_versions` 数据血缘、SQLite 列裁剪与批量事务、双源对账与节假日 / 双周调仓对齐 |
| Phase 1–4（股池与 ML） | `[x]` | `[U1-1]`–`[U3-2]`、`[ML-1]`–`[ML-3]`：1,801 纯 A 股 + 4 跨类避险 ETF（`SH511010`/`SH518880`/`SH513500`/`SH513100`，`use_market_regime=false`）、31 类申万一级行业 0 空值、打分前 `valid_mask(t)` 与季度排雷（102 只）、PIT 历史快照回测；`alpha_ml`（LightGBM + Ridge，Embargo `H+2`）通过因果门禁但样本外未胜出，`alpha_static` 维持默认 |
| Phase 5A–5D（全六层整改） | `[x]` | `[R0-1]`–`[R0-11]`、`[R1-1]`–`[R1-6]`、`[R2-1]`–`[R2-4]`、`[R3-1]`–`[R3-6]`（共 27 项）：`preclose` 强制门禁与双源对账、DSR 按 `dataset_hash` 隔离、实盘 / 回测纯函数风控与 `PanelBuilder` 统一、双边换手 / 波动率主动减仓 / 买费资本化 / `raw_close` 保护、`daily_signals` zlib 压缩与轻量账本热备、原子迁移与 `fcntl.flock`、`apply_fill` 共享成交内核、运维 CLI（`restore`/`prune`/`vacuum`/`health`）与 `scripts/launchd/install.sh`、README 同步、编排层 `eff_config` 统一、盘中只读隔离与复盘单一事务、指纹 v2、双账本共享 `MarketContext`、高危写前强制备份与原子批量确认 |
| Phase 6（P0–P3 前后台双端重构） | `[x]` | Schema v8 发布治理与控制面/数据面分离、无损 `v1` 导入、独立 `data/ops.db` 作业队列与 `JobWorker`、`astock ui` 双子进程托管器、FastAPI `/api/front/*` & `/api/admin/*`（含 `Last-Event-ID` SSE）、React 前后台工程、全面下线 Streamlit |
| Phase 7（2026-12-10 模块化整理） | `[x]` | 公共工具归入 `astock_quant.core`；`QuantService` 拆为 `services/` 领域服务、`QuantDB` 拆为行情/标的池/账本/信号研究/运维仓储；加入结构类因子与 PIT 基本面 Alpha 模型候选 `alpha_static_pit`（阶段 3 研究晋级，默认配置仍保持 `alpha_static`）；React API、前台标的查询页、共享组件与后台页面进一步模块化。新增 Stage 1A/1B/2/3 回归用例；本次未重跑这些用例 |

## 三、继续暂缓项（防过度工程化）

- CVXPY / OSQP 凸优化器（Top 5–8 持仓规模下启发式规则已足够）
- QMT / PTrade 自动拆单与分钟 / L2 高频冲击模型
- 股指期货 / ETF 期权对冲
- SQLite 迁 Parquet / DuckDB 双引擎
- 每日 6 时点盘中采集校准 U 型曲线
- `[ML-2]` 面板预测持久化缓存（待 `alpha_ml` 通过 Gate 3 后再立项）

## 四、历史核验快照（2026-12-09）

- **测试记录**：当日记录包含 `.venv/bin/pytest --basetemp=.pytest_tmp -q` 与 `frontend` Vitest 套件；2026-12-10 的模块拆分后尚未重新运行完整测试套件。当前源码中的 `LATEST_SCHEMA_VERSION = 9`，以 `src/astock_quant/storage/migrations.py` 为准。
- **Web 入口**：`uv run astock ui [--host 127.0.0.1] [--port 8000]` 启动 `ProcessSupervisor` 双子进程托管器，访问 `http://127.0.0.1:8000/front` 与 `/admin`。
- **生产库（`data/quant.db`，当日快照）**：`user_version = 6`，`PRAGMA quick_check = ok`，`adj_method = 'multiplicative_ca'`，`daily_bars = 2,825,131` 行（最新 `2026-12-08`，启用个股 `1,801/1,801`、ETF `4/4`、申万 31 类 0 空值、`dirty_adj_factor = 0`），`corporate_actions = 13,722`（负送转 0），`trading_calendar = 1,697`（至 `2026-12-31`），`limit_rules = 12`，`data_quarantine = 0`，`bars_revision = 7173`，`dataset_hash = 005ed9ca97082459`，`astock data audit --strict` 退出码 **0**（`ERROR = 0`）。这是 12 月 9 日记录的快照，本次未重新读取本地数据库。
- **性能与运维**：8 线程全池（1,808 标的）隔离副本增量同步 **95.41s**（0 错误）；1,805 只只读 preclose 决策 **27.8s**（日线 2.0s / 打分 3.6s / 盘口 11.8s）；`launchd` 模板已就绪（当前未安装，见 `scripts/launchd/install.sh`）。

### 三引擎 Walk-Forward 样本外对照（修复后基准）

范围：`2025-02-07` ~ `2026-12-08`，4 个扩展窗口（252 / 126 / 126），`dataset_hash = 005ed9ca97082459`，`experiments` id 27–32。

| 引擎 | 成交模式 | 年化收益 | Sharpe | IR | Calmar | 最大回撤 | 年化换手 | 相对基准超额 | DSR |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `alpha_static` | `close` | +2.99% | 0.14 | 0.04 | 0.14 | 21.4% | 10.31 | +1.15% | 0.155 |
| `alpha_static` | `next_open` | **+10.78%** | **0.57** | **0.53** | **0.84** | **12.8%** | 9.91 | **+15.73%** | **0.327** |
| `alpha_icir` | `close` | +4.17% | 0.22 | 0.12 | 0.25 | 16.7% | 10.81 | +3.30% | 0.177 |
| `alpha_icir` | `next_open` | +4.80% | 0.25 | 0.16 | 0.30 | 15.9% | 10.67 | +4.47% | 0.188 |
| `alpha_ml` | `close` | -1.46% | -0.18 | -0.32 | -0.05 | 28.2% | 8.85 | -6.80% | 0.069 |
| `alpha_ml` | `next_open` | +6.27% | 0.35 | 0.26 | 0.29 | 21.8% | 8.51 | +7.19% | 0.219 |
