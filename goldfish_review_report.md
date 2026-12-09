Status: resolved

# Goldfish Annotated Review Report

**Target:** `docs/designs/frontend-backend-split-and-release-governance.md` (`full file`)

## Resolution Summary

*   **Accepted & Applied (`PROPOSE FIX`):** 14 (`C-B1`–`C-B8`, `C-M2`–`C-M5`, `C-N1`, `C-N3`)
*   **Contested (`CONTEST`):** 0
*   **Escalated & Skipped (`ESCALATE`):** 1 (`C-M1`, bypassed per user `auto accept`)
*   **Declined (`DECLINE`):** 1 (`C-N2`, bypassed per user `auto accept`)
*   **Remaining Unaddressed Issues:** 1 escalated trade-off item (`C-M1`, open for optional future simplification)

## Prioritized Findings & AI Suggestions

### [C-B1] [`egm-zoom-out` / `egm-design` / `egm-codebase-details`] - Severity: Blocker
*   **Affected Scope:** `Data Model & Ownership / Universe`
*   **Discrepancy Description:** `watchlist` 表与 `src/astock_quant/data/universe.py` 中 6 个直接读写该表的函数（`decouple_etf_pool`、`sync_universe_to_db`、`refresh_fundamental_risk_to_db`、`enrich_watchlist_metadata`、`backfill_universe_snapshots_to_db`、`audit_pit_snapshot_coverage`）尚未与 `config_releases` 解耦。
*   **Rationale:** 若不解耦，发布快照切换后上述任务仍可能读写旧 `watchlist` 表或覆盖生产标的状态，导致选股池与发布版本不一致。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 经代码核查，`universe.py` 确实存在这 6 个直接读写 `watchlist` 表的函数，且设计文档未明确 `watchlist` 废弃路径与 `instruments` 元数据迁移方案。
*   ***Proposed Edit:***
    *   Location: `Goals (G3)`、`Technical Plan §2`、`Detailed Implementation Plan #8`
    *   Change: 明确 `watchlist` 表在 v8 迁移后标记为只读/废弃；将标的元数据与基本面风险字段下沉至 `instruments` 表；逐一重构 `universe.py` 中 6 个函数以显式接收标的代码列表与 `release`/`draft` 上下文。

### [C-B2] [`egm-design` / `egm-implementation-readiness` / `egm-codebase-details`] - Severity: Blocker
*   **Affected Scope:** `Maintenance & Locking / Backup & Restore`
*   **Discrepancy Description:** `MAINTENANCE_EXCLUSIVE` 存在四重并发/一致性隐患：(1) `async_jobs` 位于 `quant.db` 内，恢复数据库时会自覆盖正在执行的恢复任务状态；(2) `sqlite3.Connection.backup` 保留相同 `(st_dev, st_ino)`，且 Worker 无法清理 Uvicorn 进程内的 `_VERIFIED_SCHEMAS` 缓存；(3) `.maintenance.lock` 与 `.daily_runner.lock` 加锁顺序未统一，存在死锁风险；(4) `maintenance.py` 的 `pre_restore` 使用 `shutil.copy2`，可能丢失 WAL 未刷盘事务。
*   **Rationale:** 数据库恢复若发生自覆盖、跨进程 Schema 缓存陈旧或锁死，会导致线上状态损坏或服务不可用。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 已在 `storage/db.py`、`storage/maintenance.py` 与 `scheduler/daily_runner.py` 核实实现，问题属实。
*   ***Proposed Edit:***
    *   Location: `Technical Plan §1, §4`、`Detailed Implementation Plan DDL & #6, #12, #13`
    *   Change: 将 `async_jobs` 与 `maintenance_state` 独立迁至 `data/ops.db`，由 `supervisor.py` 编排冷恢复（停 Worker → 替换 → 重启 API 与 Worker）；`pre_restore` 改用 `sqlite3.Connection.backup`；强制全局锁序为 `.maintenance.lock` → `.daily_runner.lock` 并增加 `PID + TTL` 陈旧锁回收。

### [C-B3] [`egm-design` / `egm-structural`] - Severity: Blocker
*   **Affected Scope:** `Release Governance & Rollback`
*   **Discrepancy Description:** 回滚机制存在内部矛盾：前文定义 `$O(1)$` 指针切换（`release_id == 1`），后文 DDL 却在 `config_releases` 表中设计了 `rollback_from_id` 新建行模型。
*   **Rationale:** 两种模型语义互斥，直接影响 `order_confirmations`、`daily_signals` 关联外键及版本历史展示。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 必须统一为单一权威模型以避免实现歧义。
*   ***Proposed Edit:***
    *   Location: `Technical Plan §2`、`Detailed Implementation Plan DDL & #5`
    *   Change: 锁定纯指针切换模型（更新 `app_meta.active_release_id`），移除 `config_releases.rollback_from_id`，新增 `release_audit_log` 审计表。

### [C-B4] [`egm-design` / `egm-codebase-details`] - Severity: Blocker
*   **Affected Scope:** `Order Confirmation & Execution`
*   **Discrepancy Description:** `trades.idempotency_key` 缺乏部分成交、超额成交、100 股整手校验规则；同日跨版本切换后 `order_confirmations` 扣减口径未定义；批量确认“先卖后买”未明确单事务原子性。
*   **Rationale:** 缺少幂等键粒度、整手校验与跨版本扣减规则会导致重复下单或资金/持仓错账。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 涉及账本核心正确性，需在设计阶段把边界规则写死。
*   ***Proposed Edit:***
    *   Location: `CUJ 1/3`、`Technical Plan §2, §5.1`、`Detailed Implementation Plan #9, #10`
    *   Change: 规范幂等键为 `<submission_batch_uuid>:<code>:<side>`；批量“先卖后买”单事务 `BEGIN IMMEDIATE` 全成或全败；100 股整手校验（零股全卖豁免）；超额返回 `409`；同日跨版本重算按实时 `trades`/`positions` 扣减并将旧版置为 `superseded`。

### [C-B5] [`egm-zoom-out` / `egm-design` / `egm-codebase-details`] - Severity: Blocker
*   **Affected Scope:** `Goals (G5) / Config Ownership`
*   **Discrepancy Description:** (1) G5 承诺“不修改 `strategy/`”，但 `protected_holding=True` 若进入横截面打分会污染排名；(2) `AppConfig` 9 个子模型与 7 个 `ASTOCK_*` 环境变量归属矩阵缺失；(3) 直接阻断环境变量会破坏现有 225 个单测。
*   **Rationale:** 配置所有权与策略隔离边界不清会导致回归测试大面积失败或策略行为漂移。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 经核查 `config.py`，必须在保持 `strategy/` 零侵入的同时明确外围通道与测试兼容策略。
*   ***Proposed Edit:***
    *   Location: `Technical Plan §3`、`Detailed Implementation Plan #7, #9, #10`
    *   Change: 确立“内核零侵入 + 外围双通道”（仅 `resolved_universe` 进 `strategy/`，脱池持仓走 Exit-Only Overlay 并拒收 `BUY` `409`）；补全 9 子模型与 7 环境变量穷举矩阵；环境变量屏蔽仅作用于生产入口（Fail-Closed），保留 `load_config()` 供 225 单测兼容。

### [C-B6] [`egm-structural` / `egm-implementation-readiness`] - Severity: Blocker
*   **Affected Scope:** `Phased Rollout P0-P3`
*   **Discrepancy Description:** P0–P2 分阶段可运行性存在断层：`dashboard.py` 只读护栏滞后至 P1；P1 切换 `astock ui` 后 P1–P2 管理后台与研究台无入口；#14 遗漏 P3 后端路由。
*   **Rationale:** 按原计划执行将导致 P0–P2 阶段出现无法运行或功能失联的半成品。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 分阶段交付必须保证每期独立可运行。
*   ***Proposed Edit:***
    *   Location: `Goals (G6)`、`Detailed Implementation Plan 统一顺序 & #11, #14, #20`
    *   Change: `dashboard.py` 只读护栏前移至 P0；P1–P2 保留只读 `astock ui --legacy`；#14 明确覆盖 P3 `routes_admin.py` 与 `schemas.py` 研究类端点。

### [C-B7] [`egm-codebase-details` / `egm-implementation-readiness`] - Severity: Blocker
*   **Affected Scope:** `Storage / Concurrency / Migration`
*   **Discrepancy Description:** `db.py` 符号名错误（`get_signal_report` → `get_signal_report_for_date`）；`_read_conn()` 未复用活跃 `self._tx_local.conn`；`_migrate_to_v8(conn)` 缺少 `config_dir`；缺 `daily_signals` 重建 SQL（哨兵 `0`）、v8→v7 回退 Runbook 及 `CPU_READONLY` `spawn` 约束。
*   **Rationale:** 符号名错误、连接复用缺陷与迁移脚本缺参会直接导致迁移失败或运行时异常。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 均已对照源码验证。
*   ***Proposed Edit:***
    *   Location: `Technical Plan §4`、`Detailed Implementation Plan DDL, Runbook & #3, #4, #12`
    *   Change: 修正方法名、规定 `_read_conn()` 事务内复用写连接、拆分 `bootstrap_initial_release(db, config_dir)`、补全 `daily_signals` 重建 SQL（`release_id = 0`）、v8→v7 回退 Runbook 与 `spawn`/`start_new_session=True` 约束。

### [C-B8] [`egm-comprehension` / `egm-style` / `egm-implementation-readiness`] - Severity: Blocker
*   **Affected Scope:** `FeatureRange / Topology / Runtime / Acceptance`
*   **Discrepancy Description:** `FeatureRange` 混入底层 DDL 与内部符号；标的总数 `1,805` vs `1,808`（缺 3 `style_benchmarks`）；版本命名 `release_v1` vs `v1`；三时间窗口未对齐；`Webhook 密钥` vs `Webhook URL`；`astock-worker` vs `python -m astock_quant.jobs.worker`；`supervisor.py` 缺单实例锁、`os.killpg` 与休眠唤醒守卫；缺 P0 E2E 与载荷口径未统一。
*   **Rationale:** 跨章节冲突与运行环境缺口会阻碍团队协同与验收。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 均为可核查的内部冲突点。
*   ***Proposed Edit:***
    *   Location: 全文相关章节
    *   Change: 将 DDL/内部符号下沉至 `Detailed Implementation Plan`；统一 `1,808` 标的与 G3 纳入 `style_benchmarks`；统一 `v1`、`Webhook URL`、`python -m astock_quant.jobs.worker` 与三段式时间窗口；补全 `supervisor.py` 生命周期防护与 P0 E2E、载荷预算区分。

### [C-M1] [`egm-inventive-catalyst`] - Severity: Major
*   **Affected Scope:** `Architecture / Open Questions / Alternatives Considered`
*   **Discrepancy Description:** 提出 6 项反膨胀简化建议：单不可变快照替代 `config_drafts`+乐观锁、轮询替代 SSE、单一 `echarts` 替代双图表库、静态表单+JSON Diff 替代 SchemaForm、P3 研究保留在 Python 侧、将 `draft` 从 14:30 生产同步中剔除。
*   **Rationale:** 个人本地工具可权衡降低前端/实时复杂度与生产窗口风险。
*   ***AI Suggestion:*** ESCALATE *(Skipped per user `auto accept`)*
*   ***Justification:*** 涉及已锁定技术选型与产品范围权衡，按用户 `auto accept` 指令跳过不改。
*   ***Proposed Edit:***
    *   Location: N/A
    *   Change: 跳过，保留原方案。

### [C-M2] [`egm-design` / `egm-implementation-readiness`] - Severity: Major
*   **Affected Scope:** `Concurrency / Notifications / Job Yielding`
*   **Discrepancy Description:** 写接口未强制校验 `expected_revision`/`expected_active_release_id`（`409`）；30s 冷却与 `dedupe_key` 未绑定 `active_release_id` 且成交确认后未失效缓存；在途 `DATA_WRITE` 缺少批边界让步重排机制。
*   **Rationale:** 缺少乐观锁与任务让步机制会导致并发覆盖或写保护窗口被穿透。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 补充标准乐观锁校验与批边界让步即可闭环。
*   ***Proposed Edit:***
    *   Location: `Technical Plan §2, §3, §4, §5`、`Detailed Implementation Plan #5, #8, #10, #12`
    *   Change: 写接口强制校验乐观锁返 `409`；冷却与单飞键绑定 `active_release_id` 且成交/跳过后失效缓存；`DATA_WRITE` 在批边界让步并重排 `not_before=15:05`。

### [C-M3] [`egm-comprehension` / `egm-design`] - Severity: Major
*   **Affected Scope:** `CUJs / API Endpoints`
*   **Discrepancy Description:** 缺少 `POST /api/front/orders/skip` 端点、行情超时/SSE 重连/损坏备份恢复 CUJ 异常路径，以及 P1 `openapi.json` → `types.ts` 契约校验。
*   **Rationale:** 异常路径与前后端类型同步缺位会导致联调返工与边缘场景体验缺失。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 补齐接口、异常 CUJ 与 OpenAPI 契约同步即可消除缺口。
*   ***Proposed Edit:***
    *   Location: `CUJ 1/5`、`Technical Plan §5`、`Detailed Implementation Plan #14, #16, Verification Plan`
    *   Change: 新增 `POST /api/front/orders/skip`；补充三条异常路径；在 P1 增加 `openapi.json` → `types.ts` 契约同步门禁。

### [C-M4] [`egm-implementation-readiness` / `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** `Dependencies / Testing / Rollout Verification`
*   **Discrepancy Description:** `pyproject.toml` 缺精确依赖与 P3 `plotly` 核查；静态挂载缺 `check_dir=False`；测试清单未明确 4 重写 + 4 新增 + Vitest 烟测且混算 225 基线；`rg "streamlit"` 未限定 P3 及文档目录。
*   **Rationale:** 依赖与静态目录防护缺失会导致干净环境启动失败，测试口径混杂不利于回归门禁。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 已对照 `pyproject.toml` 与现有测试核实。
*   ***Proposed Edit:***
    *   Location: `Detailed Implementation Plan #1, #13, #21, Verification Plan`
    *   Change: 明确依赖版本与 `plotly` 核查；`StaticFiles(..., check_dir=False)`；显式列出全部测试文件并与 225 基线分开统计；限定 `rg "streamlit"` 验收范围。

### [C-M5] [`egm-style` / `egm-structural`] - Severity: Major
*   **Affected Scope:** `Document Structure & Terminology`
*   **Discrepancy Description:** `OQ1-OQ3` 归档至 `Alternatives Considered`；`### Additional Resources` 与 `### Future Improvements` 升为 `##` 并删除 `---`；展开首次出现缩写并量化模糊描述。
*   **Rationale:** 规范章节层级与术语展开有助于无上下文读者准确理解。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 纯结构与可读性改进。
*   ***Proposed Edit:***
    *   Location: 全文结构与术语首次出现处
    *   Change: 归档已决 OQ1–OQ3、升级二级标题、移除全部 `---` 分割线、首次展开 `PIT`/`DSR`/`SSE`/`DTO`/`CA`/`SSR`/`dd_guard`/`D2` 并量化时间与退避参数。

### [C-N1] [`egm-codebase-details`] - Severity: Nit
*   **Affected Scope:** `Overview / The Problem / Alternative B`
*   **Discrepancy Description:** `src/astock_quant/web/dashboard.py` 实际为 `3,114 行`，文档写为 `3,115 行`。
*   **Rationale:** 行数统计存在 1 行偏差。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 精确数据修正成本极低。
*   ***Proposed Edit:***
    *   Location: `Overview`、`The Problem`、`Alternative B`
    *   Change: 将 `3,115 行` 统一修正为 `3,114 行`。

### [C-N2] [`egm-style`] - Severity: Nit
*   **Affected Scope:** `Formatting & Style`
*   **Discrepancy Description:** 建议中文化 `Rejected by author:`、英文 NFR 子标题及 `$O(1)$ 回滚`。
*   **Rationale:** 轻微风格偏好。
*   ***AI Suggestion:*** DECLINE *(Skipped per user `auto accept`)*
*   ***Justification:*** 现有中英混排工程术语清晰无歧义，保留现状。
*   ***Proposed Edit:***
    *   Location: N/A
    *   Change: 不做修改。

### [C-N3] [`egm-implementation-readiness`] - Severity: Nit
*   **Affected Scope:** `Backup Tables / Retention / Test Tolerances`
*   **Discrepancy Description:** 补充 `LEDGER_BACKUP_TABLES` 新增表名、`async_jobs` 30 天保留策略、统一 `<Action> (<Phase>)` 标注与 `<= 1e-6` 浮点容差。
*   **Rationale:** 消除测试断言与运维脚本的隐性假设。
*   ***AI Suggestion:*** PROPOSE FIX *(Applied)*
*   ***Justification:*** 值得采纳的工程细节补全。
*   ***Proposed Edit:***
    *   Location: `CUJ 1`、`NFR`、`Detailed Implementation Plan #4, #6, #1–21, Verification Plan`
    *   Change: 列出 `LEDGER_BACKUP_TABLES` 四个新增表名、明确 30 天清理保留期、统一 `<Action> (<Phase>)` 标注并明确 `<= 1e-6`（精确到分）误差口径。
