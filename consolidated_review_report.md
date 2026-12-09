# Consolidated Review Report: AStock Quant 前后台双端重构与显式发布治理

- **Target Document**: `docs/designs/frontend-backend-split-and-release-governance.md`
- **Review Pipeline**: Uninterrupted Full Flow (Stages 5 → 6 → 7 → 8 → 9)
- **Stage Reports**:
  - Stage 5: `zoom_out_report.md`
  - Stage 6: `comprehension_report.md`
  - Stage 7: `critic_report.md`
  - Stage 8: `intermediate_zoom_out_report.md`
  - Stage 9: `implementation_readiness_report.md`
- **Overall Gate Verdict**: **`NO-GO`** — 存在架构级数据所有权冲突、多进程维护恢复悖论、状态机未闭合及分期可运行性断层，须先完成下方 `🔴 Blocker` 修订后再进入实施。

---

## 一、优先级行动项（Prioritized Action Items）

### 🔴 Blocker（进入实施前必须解决）

1. **C-B1｜彻底解耦 `watchlist` 表与 `universe.py` 6 个写入路径**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## The Problem`（“`universe.py:sync_universe_to_db` 原地覆写 `watchlist` 表”）、`## Technical Plan (Architecture)` 第 2 节（“v8 无损导入 `default.yaml`+`user.yaml`+`watchlist` 为 `release_v1`”）、`## Detailed Implementation Plan` 条目 8（“`market_data.py` & `universe.py`”）。
   - **问题描述**：代码库 `universe.py` 中 6 个函数（`decouple_etf_pool`、`sync_universe_to_db`、`refresh_fundamental_risk_to_db`、`enrich_watchlist_metadata`、`backfill_universe_snapshots_to_db`、`audit_pit_snapshot_coverage`）均直接读写 `watchlist` 表，文档未定义 `watchlist` 在 v8 后的归属与这 6 个函数的改造契约，导致草稿同步/排雷仍会污染全局状态。
   - **修复动作**：拆分“标的成员资格（控制面 `config_releases`/`config_drafts`）”与“标的元数据/基本面排雷（数据面 `instruments` 或只增主数据表）”，在 P0 条目 8 中逐一写明这 6 个函数的改造与废弃策略。

2. **C-B2｜消除 `MAINTENANCE_EXCLUSIVE` 自指覆写悖论、跨进程 `_VERIFIED_SCHEMAS` 失步与双锁死锁风险**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 1、4 节（“`MAINTENANCE_EXCLUSIVE`（`.maintenance.lock` -> 通过共享状态标通知 API 进入 `503 Maintenance` -> 排空或中止其他作业 -> ……清理 `_VERIFIED_SCHEMAS` 缓存并重建连接/重启 Worker）”）、`## Detailed Implementation Plan` 条目 4、6（`clear_verified_schema_cache(db_path)` vs `clear_verified_schema_cache()`、`sqlite3.Connection.backup`）。
   - **问题描述**：`async_jobs` 位于 `quant.db` 内，恢复历史备份会抹除当前恢复任务本身；`clear_verified_schema_cache()` 仅清当前进程内存且 `sqlite3.Connection.backup` 原地覆写不改变 `(st_dev, st_ino)`，无法使 Web/CLI 进程重建连接；`.maintenance.lock` 与 `.daily_runner.lock` 未定义固定加锁顺序与死锁 TTL 恢复；`pre_restore_*.db` 若仍用 `shutil.copy2` 会丢失 WAL 数据。
   - **修复动作**：将异步队列/维护控制状态移出 `quant.db`（或提升恢复为 `supervisor.py` 编排的进程外冷替换：停 Worker + 排空/重启 Web → 校验并替换 → 重启双子进程）；`pre_restore` 改用 `sqlite3.Connection.backup`；规定全端统一“先 `.maintenance.lock`（`LOCK_SH`/`LOCK_EX`）再 `.daily_runner.lock`”的锁序，并为 `.maintenance.lock` 增加 PID+TTL 死锁检测。

3. **C-B3｜锁定唯一回滚数据模型并消除 `rollback_from_id` 与 $O(1)$ 指针的内部矛盾**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G2/G3（“$O(1)$ 回滚”、“策略发布与回滚仅切换控制面指针”）、`## Technical Plan (Architecture)` 第 2 节（“`rollback_from_id INTEGER, -- 若为回滚生成的新记录或指针审计字段`”）、`## Detailed Implementation Plan` Verification Plan P2（“核对报告元数据 `release_id == 1`”）。
   - **问题描述**：文档同时要求“回滚后 `release_id == 1`（切指针）”与“在 `config_releases` 写入 `rollback_from_id`（新建行）”，两者互斥。
   - **修复动作**：二选一锁定单一模型——若采用原地指针切换，删除 `rollback_from_id` 列并将回滚审计迁至独立审计表；若采用 Append-Only 新建行记录 `rollback_from_id`，同步更新 CUJ 4 与 E2E P2 断言。

4. **C-B4｜闭合 `trades.idempotency_key`、`order_confirmations` 部分成交与跨版本同日重算状态机**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Critical User Journeys (CUJs)` CUJ 1/4、`## Technical Plan (Architecture)` 第 2、5 节（`idx_trades_account_idemp`、`order_confirmations` 主键 `(account, trade_date, release_id, code, side)`、“先卖后买”）。
   - **问题描述**：同一建议单分批部分成交会撞 `idempotency_key` 唯一索引还是生成新 key 未定义；同日从 `v1` 切到 `v2` 重算时，按 `release_id` 隔离 `order_confirmations` 会丢失当日已成交扣减；批量先卖后买单笔失败时的全批原子回滚策略未明确。
   - **修复动作**：明确 `idempotency_key` 绑定提交批次 UUID + `code:side`；批量确认强制在单一 `BEGIN IMMEDIATE` 事务内全批原子提交/回滚；跨版本重算基于实时 `trades`/`positions` 扣减当日已成交量，旧版本未终结 `order_confirmations` 置为 `superseded`。

5. **C-B5｜解决 G5“不改 `strategy/`”与 `protected_holding=True` 及 `AppConfig`/env 边界的互斥冲突**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G2/G5（“不删除、不改写 `src/astock_quant/strategy/` 下任何现有策略算法代码”、“停止使用 `config/user.yaml` 与策略类 `ASTOCK_*` 环境变量”）、`## Technical Plan (Architecture)` 第 3 节（`protected_holding=True`、`load_infra_config()`）、`## Detailed Implementation Plan` 条目 7。
   - **问题描述**：`protected_holding=True` 若参与横截面打分会污染排名，若不修改 `strategy/` 又无法在策略内过滤；基线 `AppConfig` 9 个子模型（`FeeConfig`、`BacktestConfig` 等）及 7 个环境变量归属不明，直接屏蔽策略类 env 会使现网配置丢失并破坏 225 测试基线。
   - **修复动作**：严格“内核零侵入 + 外壳双通道”——`QuantService` 仅将有效池标的送入 `strategy/` 截面打分，脱池持仓走独立 Exit-Only 风控退出通道且后端强拒买入确认；给出 `AppConfig` 9 个子模型与 7 个 env 的穷举归属矩阵，env 屏蔽仅作用于线上守护进程入口且采用 Fail-Closed。

6. **C-B6｜修复 P0–P2 分期可运行性断层（`dashboard.py` 护栏、遗留功能入口与 P3 后端缺失）**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 统一分期实施顺序 第 1–4 步 & 条目 11、14、19、20（`Modify in P1 → Delete in P3`、`astock ui`、`routes_admin.py（P1–P3）`）。
   - **问题描述**：P0 废弃 `save_user_config` 并改写表主键，但 `dashboard.py` 禁写护栏推迟至 P1，导致 P0 结束即报错且 4 个旧测试断裂；P1 切走 `astock ui` 后直至 P2/P3 才有后台与研究页面，造成 P1–P2 功能真空；条目 14 未覆盖 P3 研究类后端路由修改。
   - **修复动作**：将 `dashboard.py` 只读护栏前移至 P0（或直接配合 CLI 发布提前下线）；P1–P2 保留只读 `astock ui --legacy` 入口；补充 P3 后端文件映射与接口契约。

7. **C-B7｜补齐 SQLite 精确改造契约：`db.py` 方法名、`_read_conn()` 事务复用与 `migrations.py` v8 引导链路**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 3、4（`save_signal_report / get_signal_report`、`_read_conn/transaction`、`_migrate_to_v8(conn) 尾部读 default.yaml+user.yaml+watchlist 导入 release_v1`）。
   - **问题描述**：`db.py` 真实方法名为 `get_signal_report_for_date`；拆分 `_read_conn()` 后未规定活跃 `transaction()` 内必须复用 `_tx_local.conn`；`_migrate_to_v8(conn)` 不接收配置目录路径且缺少 `daily_signals`/`trades` 重建回填及 v8→v7 回退方案；`CPU_READONLY` 未规定 macOS 下必须 `spawn`/`Popen` 而非 `fork`。
   - **修复动作**：修正方法名；规定 `_read_conn()` 在事务内复用 `_tx_local.conn`；将 `release_v1` 引导拆为显式传参或启动期幂等 `bootstrap_initial_release`；补齐表重建 SQL 映射、历史行哨兵 `release_id` 回填与 v8→v7 停服回退 Runbook。

8. **C-B8｜清理 `FeatureRange` 语义越界、统一基数与命名冲突，并补齐进程生命周期与 P0 E2E 验证门槛**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Overview`（`1,801 + 4 = 1,805`）、`## The Problem`（`1,808 只标的`）、`## Technical Plan (Architecture)` 第 1、2、4 节（完整 DDL、`LEDGER_BACKUP_TABLES`、`_VERIFIED_SCHEMAS`、`astock-worker` 二选一）、`## Detailed Implementation Plan` 条目 1、12、13 & `Verification Plan`（`< 100 KB` vs `20–50 KB`、缺 P0 E2E）。
   - **问题描述**：`FeatureRange` 泄漏过多底层 DDL 与内部变量名；`1,805` vs `1,808`、`release_v1` vs `v1`、`14:40–14:55` vs `14:30–14:55` vs `14:25–15:05`、“Webhook 密钥” vs “Webhook URL”多处冲突；`supervisor.py` 缺少单实例锁、进程组防孤儿及 MacBook 合盖休眠跨窗防误触发校验；P0 无 E2E 门槛且并发写/僵尸回收/幂等重放未列入验证。
   - **修复动作**：将 DDL 与内部符号下沉至 `Detailed Implementation Plan`；统一全局常量口径；锁定 `python -m astock_quant.jobs.worker` 单一起动方式；补全 `supervisor.py` 进程组/休眠校验与 P0–P3 全量高风险验收矩阵。

---

### 🟡 Major（应在本轮设计修订中解决或裁决）

1. **C-M1｜评估简化单人本地架构以消除过度工程（Stage 5/8 反膨胀裁决）**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Non-Goals`、`## Technical Plan (Architecture)` 第 2、5、6 节（`config_drafts` + `revision` 乐观锁、SSE、`lightweight-charts` + `echarts`、Pydantic JSON Schema 表单）。
   - **问题**：单人本地应用引入 `config_drafts` 乐观锁双工厂路径、同步 `def` 驱动 SSE（易占线程池并钉死 WAL）、双图表库联动及自研 Schema 表单渲染器，性价比失衡；且生产日线同步包含 `draft` 池违背生产隔离。
   - **修复动作**：建议收口为不可变单快照表（或保留草稿但剔除 `draft` 出生产日线同步并集）；取消 SSE 改用 TanStack Query 轮询；图表统一 `echarts`；高频静态表单 + 低频 JSON/YAML Diff 编辑器替代自研通用 Schema 表单。

2. **C-M2｜补齐发布并发乐观锁、30s 冷却与单飞键版本绑定、以及 14:25 窗口在途任务让出协议**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 3、4、5 节（`compute_decision_fingerprint`、单飞 + 30s 冷却、`DATA_WRITE` 交易窗口让路）。
   - **修复动作**：草稿写与发布校验 `expected_revision`（不匹配返 `409`）；冷却键与单飞 `dedupe_key` 绑定 `active_release_id`；`DATA_WRITE` 长任务在每批 ≤100 提交间隙检查窗口时钟并主动让出锁回退 `queued`。

3. **C-M3｜补齐 CUJ 与 REST 端点缺口（跳过订单、`live`/`paper` 弹窗锁定、异常处理）及前后端 OpenAPI 契约同步**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G1、`## Critical User Journeys (CUJs)`、`## Technical Plan (Architecture)` 第 5 节、`## Detailed Implementation Plan` 条目 16。
   - **修复动作**：补充 `POST /api/front/orders/skip` 端点与行情超时/SSE 断连分支；在 P1 增加 `openapi.json` → TypeScript 类型生成校验；缩短 P0+P1 闭环以尽早删除 `dashboard.py`。

4. **C-M4｜明确 `pyproject.toml` 依赖精确清单、`plotly` 去留、静默 Fallback 禁令与测试验收门禁**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 1、13、21 & `Verification Plan`。
   - **修复动作**：明确是否新增 `python-multipart`/`sse-starlette`/`pytest-asyncio` 及 P3 是否移除 `plotly`；`app.py` 静态挂载加 `check_dir=False` 容错；列出 4 个待重写旧测试精确路径与 3 个新专项测试命名，严禁生产入口静默回退 env；补齐 P3 研究契约测试与前端 Vitest/Playwright 烟测。

5. **C-M5｜修正 `FeatureRange` 文档结构、缩写定义与未决问题归属**
   - **可核验引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Open Questions`、`## Non-Functional Requirements` 末尾（`### Additional Resources`、`### Future Improvements`）、`## Goals` G3/G4/G5。
   - **修复动作**：将已决 OQ1–OQ3 移入 `Alternatives Considered`；将尾部两节升格为二级标题 `## Additional Resources` 与 `## Future Improvements`；首次展开 `PIT`/`DSR`/`D2`/`dd_guard`/`SSE`/`DTO`/`CA`；将模糊表述量化。

---

### 🟢 Nit（顺手修正）

1. **C-N1**：修正 `dashboard.py` 行数表述（实际 3,114 行，文档写 3,115 行）。
2. **C-N2**：统一中文写作风格，将 `Alternatives Considered` 的 `Rejected by author:` 与 `NFR` 英文子标题中文化；将 `$O(1)$ 回滚` 改写为“单事务原子指针回滚”。
3. **C-N3**：明确 `LEDGER_BACKUP_TABLES` 追加表名清单、`prune_ephemeral_tables` 对 `async_jobs` 的清理保留天数，以及统一 `Action (Phase)` 标注与金额浮点容差口径（精确到分或 `<= 1e-6`）。

---

## 二、可追溯性矩阵（Traceability Matrix）

| 合并行动项 | 级别 | 来源阶段与原始发现 |
| :--- | :--- | :--- |
| **C-B1** 解耦 `watchlist` 与 `universe.py` 6 函数 | 🔴 Blocker | Stage 5 Zoom-Out #1；Stage 7 Design B1；Stage 7 Structural #5；Stage 8 #3；Stage 9 Codebase #3 |
| **C-B2** 修复 `MAINTENANCE_EXCLUSIVE` 自指悖论、跨进程缓存失步与双锁序 | 🔴 Blocker | Stage 5 Zoom-Out #2；Stage 5 Catalyst #1；Stage 6 #3；Stage 7 Design B3；Stage 8 #2；Stage 9 Readiness #3.2；Stage 9 Codebase #5, #8；Stage 9 Style #2 |
| **C-B3** 锁定唯一回滚模型（指针 vs `rollback_from_id` 新行） | 🔴 Blocker | Stage 6 #1；Stage 7 Style #3；Stage 8 #5 |
| **C-B4** 闭合 `idempotency_key`、部分成交与跨版本重算状态机 | 🔴 Blocker | Stage 5 Zoom-Out #4；Stage 6 #2；Stage 7 Design B4；Stage 8 #5 |
| **C-B5** 解决 G5 与 `protected_holding` 及 `AppConfig`/env 归属冲突 | 🔴 Blocker | Stage 5 Zoom-Out #3；Stage 7 Design B5, M1；Stage 8 #1, #7；Stage 9 Codebase #4 |
| **C-B6** 修复 P0–P2 分期可运行性断层与 P3 后端缺失 | 🔴 Blocker | Stage 5 Catalyst #2；Stage 6 #7；Stage 8 #3, #11；Stage 9 Readiness #1.1, #1.2, #2.1；Stage 9 Codebase #11；Stage 9 Style #3 |
| **C-B7** 补齐 `db.py` 方法名、`_read_conn()` 复用与 `migrations.py` v8 引导链路 | 🔴 Blocker | Stage 7 Design B2；Stage 8 #8；Stage 9 Readiness #3.1；Stage 9 Codebase #1, #2, #6, #7, #9 |
| **C-B8** 清理语义越界、统一基数/命名冲突、补全进程生命周期与 P0 E2E 门槛 | 🔴 Blocker | Stage 5 Zoom-Out #5；Stage 6 #4, #5；Stage 7 Structural #1, #2, #3；Stage 7 Style #1, #2；Stage 8 #4, #9；Stage 9 Readiness #2.2, #3.3, #4.1；Stage 9 Style #1, #4 |
| **C-M1** 评估反膨胀简化（单快照/轮询/单一 `echarts`/静态+Diff 表单/剔除 `draft` 出生产同步） | 🟡 Major | Stage 5 Catalyst #3, #4, #5, #6；Stage 8 #5, #6 |
| **C-M2** 补齐发布乐观锁、冷却/单飞绑定版本、窗口在途任务让出协议 | 🟡 Major | Stage 7 Design B6, M2, M3 |
| **C-M3** 补齐 CUJ/REST 缺口与 OpenAPI→TS 契约同步 | 🟡 Major | Stage 7 Design M4；Stage 8 #10, #11 |
| **C-M4** 明确 `pyproject.toml` 依赖/`plotly`、无 `dist` 容错与测试门禁细化 | 🟡 Major | Stage 9 Readiness #1.3, #3.4, #4.2；Stage 9 Codebase #10；Stage 9 Style #5, #6, #7, #8, #9, #10 |
| **C-M5** 修正文档结构（NFR 尾部标题层级）、缩写定义与模糊措辞 | 🟡 Major | Stage 6 #6；Stage 7 Structural #4, #6, #7, #8, #9；Stage 7 Style #4, #5, #6, #7, #8, #9 |
| **C-N1 ~ C-N3** 行数修正、中文化体例、备份表清单与浮点容差规范 | 🟢 Nit | Stage 5 Catalyst #7；Stage 6 #8；Stage 7 Structural #10, #11, #12；Stage 7 Style #10, #11；Stage 8 #12；Stage 9 Readiness #2.3, #4.3；Stage 9 Codebase #12, #13；Stage 9 Style #11, #12, #13 |
