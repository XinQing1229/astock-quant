# AStock Quant — A股/ETF 量化决策、多模拟盘隔离与高仿真研究系统

面向个人量化交易者的本地日频量化研究与交易决策工具，覆盖 **A 股多因子宽池选股** 与 **跨市场 ETF 大类配置/动量轮动** 两条策略主线。系统支持 **多模拟盘账本管理与策略线隔离**（默认模拟盘 `paper` 初始本金 10 万元，可在 Web 后台按不同策略与风控档位自由新建并横向对比多个模拟盘），核心使用场景为：**交易日 14:30 提供可执行尾盘决策与盘口限价建议、盘后同步日线与双源对账复盘，以及 ETF 策略按需一键追平（次日开盘价自动成交）**。

> 免责声明：本系统为个人量化研究与交易纪律辅助工具，所有实际委托请务必在券商 App 中人工核对盘口、停牌/除权状态与资金后确认下单，不构成任何投资建议。

## 核心特性

- **多策略线与双引擎体系**：
  - **`alpha_static_pit`（默认，A 股宽池 PIT 多头 Alpha）**：5 大家族（趋势质量、尾部稳健、量价 Alpha、回踩控制、PIT 基本面质量）线性合成 + 非对称防御封顶（`tail_stability <= 1.0σ`），配合「指数趋势 + 市场宽度 + 波动阻尼」连续择时与 4 只跨类避险 ETF 独立路由。
  - **`alpha_ml`（ML 超额收益预测）**：基于全量注册因子库（Core / Qlib158 / WQ101 / GTJA191 / BarraCNE5 / PIT 基本面 / 结构因子）的纯多头头部加权 **LightGBM + Ridge** 带 Embargo 滚动集成模型，预测未来 10 日中性化超额收益。
  - **`etf_rotation`（ETF 轮动大类配置 `v1.6.0-aggressive`）**：由独立量化包 `src/etf_quant/` 驱动并全面桥接至主系统 Web 前后台与研究实验室——**Core 75%**（红利 `SH510880` / 标普500 `SH513500` / 黄金 `SH518880`，60 日方差倒数 + 单只 50% 上限，月频 3% 死区）与 **Satellite 25%**（中美港 6 只高弹性纯权益，80% 20 日斜率×R² + 20% 量价协同，MA30 趋势过滤，周频 Top 1 进 1 出 2，纯现金避险）彻底 0 重叠，内置 QDII IOPV 溢价双保护（新买 >3% 拦截 / 持仓 >8% 主动轮换）。详见 [docs/v1.6.0-aggressive策略说明.md](docs/v1.6.0-aggressive策略说明.md)。
- **多模拟盘与自动入账模式**：
  - 支持多模拟盘并行运行与横向对比，每个模拟盘可独立绑定策略线（`strategy_key`）、风险档位（`aggressive` / `balanced` / `defensive`）及自动入账模式：
    - `manual`：手动一键确认或微调入账；
    - `preclose_ref`：尾盘参考价自动入账；
    - `review_close`：盘后收盘价自动入账；
    - `next_open_catchup`：ETF 策略专属**按需一键追平**，自动按历史已完成交易日顺序以真实开盘价 ± 滑点补跑并记录每日净值快照。
- **每日双时段工作流**：工作日 14:30 执行尾盘实时确认（盘中实时快照拼 K + 静态分资产 U 型量能折算 + L1 盘口限价建议与券商条件单导出）；15:35 盘后自动同步日线并执行双源对账，生成盘后复盘报告（含持仓 PnL 拆解、昨日信号 Delta 对比及次日观察价/止损警戒价）。
- **标的池解耦与事前事件排雷**：支持 `csi800_liq1000` 等指数预设扩容、31 类申万一级行业标准化、打分前动态流动性与可交易过滤（`valid_mask`）、季度基本面排雷，以及大额限售股解禁（默认前瞻 15 交易日、流通股占比 >5% 拦截）与业绩预告（同比预减 >=50% 或首亏/续亏提示）风险监控。
- **多源行情与严格数据治理**：历史行情支持 **HiThink（同花顺扶摇 `hithink`，可选配置 `HITHINK_FINANCE_API_KEY` 与本地 Parquet 缓存）→ 腾讯 HTTP → AKShare 东财 → BaoStock**，实时盘口支持 **腾讯 → 新浪 → HiThink**；SQLite 同时缓存不复权真实价与标准乘法后复权连续价；内置双源对账与隔离（`data_quarantine`）、`data audit --strict` 质量门禁、PIT 成分快照（`universe_snapshots`）与 PIT 状态/涨跌停规则（`security_status_history` / `limit_rules`）。
- **多层次风控与共享执行内核**：覆盖积极/均衡/防守三档参数、单标的/行业/风格桶/高相关簇上限、对称钳位硬止损（比例或 ATR）、盈利移动止盈、可选时间止损、浮亏禁补仓、事前风控网关（ST/次新/流动性/ETF 溢价率/单笔 ADV 占比/止损冷却）、T+1/跌停校验、100 股向下取整、排名防抖与调仓死区、单日换手上限、波动率目标主动减仓、账户级回撤滞回熔断与份额法出入金净值（`unit_nav`）。
- **高仿真回测与机构级评估套件**：严格零未来函数，默认 **`next_open` / `next_vwap`** 撮合（可选 `--intraday-stop` 盘中止损路径近似），实盘与回测共享成交内核 `apply_fill()`、纯函数风控 `risk_rules.py` 与面板构建器 `PanelBuilder`；内置三层归因（`backtest-layered`）、L3 鲁棒性与参数高原（`backtest-l3`）、Walk-Forward 样本外验证、5/10/20 日因子实验室（`factor-lab`）、CSCV/PBO 过拟合概率评估（`eval-pbo`）、平方根冲击成本与资金容量估算（`eval-capacity`）、多策略协同与边际 Alpha 分析（`eval-portfolio`）及 L5 模拟盘浸泡研究证据包（`release-l5`）。

## 系统架构

系统采用**单机模块化分层架构**，包含主量化决策与治理平台 `astock_quant` 以及独立轻量 ETF 轮动策略包 `etf_quant`（通过 `etf_rotation` 插件与适配层双向集成）。主平台以 `QuantService` 作为统一应用门面协调 CLI、定时工作流与 Web 前后台，并让决策流与离线回测流共享核心风控与成交逻辑。

```text
1. 表现与交互层 (Presentation)
   CLI: astock (astock_quant/cli/) & etf-quant (etf_quant/cli.py)
   Web: FastAPI + 独立异步 Worker (web_server/) + React 19 / TS 前端 (frontend/)
   定时: macOS launchd (scripts/launchd/)
         ↓
2. 应用编排层 (Application Facade)
   QuantService (service.py) & 领域服务 (services/: decision/market/ledger/research/diagnostics/review/ops)
   ETF 适配、研究与追平引擎 (services/etf_rotation_adapter.py, etf_research_adapter.py, etf_catchup_runner.py, etf_execution_helpers.py)
   每日调度器 (scheduler/daily_runner.py) — 跨进程 flock 锁、交易日门禁与同日幂等状态机
         ↓
3. 数据层 (data/)       4. 策略与研究 (strategy/, research/, etf_quant/)   5. 组合与仿真 (portfolio/, backtest/)
   · 多源采集/双源对账     · PanelBuilder / AlphaEngine / bootstrap        · 共享成交内核 apply_fill / 多模拟盘账本
   · 标准乘法复权双轨      · alpha_static_pit / alpha_ml / etf_rotation    · 仓位分配 / 相关性折扣 / 回撤滞回熔断
   · 质量门禁与PIT快照     · 因子实验室 / L3 / PBO / 容量 / 多策略评估       · 逐日零未来函数引擎 (next_open/next_vwap)
         ↓
6. 基础设施与持久化层 (Infrastructure & Storage)
   storage/db.py + *_repo.py & releases.py & migrations.py & maintenance.py | jobs/ (独立 ops.db 异步队列)
   config.py (基础设施配置 vs SQLite 发布控制面分离) | core/ (日志/时间/统计/限价) | notify/webhook.py
```

### 核心模块职责

| 层级 | 包 / 文件 | 核心职责 |
| :--- | :--- | :--- |
| **表现与交互层** | `src/astock_quant/cli/` | Typer + Rich 主命令行入口（`astock`，支持 `-v/--verbose`），拆分为 `app`/`decision`/`ledger`/`watchlist`/`research`/`ops`/`renderers` |
| | `src/etf_quant/cli.py` | 独立 ETF 策略命令行入口（`etf-quant`），覆盖回测、Stage 0 对照、消融实验、实盘信号与独立 JSON 模拟盘账本 |
| | `src/astock_quant/web_server/` + `frontend/` | FastAPI 后端（API + 独立异步 Worker 双子进程托管）与 React 19 + TypeScript + Lightweight Charts + ECharts 前后台（`/front` 决策前台、`/admin` 发布治理与研究后台） |
| **应用编排层** | `src/astock_quant/service.py` / `services/` | `QuantService` 统一应用门面，编排决策、行情、账本、研究、诊断、复盘、运维及 `etf_rotation_adapter` / `etf_research_adapter` / `etf_catchup_runner` / `etf_execution_helpers` 领域服务 |
| | `src/astock_quant/scheduler/daily_runner.py` | 每日自动化工作流编排；提供 `fcntl.flock` 跨进程防重锁、交易日历门禁、`preclose`/`review` 状态机与 Webhook 推送 |
| **数据层** | `src/astock_quant/data/` | 多源行情适配器（HiThink / 腾讯 / AKShare / 新浪 / BaoStock）、双轨乘法复权、双源对账隔离、质量门禁、PIT 成分与财报面板、事件排雷及公司行为 |
| **策略与研究层** | `src/astock_quant/strategy/` | 因果指标、`PanelBuilder`、`DecisionPipeline`、显式 `bootstrap_strategies()`、`alpha_static_pit` / `alpha_ml` / `etf_rotation` 模型、因子注册库与纯函数风控 (`risk_rules.py`) |
| | `src/astock_quant/research/` | 因子实验室 (`factor_lab.py`)、Walk-Forward/PBO/容量/多策略评估 (`validation.py` / `evaluation.py`)、L5 证据包 (`evidence_pack.py`) 与实验追踪 (`experiments.py`) |
| | `src/etf_quant/` | 独立只读 `quant.db` 的 ETF 双引擎策略包（`config`/`data`/`indicators`/`engines`/`backtest`/`experiments`/`signal`/`paper`） |
| **组合与仿真层** | `src/astock_quant/portfolio/` & `backtest/` | 共享成交内核 (`fill_kernel.py`)、多模拟盘账本 (`ledger.py`)、仓位分配 (`allocator.py`)、组合风控 (`risk_model.py`)、费率与条件单，以及 `next_open`/`next_vwap` 逐日回测引擎 |
| **基础设施层** | `src/astock_quant/storage/` & `jobs/` & `core/` | `QuantDB` 与分领域仓储 (`*_repo.py` / `releases.py`)、原子迁移与运维、独立 `ops.db` 异步任务队列与 Worker、公共时间/日志/DSR 统计/限价工具 |

### 目录结构

```text
.
├── config/
│   ├── default.yaml                  # 主系统默认策略、三档风控、费率、数据源与默认自选池配置
│   └── etf_strategy.yaml             # ETF 轮动与大类资产配置独立策略冻结配置 (v1.6.0-aggressive)
├── data/
│   ├── quant.db                      # 本地 SQLite 主库（双轨行情、PIT 快照、多模拟盘账本、发布与实验记录）
│   ├── etf_paper_ledger.json         # etf-quant 独立 CLI 模拟盘账本（使用 etf-quant paper 时生成）
│   ├── backups/                      # 在线热备快照目录（默认滚动保留 7 份）
│   ├── cache/                        # 本地缓存（如 HiThink Market Dumps Parquet 缓存）
│   └── logs/                         # 轮转运行日志 (astock.log) 与 launchd 调度日志
├── docs/
│   └── v1.6.0-aggressive策略说明.md   # ETF 双引擎 0 重叠轮动策略原理、回测绩效、门禁与集成说明
├── frontend/                         # React 19 + TypeScript + Vite Web 前后台应用
├── scripts/
│   ├── export_openapi.py             # 导出 FastAPI OpenAPI 规范供前端生成强类型 API 定义
│   ├── fix_pit_announce_dates.py     # PIT 财报公告日修正维护脚本
│   └── launchd/                      # macOS launchd 14:30/15:35 定时模板、一键安装脚本与说明
├── src/
│   ├── astock_quant/                 # 主量化决策、多模拟盘与发布治理平台源码
│   └── etf_quant/                    # 独立 ETF 轮动与大类资产配置策略包源码
├── tests/                            # 后端自动化回归、因果性、PIT 与策略隔离测试集
└── pyproject.toml                    # 项目元数据、依赖与 CLI 入口定义（Python 3.12）
```

## 快速上手

> 环境要求：Python `>=3.12,<3.13`、[`uv`](https://docs.astral.sh/uv/)；如需开发或构建前端，另需 Node.js 20+。

```bash
# 1. 安装 Python 依赖（uv 自动管理 Python 3.12 虚拟环境）
uv sync

# 2. 初始化本地数据库、默认模拟盘账本 (paper, 10万)、默认自选池与初始生产发布 v1
uv run astock init

# 3. （可选）扩容为宽底层纯 A 股研究池 + 4 只跨类避险 ETF，并运行季度基本面排雷与事件同步
uv run astock watchlist sync-universe --preset csi800_liq1000
uv run astock watchlist screen-fundamentals
uv run astock watchlist sync-events

# 4. 同步历史日线行情并运行严格数据体检
uv run astock sync
uv run astock data audit --strict

# 5. 盘后复盘（查看评分与明日临界观察价）
uv run astock review --account paper

# 6. 工作日 14:30 尾盘实时确认（输出精确到 100 股的买卖指令；--dual 可一次生成全部活跃模拟盘决策）
uv run astock preclose --account paper
# 下单后一键确认或微调入账
uv run astock trade confirm --account paper

# 7. 运行高仿真回测、分层归因、Walk-Forward 样本外验证与因子实验室
uv run astock backtest --start 2024-01-16 --capital 100000 --scoring-mode alpha_static_pit
uv run astock backtest-layered --pit
uv run astock walk-forward --start 2024-01-16 --scoring-mode alpha_static_pit --pit --save-exp
uv run astock factor-lab --scoring-mode alpha_static_pit

# 8. 运行独立 ETF 轮动策略 (v1.6.0-aggressive) 回测与实盘信号
uv run etf-quant backtest --stress
uv run etf-quant signal

# 9. 启动本地 Web API 与异步 Worker（终端一，默认端口 8000）
uv run astock ui

# 10. 前端热更新开发（终端二；首次运行需 npm install）
cd frontend
npm install
npm run dev
# 浏览器访问 http://127.0.0.1:5173/front
```

## 常用命令行

### 主平台命令行 (`astock`)

- **日常决策与自动化调度**：
  - `uv run astock init [--no-seed]`：初始化 SQLite 数据库、默认模拟盘账本、默认自选池与初始发布版本
  - `uv run astock sync [--force-full] [--provider tencent|akshare|baostock]`：同步基准、自选池及当前持仓的历史日线
  - `uv run astock review --account paper [--auto-sync] [--notify] [--save-md out.md]`：生成盘后复盘与明日观察/止损位
  - `uv run astock preclose --account paper [--dual] [--notify] [--save-md out.md]`：14:30 尾盘实时确认；`--dual` 单次拉取实时行情并同时生成**全部活跃模拟盘**决策
  - `uv run astock daily --slot preclose|review [--account a1,a2] [--no-notify] [--force]`：执行完整定时工作流（交易日门禁、跨进程锁、同步与 Webhook 推送；留空 `--account` 针对全部活跃模拟盘）
  - `uv run astock conditional-orders --account paper [--export out.csv] [--md-export out.md]`：查看并导出硬止损 / 移动止盈 / 观察买单券商条件单
  - `uv run astock ui [--host 127.0.0.1] [--port 8000]`：启动 FastAPI + 独立异步 Worker 双子进程托管服务
  - `uv run astock --verbose <子命令>`：开启 `DEBUG` 级详细日志（也支持 `ASTOCK_LOG_LEVEL`）
- **标的池与元数据 (`watchlist`)**：
  - `uv run astock watchlist list` / `add <代码> [--no-regime]` / `remove <代码>`：管理自选池（跨类避险 ETF 可加 `--no-regime` 关闭大盘过滤）
  - `uv run astock watchlist sync-universe --preset csi800_liq1000`：按指数预设扩容标的池并同步行业/市值元数据
  - `uv run astock watchlist decouple-etfs` / `enrich-meta` / `screen-fundamentals` / `sync-events`：ETF 池解耦、申万一级行业补全、季度基本面排雷与限售解禁/业绩预告事件同步
  - `uv run astock watchlist backfill-snapshots --start 2020-01-01 --preset csi800` / `backfill-pit-proxy --target csi800_liq1000`：补录历史 PIT 成分快照与宽池代理快照
  - `uv run astock watchlist sync-etf-ca`：同步避险 ETF 官方分红/折算公司行为记录
- **多模拟盘账本与成交 (`account` / `trade`)**：
  - `uv run astock account status --account paper`：查看账本资金、单位净值（`unit_nav`）、费率与持仓
  - `uv run astock account import-pos --account paper --code 510300 --shares 10000 --cost 4.00 --cash 60000`：导入已有持仓与现金
  - `uv run astock account adjust-cash --account paper --cash 100000` / `account cashflow --account paper --amount 50000`：校准现金或按份额法登记出入金流水
  - `uv run astock account slippage --account paper` / `account import-csv --account paper <交割单.csv>`：查看执行缺口或预演导入券商交割单
  - `uv run astock account corporate-action` / `account apply-ca` / `account reset`：持仓分红送转校准、待处理除权同步与账本重置
  - `uv run astock trade confirm --account paper [--all | --skip-all]`：极简确认当日建议单并自动入账
  - `uv run astock trade record --account paper --side BUY --code 510300 --shares 5000 --price 4.10` / `trade list --account paper`：手动录入或查询历史成交流水
- **回测、研究与 L0–L5 评估门禁**：
  - `uv run astock backtest --scoring-mode alpha_static_pit|alpha_ml|compare [--fill next_open|next_vwap] [--compare-fills] [--intraday-stop/--no-intraday-stop] [--sensitivity] [--pit/--no-pit] [--save-exp]`：高仿真回测与撮合对比
  - `uv run astock backtest-layered --pit`：分解 `L1_SIGNAL → L2_RISK_OVERLAY → L3_EXECUTION_NET` 三层归因与风控净增值
  - `uv run astock backtest-l3 [--fill next_open|next_vwap] [--strict-l3] [--draft]`：L3 鲁棒性审计（4 变体撮合、滑点压力曲线、3×2 参数高原与极端压力切片）
  - `uv run astock walk-forward --mode expanding|rolling --pit --save-exp`：滚动/扩展样本外验证并写入实验台
  - `uv run astock factor-lab --scoring-mode alpha_static_pit [--zoo]`：因子 RankIC/ICIR、相关性与分层检验（`--zoo` 扫描经典因子储备库）
  - `uv run astock experiments [--limit 20]`：查看按 `dataset_hash` 隔离的实验记录与 DSR（Deflated Sharpe Ratio）
  - `uv run astock eval-pbo [--splits 8] [--strict]`：CSCV / PBO 回测过拟合概率评估
  - `uv run astock eval-capacity [--impact-coeff 0.5] [--adv-limit 0.10]`：平方根冲击成本与策略资金容量上限估算
  - `uv run astock eval-portfolio [--strategies alpha_static_pit,alpha_ml]`：多策略相关性、尾部压力相关性与边际 Alpha 分析
  - `uv run astock release-l5 [--draft/--active] [--account paper] [--min-soak-days 20] [--export-json out.json] [--strict-l5]`：生成只读 L5 研究证据包并执行模拟盘浸泡发布门禁
- **数据治理与运维 (`data` / `ops`)**：
  - `uv run astock data audit --strict` / `data health`：严格数据质量巡检与数据库健康体检
  - `uv run astock data backup` / `data restore <备份路径>`：SQLite 在线热备与原子恢复
  - `uv run astock data prune` / `data vacuum`：清理过期缓存/快照与 WAL 压缩
  - `uv run astock data backfill [--fetch-provider]` / `data export` / `data snapshot --dir data/snapshots [--asof YYYY-MM-DD]`：元数据回填、Parquet 导出与带 `dataset_hash` 的可复现快照导出
  - `uv run astock ops premarket-check` / `ops unfilled-reminder`：盘前数据与交易日历自检、未确认建议单提醒（异常时 fail-closed）

### 独立 ETF 策略命令行 (`etf-quant`)

`etf-quant` 直接以只读模式读取 `data/quant.db`，专注于 `v1.6.0-aggressive` 策略的独立回测、受控消融实验、实盘信号与独立 JSON 模拟盘：

- `uv run etf-quant backtest [--stress/--no-stress] [--splice] [--pool P3_cross_equity]`：运行完整回测与 10bps 悲观滑点 8 项上线门禁检查
- `uv run etf-quant stage0`：运行 Stage 0 三基线对照（Core / Satellite / Combined）
- `uv run etf-quant experiment --id E-06|P0 [--stress]`：运行受控消融实验（`E-01` ~ `E-12` 或 `P0` 批跑）
- `uv run etf-quant signal [--positions '{"SH510880": 4000}'] [--cash 100000]`：生成最新交易日目标权重与 100 份整手调仓清单
- `uv run etf-quant paper init|plan|fill|status`：管理独立 JSON 模拟盘账本（默认 `data/etf_paper_ledger.json`，含除权入账与滑点偏差追踪）

## Web 前后台（FastAPI + React）

通过 `uv run astock ui [--host 127.0.0.1] [--port 8000]` 启动双子进程托管器（API + 独立异步 Worker），默认 API 地址为 `http://127.0.0.1:8000`。开发前端时，在另一终端运行 `cd frontend && npm run dev` 并访问 `http://127.0.0.1:5173/front`（Vite 自动代理 `/api` 并启用热更新；修改 Python 后端代码需重启 `uv run astock ui`）。如需静态部署，先运行 `cd frontend && npm run build`，再启动 `uv run astock ui` 并访问 `http://127.0.0.1:8000/front`。

系统采用**前后台彻底分离 + 多策略显式发布治理**架构：

- **极简决策前台（`/front`、`/front/review`、`/front/lookup`）**：面向已发布生产版本（Release），支持在顶部自由切换多个模拟盘账本（各自绑定独立策略线、风控档位与自动入账模式），提供 14:30 异步盘口刷新与 SSE 进度追踪、ETF 模拟盘强制调仓与一键追平自动成交摘要、按策略自适应的持仓/订单风控与引擎溢价列展示、先卖后买一键确认、盘后盈亏归因与标的/ETF 搜索诊断。
- **发布治理与草稿中心（`/admin/releases` & `/admin/universe`）**：支持按策略线（`alpha_static_pit` / `alpha_ml` / `etf_rotation`）管理独立草稿与激活发布，提供含 `etf_rotation` 专属分组的 Schema 驱动表单、结构化 Diff、L5 证据包核验、一键发布/回滚、非活跃策略线安全删除审计流水与草稿股票池管理。
- **数据运维与多模拟盘管理（`/admin/ops` & `/admin/ledger`）**：SQLite 健康体检、数据质量巡检、热备/恢复、异步作业队列监控；以及多模拟盘创建/编辑/删除、多账本绩效横向对比表、持仓导入/手工交易/出入金/费率配置与待处理除权同步。
- **个股诊断与研究实验室（`/admin/diagnostics` & `/admin/studio`）**：TradingView Lightweight Charts 日 K 线与 ECharts MACD/RSI 联动诊断，以及异步回测、撮合执行差距对照、参数敏感性、因子实验室、Walk-Forward 样本外验证与按 `dataset_hash` 分组的 DSR 实验追踪台；`etf_rotation` 已原生接入双引擎回测（8 项门禁 + 10bps 压测 + 指数拼接）、4 变体执行压测对照、配比/上限/E-01~E-12 一键扫描及 Walk-Forward 验证。

## 策略目标指标与五层评估门禁（L0–L5）

在研究实验室（`/admin/studio` 或对应 CLI 命令）迭代策略草稿并准备发布至生产版本前，按以下 **L0–L5 五层递进门禁** 检验（前置层未过即阻断发布）：

1. **L0 数据可信与头部多头 Alpha（`data audit --strict` → `factor-lab`）**：先确保 PIT、复权与数据质量零 `ERROR`，再检验 5D/10D/20D RankIC、`ICIR_NW` 与头部多头组扣费净超额。
2. **L1–L2 三层归因与风控净增值（`backtest-layered --pit`）**：分解 `L1_SIGNAL → L2_RISK_OVERLAY → L3_EXECUTION_NET`，核验风控层对 Sharpe/Calmar 的净增值。
3. **L3 撮合鲁棒性、成本压力与参数高原（`backtest-l3 --strict-l3`）**：核对 `next_open`/`next_vwap` 撮合与盘中止损路径、滑点压力曲线、3×2 参数高原、极端压力切片与风格暴露。
4. **L4 样本外稳定性与过拟合检验（`walk-forward --pit --save-exp` + `eval-pbo` + `eval-capacity`）**：验证跨周期 Walk-Forward 胜率、DSR、CSCV/PBO 回测过拟合概率及资金容量边界。
5. **L5 模拟盘浸泡与只读证据包（`release-l5 --strict-l5` + `/admin/releases`）**：核验模拟盘浸泡交易日数（默认 ≥ 20 天）、执行滑点偏差、人工跳过率与配置/实验哈希一致性后再发布。

> 独立 ETF 轮动策略 `v1.6.0-aggressive` 另有专门的 8 项上线门禁与 2016–2026 实证基准，详见 [docs/v1.6.0-aggressive策略说明.md](docs/v1.6.0-aggressive策略说明.md)。

## 配置与环境变量

系统严格区分**基础设施配置**与**策略控制面**：

- **Web 与发布治理模式**：仅从 `config/default.yaml` 与基础设施环境变量加载数据库、日志、行情源和 Webhook 参数；策略参数、风控档位与股票池统一由 SQLite 中的生产发布（Release）或草稿（Draft）控制，避免本地 YAML/环境变量静默漂移覆盖生产策略。
- **本地配置文件**：主系统默认配置位于 [config/default.yaml](config/default.yaml)（默认从 `2015-01-01` 同步历史行情，启用限售解禁与业绩预告风险规则），独立 ETF 策略冻结配置位于 [config/etf_strategy.yaml](config/etf_strategy.yaml)。

常用环境变量（可置于本地 `.env` 或系统环境）：

- `HITHINK_FINANCE_API_KEY`：可选，配置后启用同花顺扶摇（HiThink）历史行情首选源及 `data/cache/hithink` 本地 Parquet 缓存；未配置时自动跳过并回退免费多源
- `ASTOCK_NOTIFY_WEBHOOK_URL` / `ASTOCK_NOTIFY_PROVIDER` / `ASTOCK_NOTIFY_ENABLED`：覆盖 Webhook 推送地址、服务商（`feishu` / `wecom` / `generic`）与开关
- `ASTOCK_DB_PATH`：覆盖 SQLite 数据库路径（默认 `data/quant.db`）
- `ASTOCK_LOG_LEVEL`：设置日志级别（如 `DEBUG` / `INFO` / `WARNING`）
- `ASTOCK_ACTIVE_PROFILE` / `ASTOCK_SCORING_MODE` / `ASTOCK_CFG__<SECTION>__<KEY>`：仅用于非发布模式脚本覆盖风险档位、模型或嵌套配置（生产发布模式下会被安全隔离）

### 股票池治理与财报季维护 SOP

- **双处流动性门槛分工**：`universe.min_avg_daily_amount`（`5,000 万` RMB）是宽池打分前的绝对流动性底线，用于在熊市缩量期过滤微盘尾部；`strategy.min_avg_daily_amount`（`3,000 万` RMB）是策略层单标事前风控兜底，避免小池测试与宽池治理耦合。
- **财报季排雷维护节律**：每年 **5 月初（年报/一季报）、9 月初（中报）、11 月初（三季报）** 固定执行：
  `uv run astock watchlist screen-fundamentals && uv run astock watchlist sync-events`
- **手工加股纪律**：原则上不向规则化宽池（`csi800_liq1000`）手工加股；确需临时观察时，必须在 `watchlist.notes` 中标注 `manual:<reason>`，以便回测审计与定期清理。

## macOS 定时自动化

项目提供 `launchd` 定时任务模板与一键管理脚本（工作日 **14:30** 执行 `preclose`、**15:35** 执行 `review`，默认覆盖全部活跃模拟盘），自动注入 `TZ=Asia/Shanghai` 并通过 `astock daily` 的跨进程文件锁与同日状态机防止重复推送或节假日误触发：

```bash
# 预检模板渲染与 plist 语法校验
bash scripts/launchd/install.sh --dry-run

# 安装并加载到 ~/Library/LaunchAgents/
bash scripts/launchd/install.sh

# 卸载任务
bash scripts/launchd/install.sh --uninstall
```

日志输出至 `data/logs/launchd_preclose.{out,err}.log`、`data/logs/launchd_review.{out,err}.log` 与应用轮转日志 `data/logs/astock.log`，详见 [scripts/launchd/README.md](scripts/launchd/README.md)。

## 开发与自动化测试

```bash
# 后端全套自动化回归、因果性、PIT 与策略隔离测试
uv run pytest --basetemp=.pytest_tmp -q

# 单独运行 ETF 策略、研究集成与自动追平测试
uv run pytest tests/test_etf_quant.py tests/test_etf_catchup_runner.py tests/test_etf_research_integration.py -v

# 前端类型检查、代码规范与单元测试
cd frontend
npm run typecheck
npm run lint
npm run test

# 后端 Schema 变更后同步 OpenAPI 与前端 TypeScript 类型定义
npm run sync:types
```

更多关于 ETF 双引擎策略的原理、绩效与实盘约束，请参阅 [docs/v1.6.0-aggressive策略说明.md](docs/v1.6.0-aggressive策略说明.md)。
