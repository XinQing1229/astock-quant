# 系统架构地图 (`docs/architecture.md`)

本文档面向开发者与 AI Agent，固化仓库的模块边界、数据流与存储划分。策略细节见 `docs/v1.7.0-aggressive策略说明.md`，CLI 使用说明见 `README.md`。

## 1. 顶层包边界

```text
frontend/ (React 19 + TS + Vite)
   │ HTTP / SSE (契约由 frontend/openapi.json + src/api/types.ts 锁定)
   ▼
src/astock_quant/web_server/  &  src/astock_quant/cli/  &  scheduler/
   │
   ▼
src/astock_quant/service.py (QuantService 门面) & services/ (领域服务 + ETF 适配层)
   ├──▶ src/astock_quant/data/       (行情采集、复权、双源对账、PIT)
   ├──▶ src/astock_quant/strategy/   (指标、打分、alpha_static_pit / alpha_ml / etf_rotation)
   ├──▶ src/astock_quant/research/   (因子实验室、Walk-Forward、PBO、容量评估)
   ├──▶ src/astock_quant/portfolio/  (共享成交内核 apply_fill、多模拟盘账本、风控分配)
   ├──▶ src/astock_quant/backtest/   (零未来函数逐日回测引擎 next_open / next_vwap)
   └──▶ src/etf_quant/               (独立双引擎 ETF 轮动包，仅可依赖 astock_quant.core.*)
          │
          ▼
src/astock_quant/storage/ (quant.db)  |  src/astock_quant/jobs/ (ops.db 异步队列)
```

## 2. `src/astock_quant/` 13 个子模块职责

| 子模块 | 职责 |
| :--- | :--- |
| `web_server/` | FastAPI 路由（`/api/front/*`、`/api/admin/*`）、SSE 推送、OpenAPI 导出与 API+Worker 双进程托管 (`supervisor.py`) |
| `cli/` | Typer + Rich 主命令行 (`astock`)，按 `decision` / `ledger` / `watchlist` / `research` / `ops` 拆分 |
| `scheduler/` | 每日定时调度 (`daily_runner.py`)，负责 `flock` 跨进程锁、交易日历门禁与 14:30/15:35 状态机 |
| `services/` | 领域编排服务（决策、行情、账本、研究、诊断、复盘、运维）以及 ETF 适配/研究/追平服务 (`etf_*`) |
| `data/` | 多源行情适配（HiThink / 腾讯 / AKShare / 新浪 / BaoStock）、双轨乘法复权、数据质量门禁、PIT 成分与财报、解禁/业绩排雷 |
| `strategy/` | 因子注册表、因果指标、`PanelBuilder`、策略插件引导 (`bootstrap_strategies`)、纯函数风控 (`risk_rules.py`) |
| `research/` | 因子实验室 (`factor_lab.py`)、参数高原/L3/PBO/容量/多策略评估、实验追踪与 L5 模拟盘证据包 |
| `portfolio/` | 实盘与回测共享成交内核 (`fill_kernel.py`)、多模拟盘账本 (`ledger.py`)、仓位分配 (`allocator.py`)、费率与条件单 |
| `backtest/` | 逐日零未来函数回测引擎 (`next_open` / `next_vwap`)、矩阵预准备与撮合对比研究 |
| `storage/` | `QuantDB` 与分领域仓储 (`bars_repo`、`ledger_repo`、`releases`、`ops_repo`)、迁移与在线热备 |
| `jobs/` | 基于独立 `ops.db` 的异步任务队列、处理器与 Worker 进程 |
| `core/` | 纯公共基础设施（日志、时间、Decimal 金额、涨跌停价、DSR 统计、查询语义、进程工具） |
| `notify/` | Webhook 通知推送 |

## 3. 核心业务数据流

1. **14:30 尾盘决策流**：实时快照拼 K → 策略打分与风控过滤 → 共享成交/仓位分配 → 输出精确到 100 股的可执行委托 → 前台确认或自动入账至模拟盘账本。
2. **15:35 盘后复盘流**：多源同步日线与双源对账 → 写入 `quant.db` → 计算持仓当日 PnL 与次日止损/观察价。
3. **ETF 追平流 (`next_open_catchup`)**：`services/etf_catchup_runner.py` 调用独立 `etf_quant` 引擎，按历史已完成交易日顺序以次日开盘价 + 滑点补跑模拟盘并落盘净值快照。
4. **发布治理流**：后台在 SQLite `ReleaseRepository` 编辑草稿 → 乐观锁防并发覆盖（409 冲突保护）→ 发布新版本绑定模拟盘（严禁写 `config/user.yaml`）。

## 4. 存储隔离

- **`data/quant.db`**：行情双轨日线、PIT 快照、多模拟盘账本、策略发布与研究实验主库。
- **`data/ops.db`**：异步任务队列、运行状态与运维记录，与主业务库物理分离以避免长研究任务锁写阻塞前台。
- **测试隔离**：所有 `pytest` 用例与全栈 E2E (`frontend/e2e/start_fullstack_server.py`) 一律使用临时目录数据库，禁止读写生产 `data/*.db*`。
