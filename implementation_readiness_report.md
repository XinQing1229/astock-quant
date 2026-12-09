# Stage 9: Implementation Readiness Report

- **Target**: `docs/designs/frontend-backend-split-and-release-governance.md` (`DetailedRange` Lines 343..526)
- **Reviewers**: `egm-implementation-readiness`, `egm-codebase-details`, `egm-style`
- **Overall Gate**: `NO-GO`
- **Date**: 2026-12-09

---

## 一、分期顺序与依赖闭环 (`egm-implementation-readiness`)

### 1. `🔴 Blocker` P0 破坏旧配置写路径与 Schema，但旧看板护栏推迟至 P1，导致 P0 结束时处于配置撕裂与不可运行状态
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 3、7、20（P0 `废弃 save_user_config 兼容存根`、`扩 trades 与 daily_signals 主键` vs P1 `Modify in P1 → Delete in P3`、`同步在旧 web/dashboard.py 禁用直写 config/user.yaml 与破坏性恢复操作`）。
- **修补方案**：将 `dashboard.py` 禁写护栏前移至 **P0**；明确 `save_user_config` 过渡行为并核对 4 个耦合 `dashboard.py` 的旧测试在 P0 Schema v8 下的夹具兼容性。

### 2. `🔴 Blocker` P1 切换 `astock ui` 至仅含 2 页的新前台，导致 P1–P2 期间后台与研究功能无入口（功能断档）
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 第 2–4 步 & 条目 11（`astock ui 启动 supervisor.py`）。
- **修补方案**：在条目 11（`cli/app.py`）中明确 P1–P2 保留 `astock ui --legacy`（或 `astock legacy-ui`）以只读安全模式拉起旧 Streamlit 看板，P3 一并下线。

### 3. `🟡 Major` P0 提前塞入 P1–P3 的前端 DTO 与全部 14 种业务处理器，造成跨期范围膨胀与无消费者死代码
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 2、10、12（P0 新增 `FrontDecisionDTO`/`get_symbol_diagnostics_dto`/`14 种业务处理器`）。
- **修补方案**：按分期拆分落地：P0 仅落地核心领域模型与 P0–P1 必需处理器；`Front*DTO` 移至 P1；管理类处理器移至 P2；`get_symbol_diagnostics_dto` 与研究类处理器移至 P3。

---

## 二、代码库精确匹配与任务颗粒度 (`egm-codebase-details` & `egm-implementation-readiness`)

### 4. `🔴 Blocker` `db.py` 目标方法名与真实代码库不匹配
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 4（`save_signal_report / get_signal_report`）。
- **代码库基线**：`src/astock_quant/storage/db.py` 实际方法名为 `get_signal_report_for_date`，不存在 `get_signal_report`。
- **修补方案**：修正为 `get_signal_report_for_date` 并明确 `release_id` 入参及默认兼容签名。

### 5. `🔴 Blocker` `_migrate_to_v8(conn)` 签名无法安全定位 YAML 配置文件，且缺少调用链联动修改
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 3（`_migrate_to_v8(conn) 尾部读 default.yaml+user.yaml+watchlist 导入 release_v1`）。
- **代码库基线**：`src/astock_quant/storage/migrations.py` 中 `_migrate_to_v1..v7(conn)` 仅接收 `conn`，`apply_migrations(conn, db_path)` 未传递 `config_dir`，且 `ASTOCK_DB_PATH` 可指向任意外部路径。
- **修补方案**：扩展 `apply_migrations(conn, db_path, *, config_dir: Path | None = None)` 透传配置目录并更新全部调用方，或将 `release_v1` 引导剥离为应用启动阶段幂等初始化函数 `bootstrap_initial_release`。

### 6. `🔴 Blocker` `universe.py` 遗漏 6 个直接读写 `watchlist` 表的存量函数改造清单
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 8（`SyncRunReport、每批 ≤100 短事务、resolve_draft_universe_items(spec, db)`）。
- **代码库基线**：`src/astock_quant/data/universe.py` 存在 6 个直接读写 `watchlist` 的函数：`decouple_etf_pool`、`sync_universe_to_db`、`refresh_fundamental_risk_to_db`、`enrich_watchlist_metadata`、`backfill_universe_snapshots_to_db`、`audit_pit_snapshot_coverage`。
- **修补方案**：在 P0 条目 8 逐一列明这 6 个函数的目标表、入参改造与废弃/兼容方案。

### 7. `🔴 Blocker` `config.py` 配置拆分边界与 7 个环境变量覆盖优先级未定义，废弃 `save_user_config` 缺少联动清单
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 7（`load_infra_config()、export_config_json_schema()、废弃 save_user_config`）。
- **代码库基线**：`config.py` 含 `AppConfig` 9 个子模型与 7 个 `ASTOCK_*` 环境变量及 `save_user_config` 调用点（`service.py`、`tests/`）。
- **修补方案**：补充 9 个子模型与 7 个环境变量的精确归属矩阵，并列出 `save_user_config` 全部调用方清理清单。

### 8. `🔴 Blocker` 异步任务框架、Web API 与 P3 研究后端缺少接口契约与文件映射
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 12、14、19（`routes_admin.py` 仅标 `P1–P2`、14 种处理器未枚举）。
- **修补方案**：补齐 P3 后端文件映射（如扩展 `routes_admin.py` / `schemas.py` / `jobs/handlers.py`），以表格列全 14 种 `job_type`、锁级别、分期归属及 REST/SSE 端点契约。

---

## 三、迁移、回滚与失败恢复可操作性 (`egm-implementation-readiness` & `egm-codebase-details`)

### 9. `🔴 Blocker` v7→v8 迁移缺少 SQLite 重建表步骤、回填规则、失败回滚与降级方案
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 3（`扩 trades 与 daily_signals 主键`）。
- **修补方案**：补充 SQLite 建新表→数据回填（明确存量 `release_id` 哨兵/默认值及 `idx_daily_signals_lookup` 重建）→删旧表→重命名步骤，以及基于 `.v7.bak` 的 v8→v7 停服回滚命令。

### 10. `🔴 Blocker` 跨进程维护恢复存在架构级错误：`clear_verified_schema_cache` 与原地 `backup` 无法通知独立 Worker/Web 进程
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 4、6、13（`clear_verified_schema_cache(db_path)` vs `clear_verified_schema_cache()`、`sqlite3.Connection.backup`）。
- **代码库基线**：`db.py` 中 `_VERIFIED_SCHEMAS` 按 `(st_dev, st_ino)` 缓存，而 `sqlite3.Connection.backup` 原地覆写目标库不改变 `st_ino`；且进程内清理无法清除另一进程的缓存与连接，另外 `maintenance.py` 中的 `pre_restore_*.db` 若仍用 `shutil.copy2` 会丢失 WAL 数据。
- **修补方案**：统一 `clear_verified_schema_cache` 签名；恢复由 `supervisor.py` 编排停止 Worker + 排空 Web 后执行并重启双子进程；`pre_restore_*.db` 改用 `sqlite3.Connection.backup`；为 `.maintenance.lock` 增加 PID+TTL 死锁检测与人工解锁命令。

### 11. `🔴 Blocker` Worker 进程托管、取消作业与僵尸任务回收缺乏端到端可执行步骤
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 12、13（`supervisor.py`、`Worker 三档锁与心跳`）。
- **修补方案**：明确 `supervisor.py` 信号转发、优雅停机超时（如 10s 后 `SIGKILL`）、退避重启上限、心跳周期/失联阈值及批处理取消检查点协议。

### 12. `🟡 Major` `acquire_maintenance_lock` 锁协调、`prune_ephemeral_tables` 清理策略与 `pyproject.toml` 依赖缺口
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 1、6、11、13、15。
- **问题**：
  - `acquire_maintenance_lock` 未与 `daily_runner.py`（`.daily_runner.lock`）对齐 `LOCK_SH`/`LOCK_EX` 协议；`prune_ephemeral_tables` 未纳入 `async_jobs` 清理策略；
  - `pyproject.toml` 未锁定 `fastapi`/`uvicorn` 具体 extras（如是否含 `python-multipart`、`sse-starlette`、`pytest-asyncio`），未说明 P3 删除 `streamlit` 后 `plotly>=5.22.0` 是否一并移除，且未锁定 `astock-worker` vs `python -m astock_quant.jobs.worker` 单一入口；
  - `web_server/app.py` 静态托管未说明无 `frontend/dist` 时的容错（避免纯后端 `pytest` 导入失败）。
- **修补方案**：逐项补齐上述依赖版本、单一起动入口、`check_dir=False` 容错与锁协同规则。

---

## 四、验证计划与文档精确度 (`egm-implementation-readiness` & `egm-style`)

### 13. `🔴 Blocker` Verification Plan 存在 P0 E2E 缺失、DTO 阈值冲突及高风险路径零验证
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` `Verification Plan`（`核对 /front 响应体大小（< 100 KB）`、`225 项核心测试全绿`）。
- **问题**：
  1. 缺少 P0 端到端退出门槛（v7 样本库迁移 + `daily_runner` + P0 护栏验证）；
  2. `< 100 KB` 与前文 `20–50 KB` 冲突，且 `/front` 为 React 页面路由而非返回现金/股数的 JSON API；
  3. SQLite 并发写冲突、Worker 强杀僵尸回收、维护模式 503 拦截、幂等重放、乐观锁 409 与脱池保护态均缺少验证条目。
- **修补方案**：增补 P0 E2E 与上述高风险路径验收用例；将 `/front` 改为具体 API 路径 `GET /api/front/decision` 并统一字节阈值口径。

### 14. `🟡 Major` 测试清单开放、阶段门禁缺失与 E2E 断言不可判定
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 21 & `Verification Plan`（`注意保留 test_phase5b_p1_fixes.py 等非 UI 边界校验`、`rg "streamlit" src tests pyproject.toml`、E2E P2/P3）。
- **修补方案**：列出 4 个待重写旧测试精确路径；将 `225 项` 与新增/重写测试分开表述；为 `rg "streamlit"` 标注“仅 P3 验收”并扩展至 `README.md` 与 `docs/`；为 P2/P3 E2E 补充可执行命令与客观通过断言，并增补 P3 契约测试与前端烟测。

### 15. `🟢 Nit` 动作/阶段标注与数值容差规范
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` 条目 3、4、11、14、20 & `Verification Plan`。
- **修补方案**：统一 `Action (Phase)` 格式；明确 `LEDGER_BACKUP_TABLES` 追加表名；写明现金比对精确到分或浮点容差 `<= 1e-6`。
