# Stage 6: Comprehension Test Report

- **Target**: `docs/designs/frontend-backend-split-and-release-governance.md`
- **Reviewer**: `egm-comprehension` (Zero-Context Self-Containment Test)
- **Date**: 2026-12-09

---

## Feature Spec Paraphrase

- **问题与背景**：AStock Quant 是运行在个人 MacBook 本地（`127.0.0.1`）的日频 A 股量化决策与双账本系统（Python 3.12 + 本地 SQLite `data/quant.db`，含约 282 万行日线及 1,801 只 A 股 + 4 只避险 ETF，核心门面为 `service.py`）。当前由 3,115 行单文件 Streamlit 看板（`web/dashboard.py`）承载全部功能，存在五类问题：
  1. 交易窗口（14:40–14:55）界面混杂 5 个页面、Streamlit 整页重跑受限，且 CLI 与 Web 红绿买卖颜色相反、14:30/14:40 口径混用，易造成 `paper`/`live` 账本误操作。
  2. 研究调参与实盘无隔离且存在配置四源脑裂（直接覆写 `config/user.yaml`、原地覆写 `watchlist` 表、策略类 `ASTOCK_*` 环境变量无条件覆写 YAML），导致后台试错污染当日决策、Web/CLI/Webhook 参数不一致，且与热备恢复产生版本错位。
  3. 同步、回测、Walk-Forward、因子研究与 14:30 实时盘口计算在同进程同步执行，长耗时与高内存占用阻塞前台；`QuantDB` 基于 `threading.local()` 且默认 deferred 事务易绕过 `busy_timeout`，热备恢复直接删 `-wal`/`-shm` 并 `os.replace` 存在在线损库风险。
  4. `trades` 表无唯一 `idempotency_key`，`get_unconfirmed_preclose_orders` 未绑定发布版本且按 `code:side` 去重，导致部分成交后剩余建议单消失；待同步除权提示过弱易致止损误判。
  5. 4 个测试文件耦合于 `web/dashboard.py`，一次性全量重写回归风险过高。

- **目标与非目标**：
  - **目标（G1–G6）**：
    - G1：构建极简无干扰前台，仅保留「14:30 持仓建议」与「盘后复盘」；强化 `live`/`paper` 视觉隔离与弹窗二次账本锁定；下发裁剪后的轻量决策 DTO；单飞限流触发 14:30 实时重算并展示异步进度；支持展开单标止损/移动止盈/触发价/推荐理由；支持带 `idempotency_key` 的逐笔/批量成交确认（改实价实股、保留部成余量、跳过、待处理除权置顶阻断提醒）；全端统一红买绿卖与「尾盘决策 14:30–14:55」口径。
    - G2：建立基于 SQLite Schema v8 `config_releases` 与 `app_meta.active_release_id` 的显式发布治理（草稿编辑 -> 结构化 Diff -> 显式发布 -> 版本历史与 $O(1)$ 回滚），前台/CLI/Webhook 统一消费；停止使用 `config/user.yaml` 和策略类 `ASTOCK_*` 环境变量覆写生产配置，仅保留基础设施配置。
    - G3：控制面与数据面解耦，发布/回滚不删改历史行情、历史 PIT `universe_snapshots` 与双账本流水；日线同步覆盖「已发布池 ∪ 活跃草稿池 ∪ 当前持仓」；脱池持仓进入保护态（继续同步行情、计算止损、允许卖出，禁新开/加仓）。
    - G4：后台重任务全部由独立 Worker 经 `async_jobs` 异步执行，支持进度回报、取消与重启僵尸回收；写事务统一 `BEGIN IMMEDIATE`，14:25–15:05 交易窗口默认让路重型写入；热备恢复与 `VACUUM` 使用跨进程排他维护锁。
    - G5：不删改 `src/astock_quant/strategy/` 下现有策略算法代码，保留 225 项既有回归测试为基线；v8 迁移前自动热备并无损导入 `default.yaml`+`user.yaml`+`watchlist` 为 `release_v1`（不删本地 `user.yaml`）。
    - G6：按 P0–P3 分期重构并在 P3 彻底删除 `dashboard.py` 与 `streamlit` 依赖。
  - **非目标**：不做移动端/公网/内网穿透/公网鉴权、不做多用户/多租户/RBAC、不做券商自动下单（QMT/PTrade）或高频行情、不引入 PG/Redis/Celery、不追求首屏毫秒级或 SSR、不改底层 Alpha 算法、不提前耦合 D2 数据纵深项。

- **核心用户旅程（CUJ 1–5）**：
  1. 14:30 尾盘看单、触发实时盘口重算（复用已有 `preclose` 任务）、查看单标详情、幂等确认成交（防连点重复入账、保留部成余量、预览态锁定确认）。
  2. 15:35 盘后复盘（PnL 拆解、Delta、次日观察价/止损警戒价）、待处理除权顶部阻断横幅跳转后台同步、统一红买绿卖。
  3. 后台草稿调参/换池、异步同步与回测/WF（发布前与前台隔离）、查看结构化 Diff 并带说明发布 `release_v2`、三端同步生效。
  4. 一键回滚 `release_v1` 且已持仓脱池标的 `SH600XXX` 自动进入保护态（不删改历史数据与流水、继续止损卖出、禁新开/加仓）。
  5. 14:25–15:05 交易窗口让路、Worker 崩溃重启回收僵尸 `running` 任务置 `failed`、排他维护锁安全执行热备恢复。

- **架构设计**：
  - **进程拓扑**：`astock ui` 启动 `web_server/supervisor.py`，托管 Uvicorn（FastAPI）与独立 `jobs/worker.py`，处理优雅停机与 Worker 退避拉起；`launchd` 调起的 `astock daily` 共享 `active_release_id` 及 `.daily_runner.lock`/`.maintenance.lock`。
  - **SQLite Schema v8**：新增 `config_releases`、`config_drafts`、`async_jobs`（带局部唯一去重索引）、`order_confirmations`（主键 `(account, trade_date, release_id, code, side)`）；`app_meta` 存 `active_release_id`；`trades` 增 `idempotency_key`（局部唯一索引）与 `release_id`；`daily_signals` 主键扩为 `(account, trade_date, mode, profile_name, release_id)`（历史行赋 1）；导入 `release_v1` 并将三表纳入 `LEDGER_BACKUP_TABLES`。
  - **服务与数据层改造**：`load_infra_config()` 仅读 `default.yaml`/`local.yaml`/基础设施 env；`ReleaseRepository` 组装不可变 `ReleaseContext`/`DraftContext`；`QuantService` 无状态化（`for_release`/`for_draft`）；`QuantDB` 拆分只读连接 `_read_conn()` 与 `BEGIN IMMEDIATE` 写事务；FastAPI 路由全用同步 `def`；同步并集为 `active_release ∪ draft ∪ held ∪ benchmarks`；决策指纹纳入 `release_id` 与 `content_hash`。
  - **Worker 三档锁与恢复**：`CPU_READONLY`（子进程隔离、可 `SIGTERM` 取消、并发 1）、`DATA_WRITE`（单写串行、≤100 短事务分批、14:25–15:05 仅优先 `preclose_refresh` 其余延后至 15:05 除非强制勾选）、`MAINTENANCE_EXCLUSIVE`（持 `.maintenance.lock` -> 通知 API 返回 `503 Maintenance` -> 排空/中止作业 -> `wal_checkpoint(TRUNCATE)` -> SQLite 在线备份 API 安全替换 -> 清 `_VERIFIED_SCHEMAS` 重建连接/重启 Worker，交易窗口默认禁触发）；启动扫描 `worker_pid` 不可达或心跳超时 >60s 的 `running` 置 `failed` (`worker_interrupted`) 并释锁。
  - **接口与前端**：REST + SSE 提供 `/api/front/*` 与 `/api/admin/*`；单 React 19 + TS + Vite + Router v7 + TanStack Query + Tailwind 工程同源托管，采用 `lightweight-charts` + `echarts` 双图表库与 Pydantic JSON Schema 表单。

- **备选方案、NFR 与后续规划**：备选 A–G 均已列出优缺点与作者拒绝理由；NFR 涵盖仅绑 `127.0.0.1`、敏感配置不入库/不进前端、并发写锁与分批事务治理、迁移前热备与 $O(1)$ 回滚、P0–P2 禁旧 Streamlit 写操作、日志轮转与僵尸回收；Future Improvements 为按需叠加移动端样式与隧道接入 `/api/front/*` 及扩展 D2 视图。

---

## Implementation Plan Paraphrase

- **四期推进路线（P0–P3）**：
  - **P0（底座与发布治理）**：落地 Schema v8 迁移与 `release_v1` 无损导入、新建 `ReleaseRepository` 与 `jobs/` 异步队列及 Worker、拆分基础设施配置与无状态化 `QuantService`、实现脱池持仓保护态，改造 `daily_runner` 与 CLI 统一消费 `active_release_id`。
  - **P1（前台上线与旧端护栏）**：新建 `web_server/` 与 `frontend/` 脚手架，交付 `/front` 两页、弹窗、SSE 进度与幂等成交确认，同时为旧 `web/dashboard.py` 加上禁写护栏。
  - **P2（后台核心运维与治理）**：交付 React 后台的发布中心（Schema 表单/Diff/回滚）、标的池与基本面排雷、数据运维与排他热备恢复、完整双账本管理。
  - **P3（后台研究与下线旧端）**：交付 React 后台个股 K 线/副图诊断与研究实验室，重写 4 个耦合 `dashboard.py` 的旧测试，删除 `dashboard.py`、`web/__init__.py` 与 `streamlit` 依赖，并更新 `README.md` 与 `docs/todo.md`。
- **目标文件改造（21 组）**与 **Verification Plan**：包含静态检查（`compileall`、`npm run typecheck && npm run build`、`rg "streamlit"`）、单测与契约测试（既有 225 项基线 + 3 个新专项测试文件）以及 P1/P2/P3 的端到端手工/集成验收步骤。

---

## Comprehension Findings

### 🔴 Blocker

1. **回滚机制存在直接内部矛盾（$O(1)$ 指针切换 vs `rollback_from_id` 新行模型）**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G2/G3（“$O(1)$ 回滚”、“策略发布与回滚仅切换控制面指针”）、`## Technical Plan (Architecture)` 第 2 节（“`rollback_from_id INTEGER, -- 若为回滚生成的新记录或指针审计字段`”）、`## Detailed Implementation Plan` Verification Plan（“核对报告元数据 `release_id == 1`”）。
   - **问题**：若回滚仅切换 `app_meta.active_release_id` 指针（使回滚后 `release_id == 1`），`config_releases.rollback_from_id` 字段永远不会被写入，属于死字段；若回滚会新建一条 `config_releases` 记录以写入 `rollback_from_id`，则回滚后的 `release_id` 将是新 ID 而非 `1`，且与“仅切换控制面指针”矛盾。实现方无法确定回滚的数据模型。

2. **`trades.idempotency_key` 的生成责任、作用域与部分成交语义缺失**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 2 节（“`trades` 幂等与版本血缘扩展……`CREATE UNIQUE INDEX idx_trades_account_idemp`”）、`## Critical User Journeys (CUJs)` CUJ 1（“重复提交同一 `idempotency_key` 仅入账一次……原建议单保留剩余待成交股数”）。
   - **问题**：仅在 P1 前端文件说明处顺带提及“每次打开确认弹窗生成唯一 UUID，重试复用”，但在架构规格中未定义跨部分成交批次（第一次部分成交 500 股、10 分钟后再成交剩余 500 股）以及刷新页面重新打开弹窗时的键生成边界，也未说明多笔批量提交时是一笔一个 key 还是整批共享后缀。

3. **跨进程维护态与连接重建缺乏闭环通信协议**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 4 节（“`MAINTENANCE_EXCLUSIVE`……通过共享状态标通知 API 进入 `503 Maintenance` -> 排空或中止其他作业 -> ……清理 `_VERIFIED_SCHEMAS` 缓存并重建连接/重启 Worker”）。
   - **问题**：未说明“共享状态标”的物理载体（文件标记、内存还是数据库——若在库内则会与恢复操作冲突），未定义 FastAPI 与 Worker 如何协同感知并排空已在运行中的请求，也未说明 Worker 自己执行恢复时如何“清理另一进程（FastAPI）的 `_VERIFIED_SCHEMAS` 缓存并重启自己”。

### 🟡 Major

4. **标的池规模计数与同步集合边界自相矛盾（1,805 vs 1,808）**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Overview`（“1,801 只纯 A 股 + 4 只跨类避险 ETF”）、`## The Problem` 第 3 条（“1,808 只标的 8 线程增量同步需约 95 秒”）、`## Goals` G3（“「已发布池 ∪ 活跃草稿池 ∪ 当前持仓」”）vs `## Technical Plan (Architecture)` 第 3 节（“`active_release.resolved_universe ∪ draft.resolved_universe ∪ all_held_positions ∪ style_benchmarks`”）。
   - **问题**：未解释 `1,805` 与 `1,808` 差额来源，`Goals` G3 遗漏了 `style_benchmarks`。

5. **配置项与时间窗口口径多处冲突**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G2（“Webhook 密钥”）vs `## Non-Functional Requirements`（“Webhook URL”）；`## The Problem`（`14:40–14:55`）vs `## Goals` G1（`14:30–14:55`）vs `## Goals` G4（`14:25–15:05`）。
   - **问题**：未明确区分三套时间窗口的语义边界与 `Webhook` 配置字段真名。

6. **部分领域缩写与外部代号未在文档内定义**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Non-Goals`（“提前耦合 D2 数据纵深项”）、`## Technical Plan (Architecture)` 第 5 节（`dd_guard`、`conditional_orders`、`DSR`）。
   - **问题**：脱离上下文的读者无法从本文档得知 `D2`、`dd_guard`、`DSR` 的具体含义。

7. **`routes_admin.py` 与 P1–P3 阶段归属含糊**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` Target Files 第 14 项（“`routes_admin.py`（P1–P3）：按 P1/P2/P3 逐步激活”）。
   - **问题**：按分期路线，P1 仅交付前台两页，未说明 P1 需激活哪些 `/api/admin/*` 接口（如除权跳转还是仅占位）。

### 🟢 Nit

8. **版本号格式在正文与 DDL 注释间不统一**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G5（`release_v1`）vs `## Technical Plan (Architecture)` 第 2 节（`version_tag TEXT NOT NULL UNIQUE, -- 如 v1, v2`）。
   - **问题**：`release_v1` 与 `v1` 混用，易引起接口返回值和 UI 展示格式歧义。
