# 后端架构与数据库优化方案

> 文档生成日期：2026-12-10
> 适用范围：`src/astock_quant/` 后端服务层、Web API 层、CLI 入口与 SQLite 持久化层
> 定位前提：本机单人使用、多进程（FastAPI + Worker + 定时 CLI）共享 SQLite（WAL 模式）+ Parquet Sidecar 缓存的 Python 模块化单体。

## 1. 现状评估与优化原则

当前后端整体分层清晰，CLI、Web API、后台任务队列（`ops.db`）和定时调度共享同一套 `QuantService` 核心，且已经落地了多项实用工程设计：

- 回测引擎复用组合层成交内核 `apply_fill`，降低回测与实盘/模拟盘规则偏差。
- Web 服务限制在本机回环地址，并通过 `maintenance_mode_guard` 与文件锁协调排他维护任务。
- `QuantDB._init_schema()` 具备进程内 inode 级 `_VERIFIED_SCHEMAS` 缓存，避免每次实例化重复执行迁移。
- `MarketBarsRepoMixin` 已实现按 `bars_revision` 版本的 Parquet Sidecar 缓存，≥50 只标的的批量读取直接绕开 SQLite。

结合静态代码审查与数据库实测状态（主库约 930 MB，其中 `daily_bars` 数据约 649 MB、主键索引约 134 MB、日期索引约 92 MB、空闲页约 0.5 MB，无 `sqlite_stat1` 统计表），当前最值得解决的瓶颈集中在 **SQLite 写锁无谓竞争**、**API 与服务层边界泄漏**、**统计信息缺失** 以及 **超长单文件可维护性** 四个方面。

优化原则：**先止血（消除写锁竞争与私有耦合），再提效（补统计信息与边界收敛），最后渐进拆分，明确拒绝高风险低收益的过度重构。**

## 2. 优化路线图总览

| 编号 | 优化项 | 优先级 | 风险 | 预期收益 | 主要涉及文件 |
| --- | --- | --- | --- | --- | --- |
| P0-1 | 消除只读请求触发 SQLite 写事务 | **P0（立即）** | 极低 | 消除只读接口与 Worker 的 `BEGIN IMMEDIATE` 写锁争用 | `portfolio/ledger.py`, `service.py`, `web_server/app.py` |
| P1-1 | 收敛 API 路由业务规则与私有方法调用 | **P1（短期）** | 低 | 消除对 `svc._*` 的耦合，提升逻辑复用性，规范 GET 只读语义 | `web_server/routes_admin_ledger.py`, `web_server/routes_front.py`, `services/decision_service.py` |
| P1-2 | 建立轻量 SQLite 统计信息更新流程 | **P1（短期）** | 低 | 生成并维护 `sqlite_stat1`，优化多条件/复杂查询执行计划 | `storage/db.py`, `storage/maintenance.py`, `services/market_service.py`, `storage/migrations.py` |
| P2-1 | 按子命令渐进拆分 `cli/app.py` | **P2（中长期）** | 低 | 降低 3,047 行单文件维护与评审成本 | `cli/app.py` 及新增子命令模块 |
| P2-2 | 按需收敛配置/研究路由及观察请求开销 | **P2（中长期）** | 低 | 统一服务边界，按实测热点决定是否缓存配置反序列化 | `web_server/routes_admin_config.py`, `web_server/routes_admin_research.py` |

## 3. P0：消除只读请求触发 SQLite 写事务

### 3.1 问题根因

当前几乎所有 Web API（包括 `GET /api/front/decision`、`GET /api/admin/accounts/{account}/summary`、`GET /api/admin/data-range` 等纯读接口）都会通过 `web_server/common.py` 的 `open_release_service()` 或 `open_admin_service()` 构造新的 `QuantService` 实例。调用链如下：

1. `QuantService.__init__()`（`src/astock_quant/service.py:73`）构造 `LedgerManager(self.db, self.config)`。
2. `LedgerManager.__init__()`（`src/astock_quant/portfolio/ledger.py:46-49`）无条件调用 `self.init_default_accounts()`。
3. `init_default_accounts()` 遍历 `paper`、`live` 及配置中的其他账户，逐个调用 `self.db.ensure_account(...)`。
4. `LedgerRepoMixin.ensure_account()`（`src/astock_quant/storage/ledger_repo.py:28-51`）每次都会进入 `with self.transaction()`，底层执行 **`BEGIN IMMEDIATE`** + `INSERT OR IGNORE` + `COMMIT`。

后果：即便账户早已存在，**每一个只读 HTTP 请求仍会至少抢占 2 次 SQLite 全局写锁并开关 2 条写连接**。虽然 WAL 模式下读写不阻塞，但 `BEGIN IMMEDIATE` 会直接与后台 Worker 的行情同步、决策落库等写事务互斥，引发不必要的锁等待或重试。

### 3.2 改造方案

1. **使 `LedgerManager.__init__` 无写副作用**：
   - 移除 `src/astock_quant/portfolio/ledger.py:49` 中 `LedgerManager.__init__` 里的 `self.init_default_accounts()` 调用，并同步更新 `src/astock_quant/service.py:72` 处过时的注释。
2. **依赖显式初始化 + 已有懒兜底**：
   - `QuantService.init_workspace()`（`src/astock_quant/service.py:159`）已经显式调用 `self.ledger.init_default_accounts()`，保持不变。
   - `LedgerManager._require_account()`（`src/astock_quant/portfolio/ledger.py:63-75`）已经具备“先通过 `_read_conn()` 读取 `get_account`，仅在返回 `None` 时才调用 `ensure_account`”的懒创建兜底逻辑，可无缝覆盖未执行过 `init_workspace` 的单测或全新数据库。
3. **可选加固（Web 启动期一次性初始化）**：
   - 在 `src/astock_quant/web_server/app.py` 的 `create_app()`（或 FastAPI `lifespan` 启动钩子）中，仅在进程启动时做一次轻量检查或 `init_default_accounts()`，避免首次读请求触发写事务；注意若处于维护模式或目标库尚未初始化，需做好异常容错。
4. **优化 `ensure_account()` 本身的幂等性（双保险）**：
   - 在 `LedgerRepoMixin.ensure_account()` 内部开启 `self.transaction()` 前，可先用 `self.get_account(account)` 做一次只读判断，已存在则直接返回，彻底防止后续其他调用方误触发无意义写事务。

### 3.3 验收标准

- 对 `GET /api/admin/accounts/paper/summary`、`GET /api/admin/data-range`、`GET /api/front/symbols/search` 等只读路由进行调用时，`QuantDB.transaction()` 调用次数为 **0**。
- 在空 SQLite 库上直接运行现有单元测试与 CLI 命令，默认 `paper` / `live` 账户仍能正常创建与读写。

## 4. P1：API 边界收敛与 SQLite 统计信息维护

### 4.1 P1-1：收敛 API 路由中的业务规则与私有方法调用

#### 1. 待处理除权查询收口到服务层
- **现状**：`src/astock_quant/web_server/routes_admin_ledger.py:93-107` 的 `list_admin_account_pending_ca()` 直接调用了私有方法 `svc._get_merged_corporate_actions(pos.code)` 与底层 `svc.db.list_applied_corporate_actions(acct)`，并在路由层自行遍历持仓过滤 `pos.entry_date < ex_date <= today`。
- **改造**：
  - 在 `DecisionServiceMixin`（`src/astock_quant/services/decision_service.py`，与 `apply_pending_corporate_action` 同处）新增公开方法：
    ```python
    def list_pending_corporate_actions(
        self,
        account: str,
        as_of_date: str | None = None,
    ) -> list[CorporateAction]:
        ...
    ```
  - 同时让 `generate_decision()` 中检测待确认除权的逻辑与该方法保持一致（或直接复用），避免筛选条件分叉。
  - `routes_admin_ledger.py` 路由函数收敛为参数校验 + 调用 `svc.list_pending_corporate_actions(acct)`。

#### 2. 审视 `GET /api/front/decision` 的自动回退写库行为
- **现状**：`src/astock_quant/web_server/routes_front.py:42-88` 中，`get_front_decision()` 在缓存与历史记录均未命中时，会在 **GET 请求** 内直接同步调用 `svc.generate_decision(..., save_report=True, update_nav=(mode == "review"))`。
- **风险**：GET 请求带有重计算和写库副作用，若前端多个标签页同时打开或在首次加载时重试，可能触发并发重算与写锁竞争。
- **建议方案（二选一）**：
  - **保守方案（推荐）**：保留冷启动兜底体验，但将 `save_report` 设为 `False`（或仅在 `preclose` 不更新 NAV 且加单飞锁），持久化统一交由 `POST /api/front/decision/refresh` 后台任务完成；
  - **严格 REST 方案**：未命中缓存时直接返回明确状态（如 404/202 提示触发刷新），由前端引导点击刷新或自动调用 `POST /api/front/decision/refresh`。

#### 3. 路由层直接访问 `svc.db` 的渐进收敛
- `routes_admin_research.py` 中的 `svc.db.get_global_bar_date_range()`、`svc.db.compute_current_data_version()` 以及实验按 `dataset_hash` 分组统计，可逐步收口到 `ResearchServiceMixin`。
- `routes_admin_config.py` 中草稿股票池增删（`add`/`remove`/`toggle-regime`/`decouple-etfs`）与 `draft/diff` 涉及持仓脱池预警规则，后续若 CLI 也需复用，应抽入统一配置/发布服务方法；若仅 Web 后台使用，可按需演进。

### 4.2 P1-2：建立轻量的 SQLite 查询规划统计信息更新流程

#### 1. 关键注意点：为什么不能直接跑裸 `PRAGMA optimize`
- SQLite 的默认 `PRAGMA optimize` **仅分析当前连接生命周期内执行过查询的表**。
- `QuantDB` 的 `_read_conn()` 与 `transaction()` 均为短连接模式（每次调用新建连接、用完即关）。如果在独立维护任务或同步收尾时新开连接执行 `PRAGMA optimize`，大概率不会触发任何表分析，无法生成 `sqlite_stat1`。

#### 2. 推荐落地方案
- 在 `src/astock_quant/storage/maintenance.py`（及 `QuantDB`）新增轻量分析方法：
  ```python
  def analyze_sqlite_database(
      db_path: Path | str,
      *,
      analysis_limit: int = 400,
  ) -> None:
      conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=30.0)
      try:
          conn.execute(f"PRAGMA analysis_limit={max(100, int(analysis_limit))}")
          conn.execute("ANALYZE")
      finally:
          conn.close()
  ```
  - `PRAGMA analysis_limit=400` 可限制每张索引采样扫描的行数上限，在 650 MB 的 `daily_bars` 表上也能将耗时控制在数百毫秒内，且不会长时间阻塞业务。
- **触发时机**：
  1. **大批量行情同步完成后**：在 `services/market_service.py` 的批量同步收尾（仅当实际写入行数超过阈值，如 `updated_rows >= 500` 时触发，避免单股小更新频繁跑 `ANALYZE`）。
  2. **Schema 迁移完成后**：在 `storage/migrations.py` 的 `apply_migrations()` 发生版本升级后执行一次。
  3. **定期维护任务**：`vacuum_sqlite_database()` 中已包含 `ANALYZE`，保持不变。

#### 3. 验证方式
- 执行一次后检查 `SELECT tbl, idx, stat FROM sqlite_stat1;` 确认核心表（`daily_bars`、`daily_signals`、`pit_financials`、`universe_snapshots` 等）均有统计记录。
- 对高频复杂查询（如 `get_latest_prices`、区间回测读取、`daily_signals` 查找）执行 `EXPLAIN QUERY PLAN`，确认无意外全表扫描。

## 5. P2：中长期渐进演进

### 5.1 按子命令渐进拆分 `cli/app.py`（3,047 行）
- **现状**：`src/astock_quant/cli/app.py` 承载了所有 Typer 命令与展示逻辑，文件过长。
- **拆分方式**：保持对外 CLI 命令名称和参数完全兼容，利用 Typer 的 `app.add_typer(...)` 按领域拆分为子模块：
  - `cli/app.py`：仅保留根 Typer 实例、全局回调与子命令注册。
  - `cli/decision.py`：复盘、尾盘确认、每日工作流命令。
  - `cli/ledger.py`：账本查询、持仓导入、成交确认、除权与资金流水命令。
  - `cli/market.py`：行情同步、日历同步、数据体检与备份恢复命令。
  - `cli/research.py`：回测、因子实验室、参数优化与实验管理命令。
  - `cli/web.py`：Web 服务与 Supervisor 启停命令。

### 5.2 服务层大文件与请求级实例化观察
- `services/decision_service.py`（1,361 行）主要集中在单次决策上下文准备（`_prepare_decision_market_context`）与信号/组合编排（`generate_decision`），后续若继续扩展风控或因子环节，可将其中的除权处理、复盘增量对比（`_build_review_delta` / `_build_daily_pnl`）拆成独立辅助模块。
- `web_server/common.py` 的 `open_admin_service()` / `open_release_service()` 每次请求都会重新读取并反序列化活跃 `Release` / `Draft` 配置与股票池列表。本机个人并发下目前不是瓶颈，暂无需过早引入复杂缓存；若后续前端高频轮询导致接口延迟上升，可按 `release_id` / `(draft_id, revision)` 做简单的进程内只读缓存。

## 6. 明确暂缓 / 不建议实施的项

为避免投入高成本却换来负收益或极低收益，以下事项当前明确**不执行**：

1. **不将 `daily_bars` 重建为 `WITHOUT ROWID` 表**
   - **已有更优读路径**：`storage/bars_repo.py` 已实现按版本号失效的 Parquet Sidecar 缓存，≥50 只标的的批量读取（回测、研究、全池决策）已完全绕开 SQLite；单股查询走 `(code, trade_date)` 主键索引本身已是毫秒级。
   - **日常增量同步写放大**：普通 `rowid` 表每日收盘增量写入是顺序追加到 B-Tree 末尾；改为 `WITHOUT ROWID` 后，每日为每只股票插入新行会变成在 B-Tree 中间的随机插页，增加页分裂与 WAL 膨胀。
   - **空间收益有限**：虽然能去掉约 134 MB 的主键自动索引，但二级索引 `idx_daily_bars_date` 会因改存完整主键 `(code, trade_date)` 而变大，最终全库仅净省约 100 MB 出头，在本机磁盘环境下不值得承担大表迁移风险。
2. **不把 `VACUUM` 当作主要瘦身手段，不盲目删除 `idx_daily_bars_date`**
   - 当前库空闲页仅约 121 页（~0.5 MB），930 MB 属于真实数据与有效索引，执行 `VACUUM` 几乎无瘦身效果，反而需要排他锁和约 1 倍临时磁盘空间。
   - `idx_daily_bars_date` 被 `get_global_bar_date_range()`、`get_bars_version()` 与 `get_tail_bars_batch_df()` 实际使用，必须保留。
3. **不立即将 `QuantService` / `QuantDB` 的 Mixin 架构重构为显式组合**
   - 虽然 Mixin 门面对静态类型推断不如显式组合直观，但当前单人维护且文件边界已经较清晰，大规模改写调用方与测试的性价比过低。后续仅在某个子服务确实需要脱离 `QuantService` 独立复用时，再做局部组合化拆分。

## 7. 实施与回归验证清单

- [x] **P0-1 落地**：移除 `LedgerManager.__init__` 中的 `self.init_default_accounts()`，并在 `ensure_account()` 中增加前置只读短路。
- [x] **P0-1 验证**：跑全量 `pytest`，并补充针对只读 API 不触发 `QuantDB.transaction()` 的单元测试。
- [x] **P1-1 落地**：新增 `QuantService.list_pending_corporate_actions()`，替换 `routes_admin_ledger.py` 中的私有方法调用；为 `GET /api/front/decision` 冷启动回退加单飞锁并取消 NAV 写入；收敛 `routes_admin_research.py` 不再直接访问 `svc.db`。
- [x] **P1-2 落地**：实现带 `PRAGMA analysis_limit=400` 的 `analyze_sqlite_database()` 与 `QuantDB.analyze()`，接入大批量同步收尾与迁移收尾；实测确认 `sqlite_stat1` 生成且查询计划正常。
- [x] **P2-1 落地**：将 `cli/app.py`（3,047 行）按领域拆分为 `app.py`（72 行）+ `renderers.py` / `decision.py` / `research.py` / `watchlist.py` / `ledger.py` / `ops.py`，并通过全量 CLI 测试与 `--help` 兼容性验证。
