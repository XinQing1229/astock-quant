# AStock Quant — A股自选股/ETF 量化决策与双账本管理系统

面向个人 A 股交易者的本地日频量化决策工具，核心用户需求是：**交易日 14:30 提供交易指南，盘后提供交易复盘**。系统支持 **模拟盘（默认 20 万，对齐同花顺模拟盘）** 与 **实盘（默认 10 万）** 双账本管理、**盘中指南 + 盘后复盘** 双时段工作流、**趋势 + 量价多因子打分**、**因子研究实验室** 与 **A 股高仿真回测**。

> 免责声明：本系统为个人量化研究与交易纪律辅助工具，所有实盘委托请务必在券商 App 中人工核对盘口与资金后确认下单，不构成任何投资建议。

## 核心特性

- **用户需求与每日工作流**：交易日 14:30 提供当日交易指南；收盘后提供交易复盘，回顾当日行情、持仓与信号，并给出次日观察价和止损警戒价。

- **双轨行情与本地缓存**：免费多源拉取（AKShare 东财 / 腾讯 HTTP / 新浪 / BaoStock 兜底），SQLite 同时缓存不复权真实价与后复权连续价，规避前复权历史负价与除权误止损。
- **可解释多因子打分（0~100）**：趋势结构（35）+ 动量相对强度（25）+ 量价双形态取优（25）+ 波动通道结构（15），支持 `v2_adaptive` / `v1_legacy` 模式与沪深 300 / 创业板指 / 中证 1000 风格基准过滤（跨类避险 ETF 支持独立关闭）。
- **多层次风控与仓位管理**：支持积极/均衡/防守三档配置，包含单标的上限、对称钳位硬止损（比例或 ATR）、盈利移动止盈、浮亏禁补仓、跌停/T+1 资金锁校验、100 股向下取整、调仓防抖死区、高相关标的软折扣与账户级回撤降档熔断。
- **双时段实操流**：
  - **15:30+ 盘后复盘**：完整收盘日线复盘 + 反推明日「买入观察价 / 止损警戒价」。
  - **14:35~14:50 尾盘确认**：按快照实际交易日拼入临时日 K + A 股 U 型盘中量能折算，一键输出精确到 100 股的可执行清单。
- **A 股高仿真回测与因子研究**：严格零未来函数，支持尾盘收盘价 vs 次日开盘价对比、涨跌停/停牌/T+1/分红送转除权/差异化滑点与真实费率模拟、参数敏感性分析，以及 5/10/20 日 RankIC、ICIR 与分组收益检验。

---

## 系统架构

系统采用**单机模块化分层架构**，以 `QuantService` 作为统一应用门面协调 CLI 与 Web 看板，并让实盘决策流与离线回测流共享同一套指标、打分与仓位分配核心逻辑。

```text
┌───────────────────────────────────────────────────────────────────────────┐
│ 1. 表现与交互层 (Presentation)                                             │
│    CLI (cli/app.py)   │   Streamlit Web 看板 (web/dashboard.py)            │
└────────────────────────────────────┬──────────────────────────────────────┘
                                     ▼
┌───────────────────────────────────────────────────────────────────────────┐
│ 2. 应用编排层 (Application Facade)                                         │
│    QuantService (service.py) — 状态指纹缓存、复盘/尾盘调度、账务与回测协调     │
└──────┬─────────────────┬─────────────────┬──────────────────┬─────────────┘
       ▼                 ▼                 ▼                  ▼
┌─────────────┐   ┌─────────────┐   ┌─────────────┐   ┌─────────────────────┐
│ 3. 数据层    │   │ 4. 策略与研究 │   │ 5. 组合与风控 │   │ 6. 离线仿真层        │
│ data/       │   │ strategy/   │   │ portfolio/  │   │ backtest/           │
│ · 多源采集   │   │ · 因果指标   │   │ · 仓位分配   │   │ · 逐日零未来函数引擎 │
│ · 复权双轨   │   │ · 风格择时   │   │ · 相关性折扣 │   │ · 涨跌停/停牌/T+1   │
│ · 盘中拼K    │   │ · 多因子打分 │   │ · 回撤熔断   │   │ · 绩效与敏感性评估   │
│ · 代码规范化 │   │ · 个股风控   │   │ · 真实费率   │   └─────────────────────┘
│             │   │ research/   │   │ · 双账本管理 │
│             │   │ · IC/分层研究│   └──────┬──────┘
└──────┬──────┘   └─────────────┘          │
       └─────────────────┬─────────────────┘
                         ▼
┌───────────────────────────────────────────────────────────────────────────┐
│ 7. 基础设施与持久化层 (Infrastructure & Storage)                            │
│    storage/db.py (SQLite) │ config.py (YAML) │ notify/webhook.py │ models │
└───────────────────────────────────────────────────────────────────────────┘
```

### 核心模块职责

| 层级 | 包 / 文件 | 核心职责 |
| :--- | :--- | :--- |
| **表现与交互层** | `src/astock_quant/cli/app.py` | Typer + Rich 命令行入口（`astock`），覆盖初始化、同步、复盘、尾盘、回测、因子研究及账务管理 |
| | `src/astock_quant/web/dashboard.py` | Streamlit + Plotly 本地可视化看板，提供决策指令、K 线诊断、双账本持仓、回测与因子研究、系统设置页面 |
| **应用编排层** | `src/astock_quant/service.py` | `QuantService` 统一门面；协调行情同步、基于状态指纹的决策缓存、账本更新、回测与因子研究调用 |
| **数据层** | `src/astock_quant/data/providers.py` | 多数据源适配器（AKShare 东财、腾讯 HTTP、新浪、BaoStock 兜底）与实时盘口快照拉取 |
| | `src/astock_quant/data/market_data.py` | 双轨日线同步、本地增量缓存、尾盘临时日 K 拼接与 A 股 U 型盘中量能折算 |
| | `src/astock_quant/data/symbol.py` | A 股/ETF 代码标准化、板块识别、涨跌幅限制与默认风格基准映射 |
| **策略与研究层** | `src/astock_quant/strategy/indicators.py` | 严格因果技术指标计算（MA/EMA/MACD/RSI/ATR/布林通道/量比等） |
| | `src/astock_quant/strategy/regime.py` | 大盘与多风格基准市场环境评估（`BULL` / `NEUTRAL` / `BEAR` / `CRASH`） |
| | `src/astock_quant/strategy/scorer.py` | 四维多因子打分（趋势、动量、量价、结构）与临界触发价反推 |
| | `src/astock_quant/strategy/risk.py` | 个股级风控校验（硬止损、移动止盈、T+1 锁仓、涨跌停限制等） |
| | `src/astock_quant/research/factor_lab.py` | 因子研究实验室（前瞻收益、RankIC、ICIR、因子相关性矩阵与三分位分组收益） |
| **组合与风控层** | `src/astock_quant/portfolio/allocator.py` | 目标仓位水桶分配、100 股取整、防抖死区、浮亏禁补仓与可用资金分配 |
| | `src/astock_quant/portfolio/risk_model.py` | 60 日收益相关性矩阵与软折扣计算、账户级回撤滞回降档熔断 |
| | `src/astock_quant/portfolio/ledger.py` | `paper` / `live` 双账本管理、T+1 可用股数刷新、除权除息处理与每日净值快照 |
| | `src/astock_quant/portfolio/fees.py` | A 股股票/ETF 佣金、印花税、过户费与最大可买股数计算 |
| **离线仿真层** | `src/astock_quant/backtest/engine.py` | 逐日事件驱动回测引擎，严格防止未来函数，支持尾盘/次日开盘撮合与参数敏感性检验 |
| | `src/astock_quant/backtest/metrics.py` | 年化收益、夏普、卡玛、最大回撤、胜率、盈亏比、分市场环境收益与 MA20 基线对比 |
| **基础设施层** | `src/astock_quant/storage/db.py` | SQLite 持久化层（行情、自选池、账户、持仓、成交流水、净值曲线与决策报告缓存） |
| | `src/astock_quant/config.py` / `models.py` | Pydantic 配置模型、YAML 加载合并（`default.yaml` + `user.yaml`）与全局领域数据结构 |
| | `src/astock_quant/notify/webhook.py` | 决策报告 Markdown 格式化与飞书 / 企微 / 通用 Webhook 推送 |

### 核心数据流

1. **决策生成流（盘后复盘 / 尾盘确认）**：
   `行情数据 (SQLite + 尾盘实时快照)` → `大盘环境评估 (regime)` → `多因子打分与个股风控 (scorer/risk)` → `组合分配 (allocator)` → `OrderPlan 清单 + 决策缓存 / Webhook 推送` → `人工券商下单后录入成交 (ledger)`
2. **离线回测流（研投复用核心逻辑）**：
   `历史双轨日线切片 (严格截止 t 日)` → `回撤熔断评估 (risk_model)` → `多风格环境评估 (regime)` → `多因子打分 (scorer)` → `相关性折扣与组合分配 (allocator)` → `A 股微观规则模拟撮合 (engine)` → `净值与绩效归因 (metrics)`

### 目录结构

```text
.
├── config/
│   └── default.yaml             # 默认策略、三档风控参数、费率与默认自选池配置
├── data/
│   └── quant.db                 # 本地 SQLite 数据库（行情缓存与双账本状态）
├── docs/
│   ├── QUANT_REVIEW.md          # 量化逻辑与工程评审记录
│   └── ROADMAP.md               # 后续演进与扩展路线图
├── src/astock_quant/
│   ├── backtest/                # 回测引擎与绩效指标
│   ├── cli/                     # 命令行交互入口
│   ├── data/                    # 多源行情采集、双轨缓存与代码工具
│   ├── notify/                  # Webhook 消息通知
│   ├── portfolio/               # 仓位分配、组合风控、费率与双账本
│   ├── research/                # 因子 IC 与分层回测研究实验室
│   ├── storage/                 # SQLite 持久化层
│   ├── strategy/                # 技术指标、市场环境、打分器与个股风控
│   ├── web/                     # Streamlit 可视化看板
│   ├── config.py                # 配置加载与合并
│   ├── models.py                # 核心领域数据模型
│   └── service.py               # 应用编排门面
├── tests/                       # 自动化单元测试集
└── pyproject.toml               # 项目元数据与依赖定义
```

---

## 快速上手

```bash
# 1. 安装依赖（uv 自动管理 Python 3.12 虚拟环境）
uv sync

# 2. 初始化本地数据库、20万模拟盘 / 10万实盘与演示自选池
uv run astock init

# 3. 同步历史日线行情
uv run astock sync

# 4. 盘后复盘（查看评分与明日临界观察价）
uv run astock review --account paper

# 5. 工作日 14:30 尾盘实时确认（输出精确到100股的买/持有/卖指令）
uv run astock preclose --account paper

# 6. 运行历史回测（支持 20万模拟盘或 10万实盘资金规模）
uv run astock backtest --start 2023-01-01 --capital 200000

# 7. 运行因子研究实验室（检验 5/10/20 日 RankIC 与分层收益）
uv run astock factor-lab --scoring-mode v2_adaptive

# 8. 启动本地可视化 Web 看板
uv run astock ui
```

## 常用命令行

- `uv run astock watchlist list` / `add <代码>` / `remove <代码>`：管理自选池
- `uv run astock account status --account paper`：查看账本资金与持仓
- `uv run astock account import-pos --account paper --code 510300 --shares 10000 --cost 4.00 --cash 160000`：导入已有持仓与现金
- `uv run astock trade record --account paper --side BUY --code 510300 --shares 5000 --price 4.10`：记录一笔成交
- `uv run astock trade list --account paper`：查看历史成交流水
- `uv run pytest -v`：运行全套自动化测试

## 后续扩展方向

参见 [docs/ROADMAP.md](docs/ROADMAP.md)，记录了从定时推送、交割单对账、基本面排雷到相关性风控和 QMT/PTrade 对接的 4 阶段扩展路径。
