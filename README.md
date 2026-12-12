# AStock Quant — A股自选股/ETF 量化决策与双账本管理系统

面向个人 A 股交易者的本地日频量化决策工具，核心使用场景为：**交易日 14:30 提供可执行尾盘交易指南，盘后提供交易复盘**。系统支持 **模拟盘（默认 20 万，对齐同花顺模拟盘）** 与 **实盘（默认 10 万）** 双账本管理；既可用于轻量个人自选池，也支持「宽底层纯 A 股研究池（`csi800_liq1000` 预设 ~1,800 只 + 打分前动态过滤）与 4 只独立跨类避险 ETF 解耦、集中持有 Top 5–8 只」模式，并提供 **可插拔多因子 Alpha 引擎（默认 `alpha_static_pit`，也支持 `alpha_static` / `alpha_icir` / `alpha_ml`）**、**因子研究实验室** 与 **A 股高仿真回测**。

> 免责声明：本系统为个人量化研究与交易纪律辅助工具，所有实盘委托请务必在券商 App 中人工核对盘口、停牌/除权状态与资金后确认下单，不构成任何投资建议。

## 核心特性

- **每日双时段工作流**：工作日 14:30 执行尾盘实时确认（盘中实时快照拼 K + 静态分资产 U 型量能折算 + L1 盘口限价建议与券商条件单导出）；15:35 盘后自动同步日线并执行双源对账，生成盘后复盘报告（含当日持仓 PnL 拆解、昨日信号 Delta 对比及次日观察价/止损警戒价）。实盘前台决策会合并当前账本持仓和资金，并为缺少止损参考价的持仓尝试补算。
- **标的池解耦与基本面排雷**：支持 `csi800_liq1000` 等指数预设扩容、31 类申万一级行业标准化、打分前动态流动性与可交易过滤（`valid_mask`）以及季度财务排雷；4 只跨类避险 ETF（国债 `SH511010` / 黄金 `SH518880` / 标普500 `SH513500` / 纳指 `SH513100`）独立关闭 A 股大盘环境过滤。
- **双轨行情与严格数据治理**：免费多源拉取（腾讯 HTTP / AKShare 东财 / 新浪 / BaoStock 兜底，支持源粘性、限流冷却与指数退避抖动重试）；SQLite 同时缓存不复权真实价与标准乘法后复权连续价；内置双源对账与隔离（`data_quarantine`）、`data audit --strict` 质量门禁、PIT 成分快照（`universe_snapshots`）与 PIT 状态/涨跌停规则（`security_status_history` / `limit_rules`）。
- **可插拔 Alpha 引擎（0~100 校准分）**：涵盖趋势效率 / 尾部稳健 / 量价背离 / 回踩控制 4 大先验家族、29 个经典因子储备（Core / Qlib158 / WQ101 / GTJA191 / BarraCNE5），以及 PIT 基本面质量和结构类研究因子；因子是否参与评分由模型与发布配置控制。默认使用 `alpha_static_pit`（含 PIT 基本面与真实市值中性化），另支持 `alpha_static`、`alpha_icir`（滚动 IC-IR 动态加权）、`alpha_ml`（LightGBM + Ridge 带 Embargo 滚动训练）及自定义插件，并配合「指数趋势 + 市场宽度 + 波动阻尼」连续择时。
- **多层次风控与双账本执行**：提供积极/均衡/防守三档配置，涵盖单标的/行业/风格桶上限、对称钳位硬止损（比例或 ATR）、盈利移动止盈、可选时间止损、浮亏禁补仓、事前风控网关（ST/次新/流动性/ETF 溢价率/单笔 ADV 占比/止损冷却）、T+1/跌停校验、100 股向下取整、排名防抖（Top-K / 分位数）与调仓死区、单日换手上限、波动率目标主动减仓、高相关软折扣与高相关簇上限、账户级回撤滞回熔断；支持份额法出入金净值（`unit_nav`）与 14:30 建议单一键确认入账。
- **A 股高仿真回测与样本外验证**：严格零未来函数，实盘与回测共享成交内核 `apply_fill()`、纯函数个股风控 `risk_rules.py` 与截面面板构建器 `PanelBuilder`；支持 PIT 历史快照、`close`（显式标注尾盘执行偏差）vs `next_open` 撮合对比、涨跌停/停牌/T+1/除权除息/差异化滑点与真实费率、含 DSR 的参数敏感性分析、5/10/20 日 RankIC/ICIR 因子实验室、Walk-Forward 样本外验证及按 `dataset_hash` 隔离的实验追踪。

## 系统架构

系统采用**单机模块化分层架构**，以 `QuantService` 作为统一应用门面协调 CLI、定时工作流与 Web 看板（看板不直接调用私有方法或策略内部实现），并让实盘决策流与离线回测流共享同一套指标、打分、风控、成交内核与仓位分配核心逻辑。

```text
1. 表现与交互层 (Presentation)
   CLI (cli/app.py) | FastAPI + React Web 前后台 (web_server/ + frontend/) | macOS launchd (scripts/launchd/)
         ↓
2. 应用编排层 (Application Facade)
   QuantService (service.py) — 状态指纹缓存、双账本上下文复用、原子写事务与运维协调
   每日调度器 (scheduler/daily_runner.py) — 跨进程 flock 锁、交易日门禁与同日幂等状态机
         ↓
3. 数据层 (data/)       4. 策略与研究 (strategy/, research/)   5. 组合与风控 (portfolio/)   6. 离线仿真 (backtest/)
   · 多源采集/双源对账     · 因果指标/PanelBuilder/矩阵缓存       · 共享成交内核 apply_fill     · 逐日零未来函数引擎
   · 标准乘法复权双轨      · alpha_static / icir / ml           · 仓位分配/波动率主动减仓     · 涨跌停/停牌/T+1/除权
   · 质量门禁与PIT快照     · DecisionPipeline / execution       · 相关性折扣/回撤滞回熔断     · 全收益基准差与DSR评估
         ↓
7. 基础设施与持久化层 (Infrastructure & Storage)
   storage/db.py + *_repo.py & migrations.py & maintenance.py | config.py (YAML + ASTOCK_* 环境变量)
   core/ (轮转日志、Asia/Shanghai 时间、通用工具、DSR 与限价计算) | notify/webhook.py (重试+截断)
```

### 核心数据流

1. **决策生成流（盘后复盘 / 14:30 尾盘确认）**：
   `行情数据 (SQLite + 尾盘实时快照)` → `事前数据就绪门禁 (audit / pretrade)` → `市场环境与截面打分 (PanelBuilder / AlphaEngine)` → `纯函数个股风控 (risk_rules)` → `组合分配与风控约束 (allocator / risk_model)` → `OrderPlan + 条件单 / 决策缓存 / Webhook 推送` → `人工券商下单后一键确认或录入成交 (apply_fill / ledger)`
2. **离线回测流（研投复用核心逻辑）**：
   `历史双轨日线与 PIT 快照切片 (严格截止 t 日)` → `回撤熔断与连续择时 (risk_model / regime)` → `截面因子与打分 (PanelBuilder / AlphaEngine)` → `相关性折扣与仓位分配 (allocator)` → `共享成交内核与 A 股微观撮合 (apply_fill / engine)` → `绩效与风险归因 / DSR 评估 (metrics)`

### 核心模块职责

| 层级 | 包 / 文件 | 核心职责 |
| :--- | :--- | :--- |
| **表现与交互层** | `src/astock_quant/cli/app.py` | Typer + Rich 命令行入口（`astock`，支持 `-v/--verbose`），覆盖初始化、同步、复盘、尾盘、自动化调度、回测、Walk-Forward、因子研究、账务与数据运维 |
| | `src/astock_quant/web_server/` + `frontend/` | FastAPI 后端（API + 独立异步 Worker）与 React + TypeScript + TradingView Lightweight Charts + ECharts 前后台（`/front` 极简决策前台、`/admin` 发布治理与研究后台） |
| **应用编排层** | `src/astock_quant/service.py` / `src/astock_quant/services/` | `QuantService` 作为统一应用门面，组合决策、行情、账本、研究、诊断、复盘和运维领域服务；发布/草稿上下文仍由门面绑定 |
| | `src/astock_quant/scheduler/daily_runner.py` | 每日自动化工作流编排；提供 `fcntl.flock` 跨进程防重锁、在线交易日历门禁、`preclose`/`review` 状态机与 Webhook 告警 |
| **数据层** | `src/astock_quant/data/providers.py` | 多数据源适配器（腾讯 HTTP、AKShare 东财、新浪、BaoStock 兜底，指数退避 + 抖动重试）与实时 L1 盘口快照拉取 |
| | `src/astock_quant/data/market_data.py` | 双轨日线同步、标准乘法复权、双源对账隔离、尾盘临时日 K 拼接与静态分资产 A 股 U 型盘中量能折算 |
| | `src/astock_quant/data/corporate_actions.py` / `symbol.py` | 官方除权除息计算与校核、代码规范化及 PIT 涨跌停规则解析 |
| | `src/astock_quant/data/quality.py` / `universe.py` / `fundamentals.py` | `data audit --strict` 质量门禁、隔离表巡检、PIT 成分股和财报面板、申万一级行业标准化、季度基本面排雷与 `security_status_history` |
| **策略与研究层** | `src/astock_quant/strategy/` | 因果技术指标、`PanelBuilder`、`DecisionPipeline`、显式 `bootstrap_strategies()`、`alpha_static`/`alpha_icir`/`alpha_ml` 模型、PIT 基本面与结构因子、纯函数个股风控 (`risk_rules.py`)；`execution.py` 保留兼容导出 |
| | `src/astock_quant/research/` | 因子研究实验室（RankIC、ICIR、三分位分层）与按 `dataset_hash` 隔离的实验记录 / DSR 评估 (`experiments.py` / `validation.py`) |
| **组合与风控层** | `src/astock_quant/portfolio/` | 共享成交内核 (`fill_kernel.py`)、双账本管理 (`ledger.py`)、仓位分配 (`allocator.py`)、相关性与回撤熔断 (`risk_model.py`)、真实费率 (`fees.py`) 与券商条件单 (`conditional_orders.py`) |
| **离线仿真层** | `src/astock_quant/backtest/` | 逐日事件驱动回测引擎 (`engine.py`，`close` / `next_open` 撮合、敏感性与 Walk-Forward) 及绩效/风险归因指标 (`metrics.py`) |
| **基础设施层** | `src/astock_quant/storage/` | `QuantDB` 连接/事务门面与领域仓储（`bars_repo.py`、`universe_repo.py`、`ledger_repo.py`、`signal_repo.py`、`ops_repo.py`）、原子 Schema 迁移及数据库运维 |
| | `src/astock_quant/core/` | 公共时间、通用转换、日志、DSR 统计和交易时点/限价工具；这些工具模块统一从 `astock_quant.core` 导入 |
| | `src/astock_quant/config.py` / `models.py` / `notify/webhook.py` | Pydantic 配置与领域模型、`default.yaml` + `user.yaml` + `ASTOCK_*` 环境变量合并及原子保存、Webhook 推送 |

### 目录结构

```text
.
├── config/
│   └── default.yaml             # 默认策略、三档风控参数、费率、数据源与默认自选池配置
├── data/
│   ├── quant.db                 # 本地 SQLite 数据库（行情缓存、PIT 快照、双账本与实验记录）
│   ├── backups/                 # 在线热备快照目录（默认滚动保留 7 份）
│   └── logs/                    # 轮转运行日志 (astock.log) 与 launchd 调度日志
├── docs/
│   ├── todo.md                  # 路线图、质量门禁、干净基线与待办清单
│   └── strategy-evaluation.md   # 策略目标指标体系、机构基准对照与 L0–L5 发布门禁
├── scripts/launchd/
│   ├── com.astock_quant.preclose.plist
│   ├── com.astock_quant.review.plist
│   ├── install.sh               # macOS launchd 一键安装/预检/卸载脚本（注入 TZ=Asia/Shanghai）
│   └── README.md                # launchd 配置与排查说明
├── src/astock_quant/            # 核心源码包
│   ├── backtest/                # 回测引擎与绩效指标
│   ├── cli/                     # Typer + Rich 命令行入口
│   ├── core/                    # 公共时间、统计、日志、限价和通用工具
│   ├── data/                    # 多源采集、乘法复权、质量门禁与 PIT 标的池
│   ├── notify/                  # Webhook 消息格式化与推送
│   ├── portfolio/               # 共享成交内核、双账本、仓位分配、组合风控、费率与条件单
│   ├── research/                # 因子研究实验室、Walk-Forward 统计与实验记录
│   ├── scheduler/               # 每日自动化调度与跨进程文件锁
│   ├── services/                # QuantService 使用的领域服务实现
│   ├── storage/                 # SQLite 持久化、原子迁移与运维工具
│   │   ├── *_repo.py            # 行情、标的池、账本、信号/研究与运维仓储
│   ├── jobs/                    # 独立异步作业队列 (ops.db) 与后台研究/刷新 Worker
│   ├── strategy/                # 指标、因子库、Alpha 引擎、择时、流水线与风控纯函数
│   └── web_server/              # FastAPI REST/SSE 服务与双子进程托管器
├── tests/                       # 自动化回归、因果性与前瞻门禁测试集
└── pyproject.toml               # 项目元数据与依赖定义（Python 3.12）
```

## 快速上手

> 环境要求：Python `>=3.12,<3.13` 与 [`uv`](https://docs.astral.sh/uv/)。

```bash
# 1. 安装依赖（uv 自动管理 Python 3.12 虚拟环境）
uv sync

# 2. 初始化本地数据库、20万模拟盘 / 10万实盘与默认自选池
uv run astock init

# 3. （可选）扩容为宽底层纯 A 股研究池 + 4 只跨类避险 ETF，并运行季度基本面排雷
uv run astock watchlist sync-universe --preset csi800_liq1000
uv run astock watchlist screen-fundamentals

# 4. 同步历史日线行情并运行严格数据体检
uv run astock sync
uv run astock data audit --strict

# 5. 盘后复盘（查看评分与明日临界观察价）
uv run astock review --account paper

# 6. 工作日 14:30 尾盘实时确认（输出精确到 100 股的买/持有/卖指令，支持 --dual 双账本）
uv run astock preclose --account paper
# 下单后一键确认或微调入账
uv run astock trade confirm --account paper

# 7. 运行历史回测、Walk-Forward 样本外验证、PIT 分层归因与因子研究
uv run astock backtest --start 2024-01-16 --capital 200000 --scoring-mode alpha_static_pit
uv run astock walk-forward --start 2024-01-16 --scoring-mode alpha_static_pit --pit --save-exp
uv run astock backtest-layered --pit
uv run astock factor-lab --scoring-mode alpha_static_pit

# 8. 启动本地 Web API 与异步 Worker（终端一，默认端口 8000）
uv run astock ui

# 9. 开发前端热更新（终端二；首次运行需要 npm install）
cd frontend
npm install
npm run dev
# 浏览器访问 http://127.0.0.1:5173/front
```

## 常用命令行

- **日常决策与自动化调度**：
  - `uv run astock review --account paper [--auto-sync] [--notify] [--save-md out.md]`：生成盘后复盘与明日观察/止损位
  - `uv run astock preclose --account paper [--dual] [--notify] [--save-md out.md]`：14:30 尾盘实时确认；`--dual` 单次拉取盘口同时生成 `paper` 与 `live` 决策
  - `uv run astock daily --slot preclose|review [--account paper,live] [--no-notify] [--force]`：执行完整定时工作流（交易日门禁、跨进程锁、质量校验与 Webhook 推送）
  - `uv run astock conditional-orders --account paper [--export out.csv] [--md-export out.md]`：查看并导出硬止损 / 移动止盈 / 观察买单券商条件单
  - `uv run astock --verbose <子命令>`：开启 `DEBUG` 级详细日志（也支持环境变量 `ASTOCK_LOG_LEVEL`）
- **标的池与元数据 (`watchlist`)**：
  - `uv run astock watchlist list` / `add <代码> [--no-regime]` / `remove <代码>`：管理自选池（跨类避险 ETF 可加 `--no-regime` 关闭大盘过滤）
  - `uv run astock watchlist sync-universe --preset csi800_liq1000`：按指数预设扩容标的池并同步行业/市值元数据
  - `uv run astock watchlist decouple-etfs` / `enrich-meta` / `screen-fundamentals`：ETF 池解耦、申万一级行业补全与季度基本面排雷
  - `uv run astock watchlist backfill-snapshots --start 2020-01-01 --preset csi800`：按季度补录历史 PIT 快照
  - `uv run astock watchlist backfill-pit-proxy --target csi800_liq1000`：因果回填宽池历史 PIT 代理快照
  - `uv run astock watchlist sync-etf-ca`：同步避险 ETF 官方分红/折算公司行为记录；应核对每只 ETF 的实际覆盖结果
  - `uv run astock watchlist sync-events`：刷新限售解禁和业绩预告风险事件
- **双账本与成交 (`account` / `trade`)**：
  - `uv run astock account status --account paper`：查看账本资金、单位净值（`unit_nav`）、费率与持仓
  - `uv run astock account import-pos --account paper --code 510300 --shares 10000 --cost 4.00 --cash 160000`：导入已有持仓与现金
  - `uv run astock account adjust-cash --account paper --cash 200000`：校准可用现金与可选初始本金
  - `uv run astock account cashflow --account paper --amount 50000`：登记出入金流水并按份额法保持 `unit_nav` 连续
  - `uv run astock account slippage --account paper`：查看成交相对参考价的执行缺口
  - `uv run astock account import-csv --account paper <交割单.csv>`：预演并导入券商交割单，支持编码识别与幂等去重
  - `uv run astock account corporate-action` / `account apply-ca` / `account reset`：持仓分红送转除权校准、待处理除权同步与账本重置
  - `uv run astock trade confirm --account live [--all | --skip-all]`：极简确认当日 14:30 建议单并自动入账
  - `uv run astock trade record --account paper --side BUY --code 510300 --shares 5000 --price 4.10` / `trade list --account paper`：手动录入或查看历史成交流水
- **回测与量化研究**：
  - `uv run astock backtest --scoring-mode alpha_static_pit|alpha_static|alpha_icir|alpha_ml|compare [--fill close|next_open] [--compare-fills] [--sensitivity] [--pit/--no-pit] [--save-exp]`：多模式回测与执行差距/敏感性评估
  - `uv run astock backtest-layered --pit`：对齐 PIT 股票池并分解信号、组合风险和执行层收益
  - `uv run astock walk-forward --mode expanding|rolling --pit --save-exp`：滚动/扩展样本外验证并写入实验台
  - `uv run astock factor-lab --scoring-mode alpha_static_pit [--zoo]`：因子 RankIC/ICIR、相关性与分层检验（`--zoo` 扫描 29 经典因子储备库）
  - `uv run astock experiments [--limit 20]`：查看按 `dataset_hash` 隔离的实验记录与 DSR（Deflated Sharpe Ratio）
- **数据治理与运维 (`data`)**：
  - `uv run astock data audit --strict`：运行严格数据质量巡检（存在 `ERROR` 时返回非零退出码）
  - `uv run astock data health`：数据库健康体检（`quick_check`、Schema 版本、主库/WAL 体积与核心表统计）
  - `uv run astock data backup` / `data restore <备份路径>`：SQLite 在线热备与带完整性校验的原子恢复
  - `uv run astock data prune` / `data vacuum`：清理过期信号缓存/盘中快照并执行 WAL 检查点与空间压缩
  - `uv run astock ops premarket-check` / `ops unfilled-reminder`：盘前数据与交易日历自检、未确认建议单提醒（异常时 fail-closed）
  - `uv run astock data backfill [--fetch-provider]` / `data export` / `data snapshot --dir data/snapshots [--asof YYYY-MM-DD]`：元数据回填、Parquet 导出与带 `dataset_hash` 的可复现快照导出

默认配置从 `2015-01-01` 开始同步历史行情；默认策略使用 `alpha_static_pit`，并启用限售解禁与业绩预告风险提示。解禁风险默认向前检查 15 个交易日，流通股比例超过 5% 时拦截新开仓；业绩预告同比预减达到 50% 或出现首亏/续亏时提示风险。可在 `config/user.yaml` 或 Web 配置中覆盖这些值。

## Web 前后台（FastAPI + React）

通过 `uv run astock ui [--host 127.0.0.1] [--port 8000]` 启动双子进程托管器（API + 独立异步 Worker），默认 API 地址为 `http://127.0.0.1:8000`。开发前端时，在另一个终端执行 `cd frontend && npm run dev`，然后访问 Vite 地址 `http://127.0.0.1:5173/front`。Vite 已启用 React Fast Refresh，并将 `/api` 请求代理到后端 `127.0.0.1:8000`；保存 `frontend/src` 下的页面、组件或样式文件后，浏览器会自动更新。前端代码热更新不需要重启 API/Worker；修改 Python 后端代码时，需重启 `uv run astock ui`。

如果只使用已构建的前端静态文件，则运行 `cd frontend && npm run build` 后再启动 `uv run astock ui`，并访问 `http://127.0.0.1:8000/front`。静态模式不会提供前端热更新。

系统采用**前后台彻底分离 + 显式发布治理**架构：

- **极简决策前台（`/front`、`/front/review`、`/front/lookup`）**：仅面向已发布生产版本（Release），提供模拟盘/实盘强视觉隔离、14:30 异步盘口刷新与 SSE 进度追踪、先卖后买一键确认成交、盘后盈亏归因、次日观察价和标的搜索/诊断；实盘视图展示账本当前持仓与资金
- **发布治理与草稿中心（`/admin/releases` & `/admin/universe`）**：Schema 驱动配置表单、结构化 Diff、一键发布/回滚审计流水与草稿股票池管理
- **数据运维与双账本管理（`/admin/ops` & `/admin/ledger`）**：SQLite 健康体检、热备/恢复、异步作业队列监控、持仓导入/手工交易/出入金与待处理除权同步
- **个股诊断与研究实验室（`/admin/diagnostics` & `/admin/studio`）**：TradingView Lightweight Charts 日 K 线与 ECharts MACD/RSI 联动诊断，以及异步回测、4 变体执行差距对照、参数敏感性、因子实验室、Walk-Forward 样本外验证与按 `dataset_hash` 分组的 DSR 实验追踪台

### 策略目标指标与五层评估门禁（L0–L5）

针对本项目「10 万–50 万纯多头、有效池 ~1,440 只精选 Top 5–8、14:30 尾盘人工执行 + 4 只跨类避险 ETF」的结构特征，评估标准不照搬市场中性或百股指增模板，而是以**跨牛熊（2016–2026）PIT 保守撮合口径**下的风险调整收益、尾部生存能力、换手摩擦与实盘保真度为核心：

| 评估维度 | 核心指标 | 合格线（可小仓实盘） | 优秀线（核心主力） |
| :--- | :--- | :--- | :--- |
| **收益与效率** | 年化净收益 / 全样本 Sharpe / Calmar | 10%–12% / ≥ 0.80 / ≥ 0.60 | ≥ 15% / ≥ 1.05 / ≥ 0.90 |
| **回撤与生存** | 最大回撤（积极/均衡）/ 最长水下修复期 | ≤ 20% / ≤ 15% ；≤ 250 交易日 | ≤ 15% / ≤ 12% ；≤ 150 交易日 |
| **头部选股力** | 全池 RankIC / NW-ICIR & Top 1%–2% 纯多头超额 | ≥ 0.03 / ≥ 0.35 ；头部扣费显著为正 | ≥ 0.045 / ≥ 0.50 ；头部超额 ≥ 8%/年 |
| **交易与稳健** | 单边年换手 / 滑点盈亏平衡 / DSR | ≤ 5.0x / ≥ 1.5x / ≥ 0.65 | ≤ 3.5x / ≥ 2.0x / ≥ 0.85 |
| **实盘保真** | 实测执行缺口 / 人工跳过率（`paper` 浸泡） | 偏差 ≤ ±10 bps / 跳过 ≤ 10% | 偏差 ≤ ±5 bps / 跳过 ≤ 5% |

在研究实验室（`/admin/studio` 或对应 CLI 命令）迭代未发布草稿并准备发布至生产版本前，按以下 **L0–L5 五层递进门禁** 顺序检验（前置层未过即阻断发布）：

1. **L0 数据可信与头部多头 Alpha（`data audit --strict` → `factor-lab`）**：先确保 PIT、复权与数据质量零 `ERROR`，再检验 5D/10D/20D RankIC、`ICIR_NW` 与头部多头组扣费净超额，防止高 IC 仅由不可做空的尾部贡献。
2. **L1–L2 三层归因与风控净增值（`backtest-layered --pit`）**：分解 `L1_SIGNAL → L2_RISK_OVERLAY → L3_EXECUTION_NET`，要求风控层显著提升 Sharpe/Calmar，并剔除负净增值止损/过滤规则。
3. **L3 撮合鲁棒性、成本压力与参数高原（`compare-fills` + `sensitivity`）**：并排核对 4 变体撮合（确保 `next_open` 仍存活）、滑点与退市压力、3×2 参数高原（严禁按最优行反向挑参）、4 大 A 股极端压力切片与 Barra 风格暴露。
4. **L4 跨牛熊 Walk-Forward 与统计终检（`walk-forward --pit --save-exp`）**：验证 `expanding`/`rolling` 样本外正收益窗口胜率（≥ 65%）、窗口中位 Sharpe（≥ 0.70）及按 `dataset_hash` 隔离的 DSR。
5. **L5 模拟盘浸泡与发布证据包（`paper` 账本 + `/admin/releases`）**：在 `paper` 账本观察 20–40 个交易日，核验 `account slippage` 执行缺口、跳过率与配置/实验哈希一致性后，再发布至实盘前台。

完整的机构策略范式对照、项目约束分析、各层阻断红线与实盘降级机制，详见 [docs/strategy-evaluation.md](docs/strategy-evaluation.md)。

## 配置与环境变量

系统配置文件位于 [config/default.yaml](config/default.yaml)，加载优先级由低到高为：
`config/default.yaml` → `config/user.yaml`（个人覆盖，Web 看板保存采用临时文件 + `fsync` + `os.replace` 原子写入）→ `ASTOCK_*` 环境变量覆盖。

常用环境变量（适合将 Webhook 密钥或运行参数与本地 YAML 分离）：

- `ASTOCK_NOTIFY_WEBHOOK_URL` / `ASTOCK_NOTIFY_PROVIDER` / `ASTOCK_NOTIFY_ENABLED`：覆盖 Webhook 推送地址、服务商（`feishu` / `wecom` / `generic`）与开关
- `ASTOCK_DB_PATH`：覆盖 SQLite 数据库路径（默认 `data/quant.db`）
- `ASTOCK_ACTIVE_PROFILE` / `ASTOCK_SCORING_MODE`：覆盖风险档位（`aggressive` / `balanced` / `defensive`）与 Alpha 引擎
- `ASTOCK_LOG_LEVEL`：设置日志级别（如 `DEBUG` / `INFO` / `WARNING`）
- `ASTOCK_CFG__<SECTION>__<KEY>=<yaml_scalar>`：通用嵌套覆盖（例如 `ASTOCK_CFG__MARKET__SYNC_MAX_WORKERS=4`）

### 股票池治理与财报季维护 SOP

- **双处流动性门槛分工**：`universe.min_avg_daily_amount`（`5,000 万` RMB）是宽池打分前的绝对流动性底线，用于在熊市缩量期过滤微盘尾部；`strategy.min_avg_daily_amount`（`3,000 万` RMB）是策略层单标事前风控兜底，避免小池测试与宽池治理耦合。
- **财报季排雷维护节律**：每年 **5 月初（年报/一季报）、9 月初（中报）、11 月初（三季报）** 固定执行：
  `uv run astock watchlist screen-fundamentals && uv run astock watchlist sync-events`
- **手工加股纪律**：原则上不向规则化宽池（`csi800_liq1000`）手工加股；确需临时观察时，必须在 `watchlist.notes` 中标注 `manual:<reason>`，以便回测审计与定期清理。

## macOS 定时自动化

项目提供 `launchd` 定时任务模板与一键管理脚本（工作日 **14:30** 执行 `preclose` 尾盘指南、**15:35** 执行 `review` 盘后复盘），自动注入 `TZ=Asia/Shanghai` 并通过 `astock daily` 的跨进程文件锁与同日状态机防止重复推送或节假日误触发：

```bash
# 预检模板渲染与 plist 语法校验
bash scripts/launchd/install.sh --dry-run

# 安装并加载到 ~/Library/LaunchAgents/
bash scripts/launchd/install.sh

# 卸载任务
bash scripts/launchd/install.sh --uninstall
```

日志输出至 `data/logs/launchd_preclose.{out,err}.log`、`data/logs/launchd_review.{out,err}.log` 与应用轮转日志 `data/logs/astock.log`，详见 [scripts/launchd/README.md](scripts/launchd/README.md)。

## 自动化测试与演进路线

```bash
# 运行全套自动化回归与因果测试集
.venv/bin/pytest --basetemp=.pytest_tmp -q
```

完整的演进路线、数据可信门禁（Gate 0–4）、干净基线与后续规划项请参见 [docs/todo.md](docs/todo.md)；策略目标指标体系与 L0–L5 发布评估规范请参见 [docs/strategy-evaluation.md](docs/strategy-evaluation.md)。
