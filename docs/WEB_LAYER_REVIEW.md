# AStock Quant Web 层审查报告

> **审查日期**：2026-12-09  
> **审查对象**：`src/astock_quant/web/dashboard.py`、Web 启动命令、相关依赖声明与 dashboard 测试  
> **审查方式**：静态阅读当前工作区代码并追踪主要调用关系；未修改业务代码，未运行测试或浏览器验证。  
> **项目定位**：本地运行的个人量化研究与决策辅助工具。

## 0. 结论

当前 Web 层使用 **Python、Streamlit 和 Plotly** 构建本地交互式看板。页面在 Python 进程中直接调用 `QuantService`，与 CLI 共用策略、账本、数据和回测逻辑。对单机个人工具而言，这套技术选择匹配现有需求，现阶段没有必要整体迁移到 React。

更值得先做的改进有三类：减少 Streamlit 重跑期间的重复工作、将 3,124 行页面脚本拆分为易维护的模块、明确 Web 层与应用服务层之间的接口。若未来迁移到 React，量化核心仍可复用，但需要在 `QuantService` 外增加 HTTP API。

## 1. 当前实现

| 层次 | 当前实现 | 代码位置 |
| :--- | :--- | :--- |
| Web 运行时 | Streamlit，通过 `astock ui` 启动，默认端口 8501、主机 `localhost` | [cli/app.py:1386](../src/astock_quant/cli/app.py#L1386) |
| 页面和交互 | 单一 Python 脚本；包含决策、诊断、账本、回测和设置页面 | [dashboard.py:83](../src/astock_quant/web/dashboard.py#L83) |
| 图表 | Plotly，配合 Pandas 数据构造图表 | [dashboard.py:10](../src/astock_quant/web/dashboard.py#L10) |
| 页面到业务层 | 页面直接创建并调用 `QuantService` | [dashboard.py:94](../src/astock_quant/web/dashboard.py#L94) |
| 依赖版本 | Python `>=3.12,<3.13`；Streamlit、Plotly、Pandas、NumPy 等 | [pyproject.toml:10](../pyproject.toml#L10) |

当前没有独立的 React/Vue 前端，也没有供页面调用的 HTTP API；Streamlit 在 Python 端负责页面控件和交互回调。`QuantService` 是 Web 与 CLI 共用的应用门面，底层包含 SQLite、行情、策略、组合和回测模块，README 中也描述了这一分层：[README.md:23](../README.md#L23)。

## 2. 发现与建议

### P1：减少用户交互触发的重复工作

#### P1-1 页面重跑会重复初始化服务及默认账本

`main()` 每次执行都会创建 `QuantService`：[dashboard.py:3032](../src/astock_quant/web/dashboard.py#L3032)。`QuantService.__init__` 创建 `LedgerManager` 后又显式调用一次 `init_default_accounts()`：[service.py:98](../src/astock_quant/service.py#L98)；而 `LedgerManager.__init__` 自身也会调用该初始化：[ledger.py:43](../src/astock_quant/portfolio/ledger.py#L43)。

因此，每次 Streamlit 重跑都至少重复执行默认账本初始化两次。建议先消除构造过程中的重复调用，再确认默认账本初始化是否需要发生在每次页面请求时。应保留初始化的幂等性，避免破坏已有账户数据。

#### P1-2 诊断页每次重跑都会重新读取数据并评分

诊断页读取目标行情、基准行情、账户摘要和观察池横截面行情，再执行 `score_symbol()`：[dashboard.py:1093](../src/astock_quant/web/dashboard.py#L1093)、[dashboard.py:1115](../src/astock_quant/web/dashboard.py#L1115)。切换展示区间等控件也会引发页面重跑。

建议按账户、标的、风险档位、策略配置版本和行情数据版本缓存诊断结果；切换 K 线展示区间时只更新图表窗口，不重复打分。缓存失效应与行情、账户和配置修改关联，避免显示旧信号。

#### P1-3 持仓表逐项读取行情和自选信息

账本页对每个持仓分别调用 `get_symbol_bars()`，并查询该标的的自选记录：[dashboard.py:1293](../src/astock_quant/web/dashboard.py#L1293)。标的增加后，数据库读取次数随持仓数量线性增加。

建议提供批量读取接口，一次取得持仓行情及自选元数据，再在内存中计算止损信息。这样也能统一页面数据读取与批量接口的责任。

### P2：降低页面结构和服务接口的耦合

#### P2-1 Dashboard 文件职责过多

`dashboard.py` 共 3,124 行，包含通用格式化、HTML/CSS、图表构造、决策和诊断逻辑、账本操作、回测研究及设置表单；主要页面函数分布在文件多个位置，例如 [dashboard.py:412](../src/astock_quant/web/dashboard.py#L412)、[dashboard.py:1265](../src/astock_quant/web/dashboard.py#L1265)、[dashboard.py:2484](../src/astock_quant/web/dashboard.py#L2484)。

建议按页面拆分模块，例如 `pages/decision.py`、`pages/diagnostics.py`、`pages/ledger.py`、`pages/backtest.py`、`pages/settings.py`，将共享格式化和 Plotly 图表 helper 放到独立模块。拆分时保持现有业务调用与 session state 行为不变，并小步迁移。

#### P2-2 Web 层调用服务私有方法并直接编排策略

诊断页直接调用 `service._collect_tracked_items()` 和 `service._resolve_item_benchmark()`：[dashboard.py:1072](../src/astock_quant/web/dashboard.py#L1072)、[dashboard.py:1099](../src/astock_quant/web/dashboard.py#L1099)。同时，页面直接导入 `evaluate_market_regime`、`evaluate_risk` 和 `score_symbol`：[dashboard.py:49](../src/astock_quant/web/dashboard.py#L49)。

这让表现层了解服务内部方法和策略调用顺序。建议在 `QuantService` 增加面向页面的公开查询/诊断方法，让服务负责收集数据、调用策略并返回结果对象，页面负责呈现。这会减少未来拆分测试或迁移到 API 时的重复工作。

#### P2-3 回测页的所有子标签都会执行渲染代码

回测页面使用 `st.tabs` 创建组合回测、因子研究和 Walk-Forward 三个标签，并在同一次页面执行中调用三个渲染函数：[dashboard.py:2066](../src/astock_quant/web/dashboard.py#L2066)。Streamlit 的标签页不是惰性加载，因此各子页的查询、结果读取和图表构造代码都会执行；长时间的因子研究与 Walk-Forward 主计算则由按钮控制，不会仅因切换标签自动启动：[dashboard.py:1761](../src/astock_quant/web/dashboard.py#L1761)、[dashboard.py:1996](../src/astock_quant/web/dashboard.py#L1996)。

如果这部分成为明显的性能热点，可改用只调用当前子页渲染函数的导航控件，并注意保留已有子页的表单状态和运行结果。

#### P2-4 Dashboard 自动化测试主要覆盖 helper 和结构契约

当前 dashboard 相关测试覆盖图表构造、HTML 转义、缓存指纹及 service 属性契约，例如 [test_dashboard_and_cache.py:72](../tests/test_dashboard_and_cache.py#L72)、[test_dashboard_and_cache.py:221](../tests/test_dashboard_and_cache.py#L221)、[test_dashboard_and_cache.py:319](../tests/test_dashboard_and_cache.py#L319)。本次审查未发现针对关键页面交互流程的自动化验证。

建议为高风险操作补充测试：账本导入和成交录入、除权同步、配置保存、行情同步后的报告缓存失效、回测运行失败时的错误提示。可以先抽取纯函数和服务方法进行单元测试，再对关键 Streamlit 流程增加组件级测试。

## 3. 建议实施顺序

1. 消除 `QuantService` 与 `LedgerManager` 构造过程中的重复账户初始化。
2. 为诊断评分增加数据版本驱动的缓存；批量化读取账本页的持仓数据。
3. 抽取页面数据准备逻辑到 `QuantService` 的公开方法，并为关键写操作补测试。
4. 按页面拆分 `dashboard.py`，每次迁移一页，保留现有 UI 和 session state 行为。
5. 只有在需要精细交互、移动端体验、多人远程访问或独立部署时，再评估 React。React 前端需要新增 HTTP API，但策略、账本、回测等 Python 核心可以继续复用。

## 4. 审查边界

本报告是静态代码审查，性能影响根据调用路径判断，未进行运行时测量。没有验证实际浏览器布局、响应时间、并发行为或完整 Streamlit 操作流程；相关建议应在实施时通过代表性数据量下的基准测量和定向测试确认。
