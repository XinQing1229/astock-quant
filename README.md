# AStock Quant — A股自选股/ETF 量化决策与双账本管理系统

面向个人 A 股交易者的本地日频量化决策工具，核心用户需求是：**交易日 14:30 提供交易指南，盘后提供交易复盘**。系统支持 **模拟盘（默认 20 万，对齐同花顺模拟盘）** 与 **实盘（默认 10 万）** 双账本管理、**盘中指南 + 盘后复盘** 双时段工作流、**可插拔多因子 Alpha 引擎（`alpha_static` / `alpha_icir` / `alpha_ml`）**、**因子研究实验室** 与 **A 股高仿真回测**。

> 免责声明：本系统为个人量化研究与交易纪律辅助工具，所有实盘委托请务必在券商 App 中人工核对盘口与资金后确认下单，不构成任何投资建议。

## 核心特性

- **每日双时段工作流**：交易日 14:30 输出当日可执行尾盘交易指南（含 L1 盘口限价建议与条件单）；收盘后自动同步日线并生成盘后复盘，对比昨日变化并给出次日观察价与止损警戒价。
- **双轨行情与严格数据治理**：免费多源拉取（AKShare 东财 / 腾讯 HTTP / 新浪 / BaoStock 兜底，指数退避 + 抖动重试），SQLite 同时缓存不复权真实价与标准乘法后复权连续价，内置双源对账隔离（`data_quarantine`）、`audit --strict` 质量门禁与 `security_status_history` PIT 状态记录。
- **可插拔 Alpha 引擎（0~100 校准分）**：支持 `alpha_static`（静态权重，当前实盘默认）、`alpha_icir`（滚动 IC-IR 动态加权）与 `alpha_ml`（Walk-Forward Embargo 机器学习）三种模型，配合沪深 300 / 创业板指 / 中证 1000 风格基准过滤（跨类避险 ETF 支持独立关闭）。
- **多层次风控与仓位管理**：支持积极/均衡/防守三档配置，包含单标的上限、对称钳位硬止损（比例或 ATR）、盈利移动止盈、浮亏禁补仓、跌停/T+1 资金锁校验、100 股向下取整、调仓防抖死区、波动率目标主动减仓、高相关标的软折扣与账户级回撤滞回熔断。
- **A 股高仿真回测与因子研究**：严格零未来函数，共享成交内核 `apply_fill()`，支持尾盘收盘价（显式标注执行偏差）vs 次日开盘价对比、涨跌停/停牌/T+1/分红送转除权/差异化滑点与真实费率模拟、含 DSR 的参数敏感性分析，以及 5/10/20 日 RankIC、ICIR 与 Walk-Forward 样本外验证。

## 系统架构

系统采用**单机模块化分层架构**，以 `QuantService` 作为统一应用门面协调 CLI 与 Web 看板（看板不直接调用私有方法或策略内部实现），并让实盘决策流与离线回测流共享同一套指标、打分、成交内核与仓位分配核心逻辑。

```text
1. 表现与交互层 (Presentation)
   CLI (cli/app.py) | Streamlit Web 看板 (web/dashboard.py) | macOS launchd (scripts/launchd/)
         ↓
2. 应用编排层 (Application Facade)
   QuantService (service.py) — 状态指纹缓存、复盘/尾盘调度、账务/运维与回测协调
         ↓
3. 数据层 (data/)       4. 策略与研究 (strategy/, research/)   5. 组合与风控 (portfolio/)   6. 离线仿真 (backtest/)
   · 多源采集/双源对账     · 因果指标/因子矩阵缓存               · 共享成交内核 apply_fill     · 逐日零未来函数引擎
   · 标准乘法复权双轨      · alpha_static / icir / ml           · 仓位分配/波动率主动减仓     · 涨跌停/停牌/T+1/除权
   · 质量门禁与PIT快照     · DecisionPipeline / execution       · 相关性折扣/回撤滞回熔断     · 全收益基准差与DSR评估
         ↓
7. 基础设施与持久化层 (Infrastructure & Storage)
   storage/db.py & migrations.py & maintenance.py | config.py (YAML + ASTOCK_* 环境变量)
   logging_config.py (轮转日志) | time_utils.py (Asia/Shanghai) | notify/webhook.py (重试+截断)
```

### 核心模块职责

| 层级 | 包 / 文件 | 核心职责 |
| :--- | :--- | :--- |
| **表现与交互层** | `src/astock_quant/cli/app.py` | Typer + Rich 命令行入口（`astock`，支持 `-v/--verbose`），覆盖初始化、同步、复盘、尾盘、自动化调度、回测、因子研究、账务与数据运维 |
| | `src/astock_quant/web/dashboard.py` | Streamlit + Plotly 本地可视化看板，提供决策指令、K 线诊断（指纹缓存）、双账本持仓（批量止损计算）、回测与因子研究、系统设置页面 |
| **应用编排层** | `src/astock_quant/service.py` | `QuantService` 统一门面；协调行情同步、状态指纹缓存、账本更新、数据运维（`restore`/`prune`/`vacuum`/`health`）与回测调用 |
| **数据层** | `src/astock_quant/data/providers.py` | 多数据源适配器（AKShare 东财、腾讯 HTTP、新浪、BaoStock 兜底，指数退避+抖动）与实时盘口快照拉取 |
| | `src/astock_quant/data/market_data.py` | 双轨日线同步、标准乘法复权、双源对账隔离、尾盘临时日 K 拼接与 A 股 U 型盘中量能折算 |
| | `src/astock_quant/data/quality.py` / `universe.py` | `audit --strict` 质量门禁、PIT 成分股快照、ST/退市状态历史与活跃池降噪巡检 |
| **策略与研究层** | `src/astock_quant/strategy/` | 因果技术指标、`DecisionPipeline`、显式 `bootstrap_strategies()`、限价执行 (`execution.py`)、`alpha_static`/`alpha_icir`/`alpha_ml` 模型与个股风控 |
| | `src/astock_quant/research/` | 因子研究实验室（RankIC、ICIR、三分位分层）与按 `dataset_hash` 隔离的实验记录 / DSR 评估 |
| **组合与风控层** | `src/astock_quant/portfolio/` | 共享成交内核 (`fill_kernel.py`)、双账本管理 (`ledger.py`)、仓位分配 (`allocator.py`)、相关性与回撤风控 (`risk_model.py`)、真实费率与条件单 |
| **离线仿真层** | `src/astock_quant/backtest/` | 逐日事件驱动回测引擎（`close` / `next_open` 撮合与敏感性 DSR）及绩效/风险归因指标 |
| **基础设施层** | `src/astock_quant/storage/` | SQLite 持久化层（原子迁移、压缩缓存）、运维模块 (`maintenance.py`：热备恢复/清理/压缩/体检) |
| | `src/astock_quant/config.py` / `logging_config.py` / `time_utils.py` | YAML + `ASTOCK_*` 环境变量覆盖、原子配置保存、轮转日志 (`data/logs/astock.log`)、东八区时间工具与 Webhook 推送 |

### 目录结构

```text
.
├── config/
│   └── default.yaml             # 默认策略、三档风控参数、费率与默认自选池配置
├── data/
│   ├── quant.db                 # 本地 SQLite 数据库（行情缓存与双账本状态）
│   └── logs/astock.log          # 自动轮转运行日志
├── docs/
│   └── todo.md                  # 架构整改路线图、质量门禁与核验记录
├── scripts/launchd/
│   ├── com.astock_quant.preclose.plist
│   ├── com.astock_quant.review.plist
│   └── install.sh               # macOS launchd 一键安装/卸载脚本（注入 TZ=Asia/Shanghai）
├── src/astock_quant/            # 核心源码包
├── tests/                       # 自动化回归与因果测试集
└── pyproject.toml               # 项目元数据与依赖定义
```

## 快速上手

```bash
# 1. 安装依赖（uv 自动管理 Python 3.12 虚拟环境）
uv sync

# 2. 初始化本地数据库、20万模拟盘 / 10万实盘与演示自选池
uv run astock init

# 3. 同步历史日线行情并运行严格数据体检
uv run astock sync
uv run astock data audit --strict

# 4. 盘后复盘（查看评分与明日临界观察价）
uv run astock review --account paper

# 5. 工作日 14:30 尾盘实时确认（输出精确到100股的买/持有/卖指令）
uv run astock preclose --account paper

# 6. 运行历史回测与因子研究（支持 alpha_static / alpha_icir / alpha_ml）
uv run astock backtest --start 2024-01-16 --capital 200000 --scoring-mode alpha_static
uv run astock factor-lab --scoring-mode alpha_static

# 7. 启动本地可视化 Web 看板
uv run astock ui
```

## 常用命令行

- **日常决策与调度**：
  - `uv run astock daily --slot preclose` / `review`：执行完整定时工作流（带跨进程文件锁、门禁校验与 Webhook 推送）
  - `uv run astock --verbose <子命令>`：开启 `DEBUG` 级详细日志（也支持环境变量 `ASTOCK_LOG_LEVEL`）
- **自选池与双账本**：
  - `uv run astock watchlist list` / `add <代码>` / `remove <代码>`：管理自选池
  - `uv run astock account status --account paper`：查看账本资金与持仓
  - `uv run astock account import-pos --account paper --code 510300 --shares 10000 --cost 4.00 --cash 160000`：导入已有持仓与现金
  - `uv run astock trade record --account paper --side BUY --code 510300 --shares 5000 --price 4.10`：记录一笔成交
- **数据治理与运维**：
  - `uv run astock data audit --strict`：运行严格数据质量巡检
  - `uv run astock data health`：数据库健康体检（`quick_check`、Schema 版本、体积与表统计）
  - `uv run astock data backup` / `data restore <备份路径>`：在线热备与带完整性校验的原子恢复
  - `uv run astock data prune` / `data vacuum`：清理过期缓存/快照并压缩回收空间
  - `uv run astock data snapshot --dir data/snapshots`：导出带 `dataset_hash` 的可复现 Parquet 快照
- **自动化测试**：
  - `.venv/bin/pytest --basetemp=.pytest_tmp -q`：运行全套自动化回归测试

## 演进路线与验收门禁

参见 [docs/todo.md](docs/todo.md)，完整记录了数据可信门禁（Gate 0）、样本外验证基线与全栈架构演进清单。
