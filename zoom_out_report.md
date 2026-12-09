# Stage 5: Initial Zoom-Out & Inventive Catalyst Review Report

- **Target**: `docs/designs/frontend-backend-split-and-release-governance.md`
- **Reviewers**: `egm-zoom-out` (`zoom-out-standard`), `egm-inventive-catalyst` (`Mode: REVIEW`)
- **Date**: 2026-12-09

---

## Part 1: Zoom-Out Architecture Review (`egm-zoom-out`)

### 1. `🔴 Blocker` 控制面 `config_releases` 与存量 `watchlist` 表及 `universe.py` 写入路径存在未解耦的隐蔽耦合
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## The Problem`（“`universe.py:sync_universe_to_db` 原地覆写 `watchlist` 表”）、`## Goals` G2（“策略模型、风控档位、因子配置与逻辑标的池均通过……统一存储于 SQLite Schema v8 `config_releases` 表”）、`## Technical Plan (Architecture)` 第 2 节（“`config_releases`（不可变快照含 `strategy_json`, `profiles_json`, `universe_spec_json`, `resolved_universe_json`, `content_hash`）”）。
- **问题**：代码库基线中 `universe.py` 的 6 个函数（`sync_universe_to_db`、`decouple_etf_pool`、`refresh_fundamental_risk_to_db`、`enrich_watchlist_metadata`、`backfill_universe_snapshots_to_db`、`audit_pit_snapshot_coverage`）均直接读写 `watchlist` 表。文档将逻辑标的池迁入 `config_releases` / `config_drafts` 后，未定义 `watchlist` 表的存废与语义：
  1. 若 `watchlist` 继续承载基本面排雷与元数据（`refresh_fundamental_risk_to_db` / `enrich_watchlist_metadata`），后台草稿触发标的池同步或排雷时仍会原地修改全局 `watchlist`，破坏草稿与生产隔离；
  2. 若 `watchlist` 改为只读投影或废弃，文档未列出 `universe.py` 6 个函数的改造方案，也未说明 PIT 快照回填与覆盖率审计的数据源切换。
- **修正建议**：明确拆分“标的成员集合（控制面）”与“标的属性/排雷元数据（数据面）”——将元数据与排雷结果沉淀至 `instruments`（或按 `code` 维度的只增不删主数据表），禁止 `sync_universe_to_db` 覆写全局 `watchlist`；在 P0 目标文件与设计中显式重构 `universe.py` 全部 6 个函数，使其接受显式 `universe_codes` 参数并输出至草稿快照或只增元数据表，明确 `watchlist` 在 v8 后的只读兼容或下线策略。

### 2. `🔴 Blocker` `MAINTENANCE_EXCLUSIVE` 热备恢复存在 `async_jobs` 自指覆写悖论与跨进程连接排空漏洞
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 1 节（“`launchd` 定时 `astock daily` 共读 `active_release_id` 与文件锁 `data/.daily_runner.lock`、`data/.maintenance.lock`”）、第 4 节（“`MAINTENANCE_EXCLUSIVE`（`.maintenance.lock` -> API 返回 `503 Maintenance` -> 排空作业 -> `wal_checkpoint(TRUNCATE)` -> SQLite 在线备份 API 安全替换 -> 清 `_VERIFIED_SCHEMAS` 重建连接/重启 Worker）”）。
- **问题**：
  1. **自指覆写悖论**：`async_jobs` 位于 `quant.db` 内部。当 Worker 执行备份恢复任务时，用历史备份覆盖 `quant.db` 会直接抹除当前正在执行的恢复任务记录本身（以及备份时间点之后的所有作业状态）；恢复完成后 Worker 回写 `status='succeeded'` 将丢失目标行或误改历史同 ID 行。
  2. **在途连接未排空与进程内缓存失步**：FastAPI 同步 `def` 路由运行在线程池中，返回 `503 Maintenance` 仅拦截新请求，无法排空已在执行中的 SQLite 读写线程与长连接 SSE；此外 `_VERIFIED_SCHEMAS` 为进程内字典（`db.py`），Worker 清理自身缓存无法同步清理 FastAPI 进程与独立 CLI 进程的连接与缓存。
  3. **双锁协议缺失**：文档未要求 `astock daily` 与其他只读/写 CLI（如 `astock account status`）在数据库访问周期内持有 `.maintenance.lock` 共享锁（`LOCK_SH`），也未规定 `.daily_runner.lock` 与 `.maintenance.lock` 的加锁顺序，存在并发恢复撞库或死锁风险。
- **修正建议**：
  1. 将热备恢复提升为 `supervisor.py` 编排的**库外控制操作**（或将 `async_jobs` 独立至 `data/ops.db`），避免恢复 `quant.db` 破坏作业队列状态；
  2. 恢复流程改为：`supervisor` 获取 `.maintenance.lock` 排他锁（`LOCK_EX`）→ 停止 Worker 并等待 FastAPI 优雅排空在途请求（或直接重启 API + Worker 子进程）→ 执行校验与替换 → 重新拉起 API 与 Worker，彻底规避跨进程 `_VERIFIED_SCHEMAS` 失步；
  3. 规定所有访问 `quant.db` 的 CLI 入口（含 `astock daily`）统一按固定顺序获取 `.maintenance.lock`（`LOCK_SH`）后再获取 `.daily_runner.lock`。

### 3. `🟡 Major` 脱池保护态（`protected_holding=True`）与“策略算法零修改（G5）”之间存在未定义的边界冲突
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G3（“该标的自动进入**保护态**（继续同步行情、计算止损并允许卖出，仅禁止新开仓/加仓）”）、`## Goals` G5（“不删除、不改写 `src/astock_quant/strategy/` 下任何现有策略算法代码”）、`## Technical Plan (Architecture)` 第 3 节（“脱池持仓标 `protected_holding=True`”）。
- **问题**：若完全不修改 `src/astock_quant/strategy/`，脱池持仓标的在决策管线中面临两难：若并入策略输入池，会污染截面因子的均值/标准差/分位数排名并挤占 Top-K 名额；若排除在输入池之外，则 `strategy/` 不会为其计算止损与移动止盈，迫使 `service.py` 在策略外复制一套止损计算逻辑，引发双重口径漂移。
- **修正建议**：明确脱池保护态的计算契约：截面打分与选股严格仅在 `active_release.resolved_universe` 内运行；止损/移动止盈复用 `strategy/` 中已有的单标的风控评估纯函数（只传单标行情与持仓成本，不参与截面排序）；明确保护态标的清仓后自动退出保护态及剩余现金留存规则。

### 4. `🟡 Major` `daily_signals` 主键变更与 `order_confirmations` 模型存在同日多版本/多次刷新与表清理冲突
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 2 节（“`daily_signals` 主键扩为 `(account, trade_date, mode, profile_name, release_id)`；新增 `order_confirmations`（主键 `(account, trade_date, release_id, code, side)`）”）、`## Critical User Journeys (CUJs)` CUJ 1/3。
- **问题**：14:30–14:55 允许每 30 秒刷新重算，`order_confirmations` 未关联 `decision_fingerprint` 或记录快照建议量，部成后刷新会导致剩余未成交量计算失真；同日从 `release_v1` 切到 `release_v2` 后未结合实时 `positions` 扣减会重新展示全量待确认建议；将历史上不同旧配置生成的 `daily_signals` 全部赋值为 `release_id = 1` 会伪造历史归因，且 `prune_ephemeral_tables` 会定期清理 `daily_signals`。
- **修正建议**：将历史 `daily_signals` 赋哨兵值（如 `release_id = 0` 或 `'legacy_v7'`）；在 `order_confirmations` 中增加 `decision_fingerprint` 与 `target_qty_snapshot`，并规定同日跨版本重算时基于最新 `positions` 计算目标差额而非按 `release_id` 隔离已成交量。

---

## Part 2: Inventive Catalyst Review (`egm-inventive-catalyst`, `Mode: REVIEW`)

### 1. `🔴 Blocker` 单一 `quant.db` 大一统强行催生三档锁、交易窗口让路与 503 停服热备重启状态机
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 1、4 节（“`DATA_WRITE`（单写串行，分批 ≤ 100 短事务，交易窗口 14:25–15:05 优先 `preclose_refresh`）”、“`MAINTENANCE_EXCLUSIVE`（`.maintenance.lock` -> API 进入 `503 Maintenance` -> 排空或中止作业 -> `wal_checkpoint(TRUNCATE)` -> SQLite 在线备份 API 安全替换 -> 清 `_VERIFIED_SCHEMAS` 重建连接/重启 Worker）”）。
- **虚假妥协与隐含假设**：设计默认 282 万行行情数据与极小体量的控制面/账本状态必须共存于同一个 `data/quant.db`，导致行情大批量写入、维护备份与 14:30 交易确认争抢同一把 SQLite 写锁与 inode，被迫发明三档锁、手工分批、窗口让路及 503 停服热替换状态机。
- **结构性替代方案**：将“运维队列/锁状态”或“轻型 OLTP 控制面与账本（`state.db`）”与“重型行情库（`market.db`）”按读写模式与生命周期解耦，或将热备恢复降级为进程外冷替换，从而消解在线 503 停服重启与跨进程缓存失效状态机。

### 2. `🔴 Blocker` 将“生产控制面隔离”与“用 React 全量重写研究实验台”捆绑，反而制造 P1–P2 漫长双轨维护期
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Alternatives Considered`（Alternative B/C）、`## Detailed Implementation Plan`（P1–P3 分期顺序与 `dashboard.py` `Modify in P1 → Delete in P3`）。
- **虚假妥协与隐含假设**：方案 C 认为“保留 Streamlit 就会继续污染生产状态”，因此选择在 P1 为即将废弃的 `dashboard.py` 打“禁写护栏”补丁，在 P1–P2 漫长双轨期同时维护两套 UI，并在 React 中从零重写单人低频使用的研究实验台。
- **结构性替代方案**：将“隔离边界”下沉到服务与存储层，先通过“极简 React 生产闭环 + CLI 发布治理”直接下线 `dashboard.py` 的生产控制权限，避免维护期拖延至 P3。

### 3. `🟡 Major` 单人本地工具套用多用户 SaaS 的可变草稿+乐观锁体系（`config_drafts` + `revision` + `for_release`/`for_draft` 双路径）
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Non-Goals`（“不做多用户、多租户或 RBAC 权限管理”）、`## Technical Plan (Architecture)` 第 2、3 节（“`config_drafts`（研究草稿表，含乐观锁）”、“`QuantService.for_release` / `QuantService.for_draft`”）。
- **虚假妥协与隐含假设**：在单人本地工具中维护 `config_drafts`、`revision` 乐观锁及两套 `QuantService` 工厂分支，增加了双倍代码路径。
- **结构性替代方案**：合并草稿与发布为单一的不可变 `config_snapshots` 表（每次保存配置或运行实验生成不可变快照，再通过 `active_release_id` 指针发布或回滚），`QuantService` 仅保留单一 `for_snapshot(snapshot_id)` 入口。

### 4. `🟡 Major` 控制面/数据面半解耦：含 `draft` 的四源并集同步污染生产窗口
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G3（“日线同步覆盖「已发布池 ∪ 活跃草稿池 ∪ 当前持仓」”）、`## Technical Plan (Architecture)` 第 3 节（“`active_release.resolved_universe ∪ draft.resolved_universe ∪ all_held_positions ∪ style_benchmarks`”）。
- **虚假妥协与隐含假设**：将草稿池塞入日常生产同步并集违背 G2/G3 研究与生产隔离目标——草稿临时引入数百只实验标的将拖慢每日 14:30 生产行情同步。
- **结构性替代方案**：生产日线同步严格限定为 `active_release ∪ open_positions ∪ style_benchmarks`，草稿新增标的的数据由研究任务按需懒拉取。

### 5. `🟡 Major` 为本地日线量化工具引入双图表库（`lightweight-charts` + `echarts`）与自研 Pydantic Schema 表单引擎
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 6 节（`lightweight-charts` + `echarts` + `chartTokens.ts`、Pydantic JSON Schema 驱动配置表单）、`## Alternatives Considered`（Alternative G）。
- **虚假妥协与隐含假设**：日线级工具单标的仅数百至千余根 K 线，`echarts` 原生支持 `candlestick` 与多 `grid` `axisPointer.link` 联动，强行维护两套图表库与跨库同步层属于纯自增复杂度；同理，为 404 行 `config.py` 自研通用 JSON Schema 表单渲染器的维护成本高于强类型静态表单 + JSON/YAML 编辑器。
- **结构性替代方案**：图表统一收口为单一 `echarts`；配置编辑改为高频参数强类型小表单 + 低频参数结构化 JSON/YAML Diff 编辑器。

### 6. `🟡 Major` 本地 `127.0.0.1` 同时堆砌自研 `supervisor.py` 进程托管、全同步 `def` FastAPI 与 SSE 长连接
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 1、3、5 节（`supervisor.py`、FastAPI 全用同步 `def`、REST + SSE）。
- **虚假妥协与隐含假设**：前端已引入 TanStack Query，在 `127.0.0.1` 下直接轮询 `GET /api/admin/jobs/{id}` 耗时 <1ms，无需维护 SSE 长连接；在 FastAPI 中用同步 `def` 驱动 SSE 会长期占用线程池 Worker，且连接泄漏会钉死 SQLite WAL checkpoint。
- **结构性替代方案**：取消 SSE，改用 TanStack Query `refetchInterval` 轮询作业状态（或严格使用 `async def` + 短生命周期只读连接）。

### 7. `🟢 Nit` 推倒重写 3,114 行 `dashboard.py`，却仅在 3,156 行 `service.py` 与 2,825 行 `db.py` 外层套壳
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 3 节（`QuantService.for_release` / `for_draft`、`QuantDB` 拆分 `_read_conn()` 与 `transaction()`）。
- **问题与替代方案**：将轻量的 14:30 前台读模型/成交确认与重型回测/研究代码继续捆绑在 3,156 行的 `QuantService` 中，建议按前台交易与后台研究拆分子服务模块。
