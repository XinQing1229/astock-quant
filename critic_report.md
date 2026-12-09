# Stage 7: Critic Review Report (`egm-design`, `egm-structural`, `egm-style`)

- **Target**: `docs/designs/frontend-backend-split-and-release-governance.md` (`FeatureRange` Lines 1..342)
- **Reviewers**: `egm-design` (`feature-spec-standard`), `egm-structural` (`feature-spec-standard`), `egm-style`
- **Date**: 2026-12-09

---

## Part 1: Design Critique (`egm-design`)

### 🔴 Blocker

#### B1. `watchlist` 表与 `universe.py` 的数据所有权未定义，与现网代码直接冲突
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 2、3 节（“v8 无损导入 `default.yaml`+`user.yaml`+`watchlist` 为 `release_v1`”、“同步覆盖 `active_release ∪ draft ∪ held ∪ benchmarks`”）。
- **问题**：代码库基线中 `universe.py` 的 6 个核心函数（`sync_universe_to_db`, `decouple_etf_pool`, `refresh_fundamental_risk_to_db`, `enrich_watchlist_metadata`, `backfill_universe_snapshots_to_db`, `audit_pit_snapshot_coverage`）全部直接读写 `watchlist` 表。文档完全未说明迁移后 `watchlist` 表是废弃、只读投影还是继续被写入，将直接导致草稿排雷/同步污染全局 `watchlist` 或与不可变快照生命周期冲突。
- **修复建议**：明确拆分“标的池成员资格（控制面）”与“标的元数据/排雷标签（数据面）”，并逐一列出 `universe.py` 6 个函数的输入源与写目标改造契约。

#### B2. SQLite 多进程写并发与 `_read_conn()` / `_tx_local` 隔离存在死锁与读己之写断裂
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 3、4 节（“`QuantDB` 拆分只读连接 `_read_conn()`（允许开启 `query_only=ON`）与显式写事务 `transaction()`”、“`DATA_WRITE`”）。
- **问题**：
  1. Uvicorn、Worker、`launchd`/`daily_runner.py` 三个独立 OS 进程仍并发写 `data/quant.db`，未规定统一的 `busy_timeout` 与 `SQLITE_BUSY` 指数退避重试上界；
  2. 现有 `db.py` 的 `_conn()` 复用 `_tx_local.conn` 以保证事务内读己之写；若强制拆分独立 `_read_conn()`，在 `transaction()` 内调用只读查询将读到旧 WAL 快照，破坏状态一致性；
  3. `CPU_READONLY` 子进程派生方式缺失，macOS + Python 3.12 下若对持锁多线程进程使用 `fork` 将触发死锁或段错误。
- **修复建议**：规定 `_read_conn()` 在 `_tx_local.conn` 存在时必须复用当前事务连接；明确 `CPU_READONLY` 必须使用 `spawn` 或 `subprocess.Popen`（`start_new_session=True`）；统一多进程 `SQLITE_BUSY` 重试上界。

#### B3. `MAINTENANCE_EXCLUSIVE` 热备恢复机制与现网 `maintenance.py`、多进程架构存在损库与死锁风险
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 1、4 节（“`.maintenance.lock` -> 通过共享状态标通知 API 进入 `503 Maintenance` -> 排空或中止其他作业 -> 执行 `PRAGMA wal_checkpoint(TRUNCATE)` -> 使用 SQLite 在线备份 API 安全替换 -> 清理 `_VERIFIED_SCHEMAS` 缓存并重建连接/重启 Worker”）。
- **问题**：Worker 清理自身进程内的 `_VERIFIED_SCHEMAS` 无法清理 Uvicorn 进程内的缓存与在途连接；503 中间件仅拦截新请求，无法排空正在运行的线程池同步请求；同时 `daily_runner.py` 持有 `.daily_runner.lock` 与 `.maintenance.lock` 未定义固定加锁顺序，存在锁序死锁与孤儿 fd 写入旧 inode 的风险。
- **修复建议**：统一先 `.maintenance.lock`（`LOCK_SH` / `LOCK_EX`）再 `.daily_runner.lock` 的加锁顺序；恢复操作由 `supervisor.py` 编排停机/排空在途请求并重启 API 与 Worker 子进程，禁止在活着的 Web 进程下替换或覆写底层库文件。

#### B4. 部分成交、`idempotency_key` 语义与跨版本同日冲突的状态机未闭合
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Critical User Journeys (CUJs)` CUJ 1/4、`## Technical Plan (Architecture)` 第 2、5 节（`idx_trades_account_idemp`、`order_confirmations` 主键 `(account, trade_date, release_id, code, side)`、“先卖后买”）。
- **问题**：
  1. 未定义 `idempotency_key` 在分批部分成交（同一建议单第一次成交 300 股、第二次补成交 400 股）与刷新弹窗后的生成边界，也未定义超额成交与 A 股手数校验；
  2. 当日从 `release_v1` 切换至 `release_v2` 后，`order_confirmations` 按 `release_id` 隔离会导致 `v2` 下已确认股数为 0，若未从最新 `trades`/`positions` 扣减将造成重复建议买入；
  3. 批量“先卖后买”若第 2 笔买入现金不足，整批是否在单一 `BEGIN IMMEDIATE` 事务内原子回滚未说明。
- **修复建议**：明确单事务全批原子提交/回滚；`idempotency_key` 绑定提交批次 UUID + `code:side`；跨版本重算基于实时持仓计算目标差额并将旧版本未终结 `order_confirmations` 标记为 `superseded`。

#### B5. 配置分层边界不清与“屏蔽策略类 env”导致的迁移及 225 测试基线断裂
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G2/G5、`## Technical Plan (Architecture)` 第 2、3 节（“`load_infra_config()`……屏蔽策略类环境变量”、“v8 无损导入 `default.yaml`+`user.yaml`+`watchlist` 为 `release_v1`”）。
- **问题**：基线 `AppConfig` 含 9 个子模型（含 `FeeConfig`, `AccountConfig`, `BacktestConfig`, `MarketConfig` 等）及 `scoring_mode`/`active_profile`，但 `config_releases` 仅列了 4 个 JSON 字段，其余子配置归属不明；若直接屏蔽策略类 env 且停读 `user.yaml`，依赖 `ASTOCK_CFG__*` 的测试与现网运行配置会断裂。
- **修复建议**：给出 `AppConfig` 全部 9 个子模型与 7 个环境变量的穷举归属表；明确屏蔽策略类 env 仅作用于生产守护入口并输出明确告警，避免破坏 225 测试基线，且在 v8 首次引导时明确对现网 env 覆写的处理策略。

#### B6. 发布/回滚与草稿编辑缺乏并发控制（乐观锁与事务边界缺失）
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 2、5 节（`config_drafts` 含 `revision`、`PUT /api/admin/draft`、`POST /api/admin/releases/publish`、`rollback`）。
- **问题**：`PUT /api/admin/draft` 与 `publish` 若不强校验 `expected_revision` 与 `expected_active_release_id`，并发保存或回测期间修改草稿会导致未验证参数上线；同时未说明 `publish`/`rollback` 后 `config_drafts.base_release_id` 与草稿内容如何处置。
- **修复建议**：强制草稿写与发布接口校验 `expected_revision`（不匹配返回 `409 Conflict`），记录回测对应的 `draft_revision`，明确发布/回滚事务内对 `config_drafts` 行的确切更新规则。

### 🟡 Major

#### M1. 脱池保护态（`protected_holding=True`）的策略计算与风控边界模糊
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Critical User Journeys (CUJs)` CUJ 4、`## Technical Plan (Architecture)` 第 3 节（`protected_holding=True`）。
- **修复建议**：明确保护态标的不参与横截面排序分母，仅执行绝对风控/退出评估；在 `POST /api/front/trades/confirm` 后端对保护态 `BUY` 返回 `409`/`422`。

#### M2. 决策缓存指纹、30s 冷却与单飞 `dedupe_key` 存在发布切换期竞态
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 3、5 节（`compute_decision_fingerprint`、单飞 + 30s 冷却）。
- **修复建议**：冷却键与单飞 `dedupe_key` 均绑定 `active_release_id`（版本变更豁免冷却），确认成交后同步失效当日对应决策缓存或叠加最新流水。

#### M3. 交易窗口让路（14:25–15:05）未定义“已在运行中的长写任务”如何处理
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Critical User Journeys (CUJs)` CUJ 5、`## Technical Plan (Architecture)` 第 4 节（“14:25–15:05 优先 `preclose_refresh`，其余延后至 15:05”）。
- **修复建议**：明确 `DATA_WRITE` 任务在每批 ≤100 行提交间隙检查窗口时钟，进入 14:25–15:05 且有高优任务时保存进度并回退为 `queued`（`not_before=15:05`）释放写锁。

#### M4. CUJ 1–5 缺失关键异常/恢复路径与可测试验收标准
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Critical User Journeys (CUJs)` CUJ 1–5、`## Goals` G1（“标记跳过”、“弹窗二次账本锁定”）。
- **修复建议**：在 Technical Plan 5 补齐 `POST /api/front/orders/skip` 端点，并在 CUJ 中补充行情源超时、SSE 断连重连及备份损坏回退分支。

#### M5. `supervisor.py` 缺少单实例防重、崩溃退避上限与旧 Streamlit 只读隔离实现方案
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 1 节、`## Non-Functional Requirements`（“P0–P2 禁用其直接写 `config/user.yaml` 与破坏性恢复按钮”）。
- **修复建议**：为 `supervisor.py` 增加 `data/.supervisor.lock` 排他锁与崩溃熔断次数上限。

---

## Part 2: Structural & Style Review (`egm-structural` & `egm-style`)

### 🔴 Blocker

1. **S1 `[语义边界]` `FeatureRange` 泄漏大量 `Detailed Implementation Plan` 底层实现细节**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 2、3、4、6 节（3 段完整 `CREATE TABLE` DDL、`LEDGER_BACKUP_TABLES`、`_read_conn()`、`同步 def`、`protected_holding=True`、`_VERIFIED_SCHEMAS`、`worker_interrupted`、`chartTokens.ts`、`.daily_runner.lock`/`.maintenance.lock`）。
   - **修正建议**：将完整 SQL DDL、内部变量名/缓存字典名、Python 关键字与具体前端文件名下沉至 `## Detailed Implementation Plan`，`Technical Plan` 仅保留逻辑实体职责、约束与外部 API 契约。

2. **S2 `[跨章节一致性]` 标的池规模基数（`1,805` vs `1,808`）与同步并集口径（遗漏 `style_benchmarks`）冲突**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Overview`（“1,801 只纯 A 股 + 4 只跨类避险 ETF”）、`## Goals` G1/G3（“1,805 只”、“「已发布池 ∪ 活跃草稿池 ∪ 当前持仓」”）、`## The Problem` 第 3 条（“1,808 只标的”）、`## Technical Plan (Architecture)` 第 3 节（`style_benchmarks`）。
   - **修正建议**：在 `Overview` 统一拆明交易标的数（1,805）与含风格基准的同步全集（1,808），并在 G3 中补齐 `style_benchmarks`。

3. **S3 `[一致性]` 版本号命名契约冲突（`release_v1`/`release_vN` vs `v1`/`v2`）与回滚字段二义性**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G5（`release_v1`）、`## Technical Plan (Architecture)` 第 2 节（`version_tag TEXT NOT NULL UNIQUE, -- 如 v1, v2`；`rollback_from_id INTEGER, -- 若为回滚生成的新记录或指针审计字段`）。
   - **修正建议**：全局统一单一版本号格式并加格式约束；锁定单一回滚模型，删除 `rollback_from_id` 注释中的“或”字二义性。

### 🟡 Major

4. **S4 `[追溯性 & 一致性]` 交易时间窗口三套边界并行且 Webhook 配置命名三方不一致**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## The Problem`（`14:40–14:55`）、`## Goals` G1（`14:30–14:55`）、G4（`14:25–15:05`）；`## Goals` G2（“Webhook 密钥”）vs `## Non-Functional Requirements`（“Webhook URL”）。
   - **修正建议**：建立时间窗口分层定义表（区分历史窗口、尾盘决策窗口与后台写保护缓冲窗口）；将“Webhook 密钥”统一为“通知 Webhook URL（`ASTOCK_NOTIFY_WEBHOOK_URL`）”。

5. **S5 `[追溯性]` CLI 三端一致落地点、P2“四源脑裂”计数与 `CPU_READONLY` 并发上限在架构层悬空**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## The Problem` 第 1–3 条、`## Goals` G2/G6、`## Open Questions`（“当前无未决架构问题（原 OQ1...OQ3...）”）。
   - **修正建议**：补充 CLI 配置/配色统一方案；核实“四源”清单并明确 `watchlist` 处置；将已决 OQ1–OQ3 移入 `Alternatives Considered`；在 `Open Questions` 保留真实未决边界或在正文补齐裁决。

6. **S6 `[格式与精确性]` 标题层级断裂、领域缩写未定义与规范措辞模糊**
   - **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Non-Functional Requirements` 末尾（`### Additional Resources` 与 `### Future Improvements` 被挂在二级标题 `NFR` 下）、`## Goals` G3/G4/G5（`PIT`、“默认让路重型写入任务”、“无损导入”）、`## Non-Goals`（`SSR`、“提前耦合 D2 数据纵深项”）、`## Technical Plan (Architecture)` 第 5 节（`DTO`、`SSE`、`CA`、`dd_guard`、`DSR`）。
   - **修正建议**：将尾部两节改为二级标题 `## Additional Resources` 与 `## Future Improvements` 并删去充当分节符的 `---`；所有缩写与内部代号首次出现时展开定义；将模糊表述替换为可验证阈值与断言。

### 🟢 Nit

7. **N1 `[体例与精确度]`**：`dashboard.py` 实际 3,114 行（文档写 3,115 行）；`Alternatives Considered` 英文前缀 `Rejected by author:` 与 `NFR` 英文子标题建议中文化；`$O(1)$ 回滚` 建议改写为“单事务原子指针回滚”；`POST /api/admin/draft/universe/add|remove|toggle-regime|decouple-etfs` 拆列为独立端点。
