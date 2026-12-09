# AStock Quant 策略层架构与可维护性审查报告

> **审查日期**：2026-12-09  
> **审查对象**：`src/astock_quant/strategy/` 全目录（22 文件 / 4,179 行），以及 `service.py`、`backtest/engine.py`、`research/factor_lab.py`、`portfolio/allocator.py`、`web/dashboard.py`、`cli/app.py`、`config.py`、`models.py` 中的全部调用点  
> **对照基准**：单一职责、依赖倒置、DRY（Don't Repeat Yourself）、实盘/回测同源  
> **边界约束**：与 [数据层审查报告](./DATA_LAYER_INSTITUTIONAL_REVIEW.md) 一致——本项目定位为「10–50 万 RMB + 工作日 14:30 手工下单 + Top 5–8 集中持仓」的个人工具，改造建议不引入 Level-2、分钟历史、分布式架构等超出定位的组件。  
> **审查基线**：工作区当前状态（含未提交改动，其中 `backtest/engine.py`、`service.py`、`research/experiments.py`、`cli/app.py` 等处于 modified 状态）。本次审查**只读**，未修改任何源文件、未运行测试。

---

## 0. 一句话结论

**策略层已经具备插件化骨架（因子/模型双注册表 + 可替换打分引擎）和严格的因果纪律，但「实盘与回测共享同一套核心逻辑」的承诺只兑现了一半——打分共享了，风控规则被复制成两份；同时决策编排职责外溢到 `service`/`backtest`，配置层反向依赖策略层，研究模块依赖私有函数且打分前过滤口径残缺。**

本报告不重复 `docs/todo.md` 已记录的 Phase D / Phase 1–4 修复叙事，而是基于**当前代码与调用关系**，找出影响一致性、可维护性与研究结论可信度的结构性问题。

---

## 1. 审查范围与方法

### 1.1 代码审查范围

| 子系统 | 文件 | 规模 |
| :--- | :--- | ---: |
| 截面 Alpha 编排 | [alpha_engine.py](../src/astock_quant/strategy/alpha_engine.py) | 727 行 |
| 信号组装 / 动作决策 | [scorer.py](../src/astock_quant/strategy/scorer.py) | 505 行 |
| 个股风控 / 订单限价 | [risk.py](../src/astock_quant/strategy/risk.py) | 497 行 |
| 大盘 / 风格择时 | [regime.py](../src/astock_quant/strategy/regime.py) | 363 行 |
| ML 超额收益预测 | [ml_alpha.py](../src/astock_quant/strategy/ml_alpha.py) | 339 行 |
| 因子注册与中性化 | [factors/registry.py](../src/astock_quant/strategy/factors/registry.py) | 282 行 |
| 盘前交易门禁 | [pretrade_gate.py](../src/astock_quant/strategy/pretrade_gate.py) | 227 行 |
| 因果技术指标 | [indicators.py](../src/astock_quant/strategy/indicators.py) | 210 行 |
| 模型插件基类 | [models/base.py](../src/astock_quant/strategy/models/base.py) | 158 行 |
| Qlib158 因子 | [factors/qlib_alpha158.py](../src/astock_quant/strategy/factors/qlib_alpha158.py) | 152 行 |
| Core 因子 | [factors/core_alpha.py](../src/astock_quant/strategy/factors/core_alpha.py) | 115 行 |
| ICIR 模型 | [models/icir_alpha.py](../src/astock_quant/strategy/models/icir_alpha.py) | 104 行 |
| Barra 风格因子 | [factors/barra_style.py](../src/astock_quant/strategy/factors/barra_style.py) | 87 行 |
| 调仓日对齐 | [rebalance.py](../src/astock_quant/strategy/rebalance.py) | 86 行 |
| WQ101 因子 | [factors/wq101.py](../src/astock_quant/strategy/factors/wq101.py) | 75 行 |
| ML 模型插件 | [models/ml_alpha_model.py](../src/astock_quant/strategy/models/ml_alpha_model.py) | 69 行 |
| GTJA191 因子 | [factors/gtja191.py](../src/astock_quant/strategy/factors/gtja191.py) | 63 行 |
| 静态模型 | [models/static_alpha.py](../src/astock_quant/strategy/models/static_alpha.py) | 47 行 |
| 包初始化 | `factors/__init__.py`(31)、`models/__init__.py`(26)、`strategy/__init__.py`(16) | 73 行 |

### 1.2 方法

1. 逐文件通读策略层全部 4,179 行代码。
2. 用 import 追踪建立「外部 → 策略层」「策略层 → 外部」两张依赖图（共 37 处跨模块引用，见附录 C）。
3. 对关键拼装路径逐段对照：实盘 [service.py:1104](../src/astock_quant/service.py#L1104)–1305 与回测 [engine.py:740](../src/astock_quant/backtest/engine.py#L740)–796、[engine.py:2020](../src/astock_quant/backtest/engine.py#L2020)–2149。
4. 对工具函数做逐名去重统计（附录 B）。
5. 凡引用 `docs/todo.md` 中的测试数与实验数，标注为「文档记载」，不作为本次独立验证。

---

## 2. 现状盘点

### 2.1 分层职责

| 层次 | 组件 | 职责 |
| :--- | :--- | :--- |
| 数据准备 | `_build_panel_matrices` | 对齐 T×N 面板、严格因果的 `valid_mask`、PIT 过滤、流动性尾部过滤 |
| 因子计算 | `FactorRegistry` + 29 个因子 | Core / Qlib158 / WQ101 / GTJA191 / BarraCNE5 向量化因子 |
| 中性化 | `normalize_cross_section_panel` | MAD 去极值 + 行业/规模中性化 + 小池时序回退 |
| Alpha 合成 | `ALPHA_MODEL_REGISTRY` | `alpha_static` / `alpha_icir` / `alpha_ml` 三种可插拔模型 |
| 择时 | `regime.py` | 单/多风格基准、市场宽度、连续仓位暴露与买入阈值 |
| 交易过滤 | `pretrade_gate.py` + `risk.py` | ST/次新/价格断层/ADV/冷却期 + 停牌/涨跌停/T+1/盘口/止盈止损 |
| 信号组装 | `scorer.py` | 动作决策、临界触发价反推、`SignalResult` 组装 |
| 调仓节奏 | `rebalance.py` | 实盘/回测共用的周度/双周度对齐 |

### 2.2 已经做到、应保持的能力

这些是既有优势，本报告的建议不触碰它们：

1. **因果纪律贯穿到底**：指标全部为 rolling/ewm（[indicators.py:50](../src/astock_quant/strategy/indicators.py#L50)）；`as_of_date` 无数据时严格不跨日回退（[alpha_engine.py:612](../src/astock_quant/strategy/alpha_engine.py#L612)）；ML 标签从 t+1 起算、Embargo 取 `H+2`（[ml_alpha.py:227](../src/astock_quant/strategy/ml_alpha.py#L227)）；调仓日由 `_is_scheduled_rebalance_date` 统一（[rebalance.py:16](../src/astock_quant/strategy/rebalance.py#L16)）。
2. **真正的插件化**：因子通过装饰器注册（[registry.py:77](../src/astock_quant/strategy/factors/registry.py#L77)），模型通过 ABC + 注册表替换（[base.py:104](../src/astock_quant/strategy/models/base.py#L104)），打分与合成解耦。
3. **中性化稳健**：规模缺失时回退 `log(ADV20)`、行业 dummy 仅保留 ≥5 成员的行业、小池混合时序 z-score（[registry.py:156](../src/astock_quant/strategy/factors/registry.py#L156)）。
4. **风控规则细致**：对称钳位 ATR 止损、移动止盈永久激活、+0.5% 利润锁、ETF 溢价拦截、收盘集合竞价盘口降级（[risk.py:160](../src/astock_quant/strategy/risk.py#L160)）。
5. **个股与避险 ETF 分流**：`use_market_regime` 决定走截面 Alpha 还是时序趋势评分（[alpha_engine.py:397](../src/astock_quant/strategy/alpha_engine.py#L397)），契合跨类避险定位。

### 2.3 关键数据流（与 README 一致，但实现有分叉）

1. **决策生成流**：行情 → `compute_market_breadth_series` → `evaluate_style_regimes` → `AlphaEngine.score_cross_section` → `evaluate_pretrade_gate` → `build_signal_result` → `OrderPlan`。
2. **离线回测流**：历史切片 → `AlphaEngine.compute_panel_scores` → `evaluate_style_regimes` → `decide_action` → 撮合 → 绩效。

两条流共享 `AlphaEngine` 和 `decide_action`，但**在风控规则、面板准备、编排顺序上各自实现**——这正是下文 P0 的来源。

---

## 3. 依赖全景

### 3.1 外部 → 策略层

| 调用方 | 直接依赖的策略模块 | 性质 |
| :--- | :--- | :--- |
| [service.py:81](../src/astock_quant/service.py#L81) | `alpha_engine`、`indicators`、`pretrade_gate`、`rebalance`、`regime`、`scorer`（6 处） | **编排职责外溢**：上层知道全部内部函数与调用顺序 |
| [backtest/engine.py:63](../src/astock_quant/backtest/engine.py#L63) | `alpha_engine`、`indicators`、`rebalance`、`regime`、`scorer`（5 处） | 同上，且与 service 重复拼装 |
| [web/dashboard.py:48](../src/astock_quant/web/dashboard.py#L48) | `models`(注册表)、`regime`、`risk`、`scorer` | 表现层直连策略实现 |
| [research/factor_lab.py:23](../src/astock_quant/research/factor_lab.py#L23) | `AlphaEngine`、`_build_panel_matrices`、`ALPHA_MODEL_REGISTRY`、因子工具 | **依赖私有函数** |
| [cli/app.py:39](../src/astock_quant/cli/app.py#L39) | `ALPHA_MODEL_REGISTRY` | 仅为下拉选项，却直连注册表 |
| [portfolio/allocator.py:29](../src/astock_quant/portfolio/allocator.py#L29) | `risk.compute_suggested_limit_price` | **执行逻辑错放**：组合层反向依赖策略层 |
| [config.py:243](../src/astock_quant/config.py#L243) | `strategy.models.ALPHA_MODEL_REGISTRY` | **依赖倒置**：基础设施层反向依赖策略层 |

### 3.2 策略层 → 外部

| 被依赖方 | 位置 | 问题 |
| :--- | :--- | :--- |
| `config.AppConfig` | 几乎全部模块 | 合理（配置注入），但与上表 `config → strategy` 形成环 |
| `models`（领域模型） | 全模块 | 合理，但 `FactorBreakdown` 混入展示字段（见 P2-1） |
| `data.symbol` | [risk.py:9](../src/astock_quant/strategy/risk.py#L9) | 策略层直连数据层规则 |
| `data.corporate_actions` | [risk.py:46](../src/astock_quant/strategy/risk.py#L46) | 局部 import + 自带一份回退公式，与数据层实现重复 |

**依赖方向小结**：`config → strategy` 逆向、`portfolio → strategy` 横向逆流、`strategy → data` 正向但耦合到具体函数、`service/backtest → strategy` 粒度过细。

---

## 4. P0 发现：直接影响一致性与研究结论

### P0-1　实盘/回测风控规则是两套实现，存在漂移风险

README 宣称「实盘决策流与离线回测流共享同一套指标、打分与仓位分配核心逻辑」。实测共享的只有 `decide_action`（[scorer.py:65](../src/astock_quant/strategy/scorer.py#L65)，回测在 [engine.py:2125](../src/astock_quant/backtest/engine.py#L2125) 调用）和 `AlphaEngine`；**风控规则被完整复制**：

| 规则 | 实盘实现 | 回测实现 | 一致性 |
| :--- | :--- | :--- | :---: |
| 硬止损 | [risk.py:419](../src/astock_quant/strategy/risk.py#L419)–440 | [engine.py:2063](../src/astock_quant/backtest/engine.py#L2063)–2074 | 公式逐行相同 |
| 移动止盈 | [risk.py:442](../src/astock_quant/strategy/risk.py#L442)–463 | [engine.py:2076](../src/astock_quant/backtest/engine.py#L2076)–2094 | 公式逐行相同 |
| 时间止损 | [risk.py:466](../src/astock_quant/strategy/risk.py#L466)–483 | [engine.py:2096](../src/astock_quant/backtest/engine.py#L2096)–2109 | 公式逐行相同 |
| 停牌 / 涨跌停 | [risk.py:296](../src/astock_quant/strategy/risk.py#L296)–341 | [engine.py:1160](../src/astock_quant/backtest/engine.py#L1160)–1188 | **口径已不同** |

回测侧在 [engine.py:1174](../src/astock_quant/backtest/engine.py#L1174) 使用 `resolve_pit_limit_pct` 的 PIT 涨跌停规则，实盘 `evaluate_risk` 仍依赖静态 `item.limit_pct` 或实时盘口传入的 `limit_up/limit_down`。这意味着同一历史日，两端的可买可卖判定本就可能不同。

**影响**：任何一条止损规则的调整都要改两处；目前没有 parity 测试守护，容易出现「回测通过、实盘不一致」——而回测正是决定实盘默认引擎的依据。

**建议**：
1. 新建纯规则模块（如 `strategy/risk_rules.py`），把止损三件套和涨跌停判定改写为**不依赖 pandas Series / numpy 数组形态**的纯函数（标量或 ndarray 通用）。
2. `evaluate_risk` 与回测数组路径都调用同一函数；回测仅负责批量化调用与预取数组。
3. 补一条 parity 单测，参照已有的 [test_strategy_plugins_and_overrides.py](../tests/test_strategy_plugins_and_overrides.py) 中调仓日 parity 的写法，对同一组输入断言两端止损触发、可买可卖完全一致。

**验收**：删去回测中的复制段后，三引擎 Walk-Forward 结果与改动前逐笔一致（或差异可解释）；新增 parity 测试通过。

---

### P0-2　`_build_panel_matrices` 是私有函数，却被研究模块以残缺参数复用

面板构建函数 [alpha_engine.py:74](../src/astock_quant/strategy/alpha_engine.py#L74) 接收 6 个参数，内部完成五件事：

- T×N 面板拼接与 `valid_mask`（[alpha_engine.py:145](../src/astock_quant/strategy/alpha_engine.py#L145)）
- 元数据过滤：ST、基本面排雷、退市日、上市天数（[alpha_engine.py:157](../src/astock_quant/strategy/alpha_engine.py#L157)–184）
- PIT 快照逐日匹配（[alpha_engine.py:186](../src/astock_quant/strategy/alpha_engine.py#L186)–212）
- 流动性尾部过滤（[alpha_engine.py:213](../src/astock_quant/strategy/alpha_engine.py#L213)–226）
- 基准收益率对齐（[alpha_engine.py:230](../src/astock_quant/strategy/alpha_engine.py#L230)–238）

`research/factor_lab.py` 直接 import 这个下划线私有函数（[factor_lab.py:23](../src/astock_quant/research/factor_lab.py#L23)），调用时只传 `items / bars_by_code / benchmark_df`（[factor_lab.py:383](../src/astock_quant/research/factor_lab.py#L383)），**没有传 `instruments_by_code`、`config`、`pit_snapshots`**。后果是研究层的 `valid_mask` 缺少 ST、排雷、退市、PIT 与流动性过滤，与实盘/回测的截面口径不一致——而因子实验室的结论正是用来判断哪个引擎更优的（数据层报告已指出终验结论逆转，研究口径分裂会进一步放大不确定性）。

**建议**：
1. 将该函数提升为公开的 `PanelBuilder`（或 `build_panel()`），作为唯一入口。
2. 必填参数收拢为一个 `PanelSpec`，缺省值由 `AppConfig` 提供，避免调用方漏传。
3. `AlphaEngine`、`factor_lab`、`backtest` 统一走该入口；研究模式显式标注「无 PIT / 无元数据」并在报告中披露。

**验收**：对同一日同一池，`AlphaEngine` 与研究模块的 `valid_mask` 完全一致；研究报告中如有降级模式则显式标注。

---

## 5. P1 发现：可维护性与职责边界

### P1-1　公共工具函数散落重复

| 函数 | 重复位置 | 份数 |
| :--- | :--- | ---: |
| `_safe_float` | [pretrade_gate.py:38](../src/astock_quant/strategy/pretrade_gate.py#L38)、[scorer.py:26](../src/astock_quant/strategy/scorer.py#L26)、[risk.py:21](../src/astock_quant/strategy/risk.py#L21)、[regime.py:15](../src/astock_quant/strategy/regime.py#L15)、[engine.py:75](../src/astock_quant/backtest/engine.py#L75)、[providers.py:37](../src/astock_quant/data/providers.py#L37) | 6 |
| 日期解析 `_parse_iso_date/_parse_iso/_parse_iso_dt` | [risk.py:101](../src/astock_quant/strategy/risk.py#L101)、[pretrade_gate.py:28](../src/astock_quant/strategy/pretrade_gate.py#L28)、[rebalance.py:6](../src/astock_quant/strategy/rebalance.py#L6)、[alpha_engine.py:64](../src/astock_quant/strategy/alpha_engine.py#L64)、[engine.py:225](../src/astock_quant/backtest/engine.py#L225) | 5 |
| `_round_to_tick` | [risk.py:155](../src/astock_quant/strategy/risk.py#L155)、[conditional_orders.py:21](../src/astock_quant/portfolio/conditional_orders.py#L21) | 2（签名还不一致） |
| `_calc_ex_reference_price` 回退公式 | [risk.py:39](../src/astock_quant/strategy/risk.py#L39) 与 `data/corporate_actions.py` 的实现 | 2 |

建议集中到公共 utils 模块。这是低风险、高收益的清理；其中 `_round_to_tick` 的两套签名应当在统一时明确以哪一份为准（涉及实盘限价，需谨慎核对）。

### P1-2　`FactorBreakdown` 的双轨表示

[models.py:227](../src/astock_quant/models.py#L227) 同时定义四个硬编码家族字段与通用 `component_scores/component_labels`：

```text
trend_quality_score / tail_stability_score / volume_price_score / pullback_score
+ component_scores: dict[str, float]
```

于是同一份数据被写两遍：[alpha_engine.py:629](../src/astock_quant/strategy/alpha_engine.py#L629) 与 [alpha_engine.py:714](../src/astock_quant/strategy/alpha_engine.py#L714) 分别填硬编码字段和通用字典；`alpha_ml` 新增的维度只能进通用字典，四个硬编码字段永远只代表最初四家族。硬编码家族名还散落在 [alpha_engine.py:27](../src/astock_quant/strategy/alpha_engine.py#L27)、[alpha_engine.py:34](../src/astock_quant/strategy/alpha_engine.py#L34) 与 [static_alpha.py:13](../src/astock_quant/strategy/models/static_alpha.py#L13) 三处。

**建议**：统一为 `component_scores: dict[str, float]`，四个家族作为 key；旧字段用 `@property` 兼容展示层与向后兼容的测试断言。

### P1-3　决策编排在上层被手工拼装两遍

实盘路径 [service.py:1104](../src/astock_quant/service.py#L1104)–1305 逐步串起：市场宽度 → 调仓日 → 多风格 regime → 公司行为 → `AlphaEngine.score_cross_section`（[service.py:1194](../src/astock_quant/service.py#L1194)）→ pretrade gate（[service.py:1232](../src/astock_quant/service.py#L1232)）→ `build_signal_result`（[service.py:1282](../src/astock_quant/service.py#L1282)）。

回测路径在 [engine.py:740](../src/astock_quant/backtest/engine.py#L740)–796 另拼一套，并在 [engine.py:2020](../src/astock_quant/backtest/engine.py#L2020)–2149 手工重算风险与动作。两处都必须知道策略层有哪些函数、顺序与参数细节，任何新增门禁都要改两遍。

**建议**：把「原始输入 → `SignalResult`」收拢为策略层的决策管线门面（如 `DecisionPipeline.run(ctx)`），`service` 与 `backtest` 只负责准备输入与消费输出；管线内部再按 P0-1 抽取的纯规则函数调用。

### P1-4　配置层反向依赖策略层，循环依赖被局部 import 掩盖

[config.py:238](../src/astock_quant/config.py#L238) 的 `resolve_effective_config` 在函数体内 import `ALPHA_MODEL_REGISTRY`，并用 `except Exception` 兜底（[config.py:243](../src/astock_quant/config.py#L243)–248）；而策略层几乎所有模块都依赖 `AppConfig`。

这是典型的依赖倒置：基础设施层依赖策略层。用局部 import 打破环之后，注册失败会被静默降级为「无 overrides」，问题难以暴露。

**建议**：把模型元数据（`default_overrides`、`label`、`calibration_method`）下沉到 config 或独立的纯元数据模块，使 `config` 不再 import `strategy`；注册失败改为显式告警而非静默吞掉。

---

## 6. P2 发现：体验、性能与工程细节

### P2-1　展示文案混入策略领域模型

[alpha_engine.py:638](../src/astock_quant/strategy/alpha_engine.py#L638)–668 生成中文解读，`scorer.py:324`–332 拼装 CRASH/豁免文案，一同写入 `FactorBreakdown.reasons`（[models.py:236](../src/astock_quant/models.py#L236)）。这使策略层承担展示职责，文案变更需要改核心打分代码。

**建议**：策略层输出结构化原因（如 `reason_codes` + 数值指标），渲染层负责转中文；或至少把文案模板集中到单一模块。

### P2-2　魔法数字散落

- 择时分档与阻尼：[regime.py:83](../src/astock_quant/strategy/regime.py#L83)–86、[regime.py:100](../src/astock_quant/strategy/regime.py#L100)–103、[regime.py:201](../src/astock_quant/strategy/regime.py#L201)、[regime.py:222](../src/astock_quant/strategy/regime.py#L222)–227。
- 防御 ETF 固定权重：[alpha_engine.py:315](../src/astock_quant/strategy/alpha_engine.py#L315)–320 的 0.55/0.25/0.20。
- 家族名、因子名硬编码在多处（见 P1-2）。

建议纳入配置或统一常量模块。`docs/todo.md` 规定 Gate 0 前不调参，这里只做「配置化」而非「调参」。

### P2-3　单标的打分重复建引擎与全池重算

[scorer.py:462](../src/astock_quant/strategy/scorer.py#L462) 的 `score_symbol` 每次调用都 `AlphaEngine(config)` 并基于 `cross_section_bars` 对整个池重算面板；看板在 [dashboard.py:1115](../src/astock_quant/web/dashboard.py#L1115) 调用它。引擎本身无状态（只持有 config），可复用实例；或让看板改走 `QuantService` 的批量打分接口，避免每次刷新重复付出打分成本。

### P2-4　注册表靠 import 副作用初始化

[models/__init__.py:15](../src/astock_quant/strategy/models/__init__.py#L15) 与 [factors/__init__.py:3](../src/astock_quant/strategy/factors/__init__.py#L3) 通过导入触发注册。模块加载顺序因此成为隐式依赖，`config` 不得不加局部 import + 宽 except 兜底（P1-4）。建议改为显式 `bootstrap()`，由应用入口统一调用。

### P2-5　过宽异常吞噬真实错误

除 P1-4 的 `config.py:247` 外，[ml_alpha.py:295](../src/astock_quant/strategy/ml_alpha.py#L295) 在 LightGBM fit 失败时 `except Exception` 降级到 Ridge——此处有 `logger.debug` 尚可接受；但配置层的静默降级会掩盖模型注册失败，应至少提升为 warning。

---

## 7. 解耦清单（按依赖方向汇总）

| # | 耦合点 | 现状 | 建议目标 |
| :---: | :--- | :--- | :--- |
| 1 | 限价 / 盘口 / 集合竞价 | [risk.py:130](../src/astock_quant/strategy/risk.py#L130)–254 属执行逻辑；[allocator.py:2083](../src/astock_quant/portfolio/allocator.py#L2083) 依赖它，`conditional_orders.py` 另有副本 | 抽到 `execution/order_pricing.py`，strategy 不再承担订单执行 |
| 2 | 配置 ↔ 策略 | [config.py:243](../src/astock_quant/config.py#L243) 反向 import | 模型元数据下沉，消除环 |
| 3 | 研究 → 策略私有 API | [factor_lab.py:23](../src/astock_quant/research/factor_lab.py#L23)、[factor_lab.py:383](../src/astock_quant/research/factor_lab.py#L383) | 公开 `PanelBuilder`，统一口径 |
| 4 | 策略 → 数据层规则 | [risk.py:9](../src/astock_quant/strategy/risk.py#L9)、[risk.py:46](../src/astock_quant/strategy/risk.py#L46) | 通过规则上下文/依赖注入提供限价、tick、除权参考价 |
| 5 | 表现层 → 策略实现 | [dashboard.py:49](../src/astock_quant/web/dashboard.py#L49)–51、[cli/app.py:39](../src/astock_quant/cli/app.py#L39) | 只经 `QuantService` 门面 / DTO；模型选项走配置元数据 |
| 6 | 持仓 / 公司行为 → 策略 | `apply_pending_ex_actions` 在 [scorer.py:356](../src/astock_quant/strategy/scorer.py#L356) 与 [risk.py:401](../src/astock_quant/strategy/risk.py#L401) 各调用一次 | 由 portfolio 层预处理「有效持仓快照」再传入 |
| 7 | 顶层编排 → 策略内部 | [service.py:1104](../src/astock_quant/service.py#L1104)、[engine.py:740](../src/astock_quant/backtest/engine.py#L740) | 决策管线门面，上层只喂数据、消费结果 |
| 8 | 注册机制副作用 | `models/__init__.py:15`、`factors/__init__.py:3` | 显式 `bootstrap()` |

> 解耦 1、4、6 的共同目标：让 `strategy/` 只做「信号与评分」，把「订单执行规则」「数据层规则」「账本状态」交回各自所属层。

---

## 8. 优先执行路线与验收

| 顺序 | 任务 | 对应发现 | why now | 验收 |
| :---: | :--- | :--- | :--- | :--- |
| 1 | 风控规则纯函数化 + parity 单测 | P0-1 | 直接消除实盘/回测不一致风险 | 同一 inputs 两端输出逐项一致；复制段删除后 Walk-Forward 结果不变 |
| 2 | 公开 `PanelBuilder` 并统一研究口径 | P0-2 | 研究结论是引擎取舍依据，口径必须先统一 | 三处调用同一入口；研究/实盘 `valid_mask` 一致 |
| 3 | 工具函数集中 + `FactorBreakdown` 单轨化 | P1-1, P1-2 | 低风险清理，为后续重构铺路 | 重复函数归零；旧字段由 property 兼容 |
| 4 | 决策管线门面收拢编排 | P1-3, 解耦 7 | 消除两处拼装，新增门禁只改一处 | service/backtest 不再直接 import 6 个策略内部模块 |
| 5 | 消除 config ↔ strategy 环 + 显式 bootstrap | P1-4, P2-4 | 消除隐式加载顺序依赖 | config 不再 import strategy；注册失败显式告警 |
| 6 | 限价逻辑迁往执行域 + 表现层走门面 | 解耦 1, 5, 解耦 6 | 边界归位，策略层只留信号职责 | strategy 不再 import data.symbol / 不再持有订单定价 |

**明确不做**（维持 `docs/todo.md` 的暂缓项与本报告边界）：策略参数调优（Gate 0 终验闭环前）、引入 CVXPY/OSQP、QMT/PTrade 对接、分钟/Level-2 特征、股指期货/期权对冲。上述解耦均为模块边界调整，不改变任何打分公式与交易规则。

---

## 附录 A：关键代码位置索引

| 主题 | 位置 |
| :--- | :--- |
| 面板构建私有函数 | [alpha_engine.py:74](../src/astock_quant/strategy/alpha_engine.py#L74) |
| 研究模块调用私有函数 | [factor_lab.py:383](../src/astock_quant/research/factor_lab.py#L383) |
| 因子注册表 | [registry.py:36](../src/astock_quant/strategy/factors/registry.py#L36) |
| 截面中性化 | [registry.py:156](../src/astock_quant/strategy/factors/registry.py#L156) |
| 模型注册表 | [base.py:104](../src/astock_quant/strategy/models/base.py#L104) |
| 打分校准 | [base.py:13](../src/astock_quant/strategy/models/base.py#L13) |
| 实盘风控 | [risk.py:257](../src/astock_quant/strategy/risk.py#L257) |
| 回测风控复制段 | [engine.py:2051](../src/astock_quant/backtest/engine.py#L2051) |
| 决策动作（已共享） | [scorer.py:65](../src/astock_quant/strategy/scorer.py#L65) |
| 信号组装 | [scorer.py:154](../src/astock_quant/strategy/scorer.py#L154) |
| 多风格择时 | [regime.py:297](../src/astock_quant/strategy/regime.py#L297) |
| 盘前门禁 | [pretrade_gate.py:48](../src/astock_quant/strategy/pretrade_gate.py#L48) |
| 调仓日统一核心 | [rebalance.py:16](../src/astock_quant/strategy/rebalance.py#L16) |
| ML 标签与 Embargo | [ml_alpha.py:62](../src/astock_quant/strategy/ml_alpha.py#L62)、[ml_alpha.py:227](../src/astock_quant/strategy/ml_alpha.py#L227) |
| config 反向依赖 | [config.py:243](../src/astock_quant/config.py#L243) |
| 领域模型双轨字段 | [models.py:227](../src/astock_quant/models.py#L227) |

## 附录 B：重复工具函数分布

| 工具函数 | 出现位置（文件:行） |
| :--- | :--- |
| `_safe_float` | `pretrade_gate.py:38`、`scorer.py:26`、`risk.py:21`、`regime.py:15`、`backtest/engine.py:75`、`data/providers.py:37` |
| `_parse_iso_date` 系列 | `risk.py:101`、`pretrade_gate.py:28`、`rebalance.py:6`、`alpha_engine.py:64`、`backtest/engine.py:225` |
| `_round_to_tick` | `strategy/risk.py:155`、`portfolio/conditional_orders.py:21` |
| `_clamp` | `strategy/regime.py:25` |
| `_safe_bool` | `strategy/risk.py:31`、`backtest/engine.py:85` |
| `_norm_ppf_approx` | `strategy/ml_alpha.py:16` |

## 附录 C：外部调用策略层的位置清单

| 调用方 | 位置 |
| :--- | :--- |
| service 导入策略模块 | [service.py:81](../src/astock_quant/service.py#L81)–90 |
| service 决策编排 | [service.py:1104](../src/astock_quant/service.py#L1104)–1305 |
| 回测导入策略模块 | [backtest/engine.py:63](../src/astock_quant/backtest/engine.py#L63)–70 |
| 回测打分调用 | [backtest/engine.py:769](../src/astock_quant/backtest/engine.py#L769) |
| 回测动作决策 | [backtest/engine.py:2125](../src/astock_quant/backtest/engine.py#L2125) |
| 研究模块导入 | [factor_lab.py:23](../src/astock_quant/research/factor_lab.py#L23)–25 |
| 组合层导入限价函数 | [portfolio/allocator.py:29](../src/astock_quant/portfolio/allocator.py#L29) |
| 看板导入策略模块 | [web/dashboard.py:48](../src/astock_quant/web/dashboard.py#L48)–51 |
| CLI 导入模型注册表 | [cli/app.py:39](../src/astock_quant/cli/app.py#L39) |
| config 动态导入注册表 | [config.py:243](../src/astock_quant/config.py#L243) |

---

> **免责声明**：本报告为工程架构与可维护性审查，不构成任何投资建议。所有实盘委托请在券商 App 中人工核对盘口与资金后确认下单。
