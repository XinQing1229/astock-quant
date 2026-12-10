# PrismQuant 架构对照：研究晋级证据与回测分层归因

- **整理日期**：2026-12-10
- **文档性质**：架构对照与后续设计建议；本文不表示功能已经实现。
- **适用范围**：AStock Quant 的 A 股日频研究、人工尾盘执行与双账本流程。
- **对照项目**：[Alan-su712/PrismQuant](https://github.com/Alan-su712/PrismQuant)

## 结论

AStock Quant 已覆盖 A 股数据质量与 PIT 标的池、Walk-Forward、DSR、组合风控、成交仿真和配置发布治理。PrismQuant 最值得借鉴的是把研究证据与发布/运行准备关联，以及把策略信号、组合风险处理和执行摩擦分层比较。

不建议照搬其多市场、多交易所或 24/7 实盘架构。AStock Quant 的当前边界是个人 A 股日频研究和人工确认下单；新增设计应围绕这一边界展开。

## 1. 将研究证据关联到发布版本

### 1.1 对照实现

PrismQuant 的纸面交易 soak 工具按日收集账本证据，检查器汇总运行天数、回撤、交易数和 kill-switch 事件；go-live 检查器将配置 SHA-256 和逐项检查结果写入证据文件。检查器只收集证据并给出就绪状态，不切换配置，也不下单。

- [PrismQuant `soak.py`](https://github.com/Alan-su712/PrismQuant/blob/master/quant_system/ops/soak.py)
- [PrismQuant `go_live.py`](https://github.com/Alan-su712/PrismQuant/blob/master/quant_system/ops/go_live.py)
- [PrismQuant go-live 与 soak 回归测试](https://github.com/Alan-su712/PrismQuant/blob/master/tests/quant_system/test_go_live_and_soak.py)

### 1.2 AStock Quant 当前基础

- [实验记录构造](/Users/minrongli/Documents/量化探索/src/astock_quant/research/experiments.py)保存策略参数、回测指标、DSR、试验次数和可选数据版本；实验标签可包含数据集哈希、引擎、撮合方式和日期。
- [实验记录模型](/Users/minrongli/Documents/量化探索/src/astock_quant/models.py)定义实验类型、参数、指标、DSR 和 trial count。
- [配置发布仓储](/Users/minrongli/Documents/量化探索/src/astock_quant/storage/releases.py)对策略、风险档位和标的池计算确定性内容哈希，并提供版本发布、回滚与审计记录。
- [README](/Users/minrongli/Documents/量化探索/README.md)描述模拟盘/实盘双账本，以及下单后人工核对和确认的工作流。

目前实验记录与配置发布版本分别留存，尚未建立直接关联：从一个发布版本不能直接查到支撑它的实验、OOS 结果和纸面运行证据。

### 1.3 建议设计

增加一个**研究证据包**，作为实验结果与配置发布之间的关联对象。它只控制候选策略是否可发布到生产前台，不限制研究人员继续运行失败或探索性实验。

证据包建议至少记录：

- 候选配置的 `content_hash`、实验 ID 和数据集哈希；
- 代码版本或构建标识、参数快照、因子集合及撮合和费用假设；
- Walk-Forward 各折结果、汇总指标、DSR、参数敏感性摘要和数据质量状态；
- 纸面账户/影子信号的观察区间、实测成交、人工跳过、执行偏差和风险事件；
- 每项发布门槛的通过状态、阻断原因、人工复核记录和证据生成时间。

候选工作流：

```text
研究草稿
  → 固定数据与配置快照
  → Walk-Forward / DSR / 撮合及成本敏感性验证
  → 纸面账户或影子信号观察
  → 证据包复核
  → 发布为前台可用版本
```

由于当前系统由用户在券商 App 中人工下单，纸面观察阶段不应依赖自动券商 API。可以从每日信号快照和现有 paper 账本开始，记录建议、实际成交、未成交及跳过原因，再逐步评估执行偏差。

门槛值应结合 A 股样本长度和实际人工交易频率确定，不复制 PrismQuant 的固定天数、回撤或交易次数阈值。数据不足时，证据包应显示“证据不足”，而不是用默认值推断策略合格。

### 1.4 验收建议

1. 每个已发布配置都能反查唯一配置哈希、实验记录和证据包；回滚时也保留原发布版本及其证据。
2. 实验记录或配置发生变化时，旧证据不能自动沿用；不匹配的哈希必须阻止通过发布门槛。
3. 发布检查逐项返回通过/失败及原因，证据不足时明确阻断；检查过程不执行交易或更改生产配置。
4. 可以导出机器可读 JSON 和简明 Markdown 摘要，复核时无需从多处日志手工拼接。

## 2. 将回测拆为信号、组合风险和执行三层 [已完成 2026-12-10：`astock backtest-layered`]

### 2.1 对照实现

PrismQuant 的 CTA 引擎把策略结果按层次对照：原始策略信号、叠加组合风险处理后的结果，以及再计入延迟、费用、滑点、资金费率和回撤控制后的仿真结果。这样可以区分信号本身、风险叠加和执行摩擦分别造成的影响。

- [PrismQuant CTA 引擎](https://github.com/Alan-su712/PrismQuant/blob/master/quant_system/research_os/cta_engine.py)
- [PrismQuant 研究与执行架构说明](https://github.com/Alan-su712/PrismQuant/blob/master/ARCHITECTURE_ZH.md)

### 2.2 AStock Quant 当前基础

AStock Quant 已有共享的成交内核、组合分配与风控模块，也支持 `close` / `next_open` 撮合对照、费用计算、Walk-Forward、敏感性分析和市场状态归因。相关路线与当前结果记录在 [优化计划](/Users/minrongli/Documents/量化探索/docs/optimization.md) 和 [路线图](/Users/minrongli/Documents/量化探索/docs/todo.md) 中。

下一步价值不在于再加一个策略引擎，而在于让研究结果清楚回答：收益/回撤的变化是因子信号造成的，还是由择时、仓位约束、组合风控或成交成本造成的。

### 2.3 建议设计

在同一组信号、标的池、数据集、调仓日期和基础费用假设下，提供成对的研究变体：

1. **信号组合层**：应用 Alpha 排名和预先固定的基础权重，作为策略信号质量参照。
2. **风险组合层**：在同一信号上叠加市场环境、波动率目标、相关性、仓位上限和回撤控制，观察风险模块带来的变化。
3. **执行净值层**：对风险组合应用指定撮合时点、涨跌停/停牌/T+1 规则、费用、滑点及部分成交约束，得到可执行假设下的净结果。

对照应固定信号生成过程和基础总敞口，或清楚标注不同敞口，否则“裸信号满仓”与“风控后低仓位”的收益差异会混合暴露变化，无法归因。分层研究只用于解释和验证，不将未经过风控的信号直接发布或用于交易。

报告可以展示每层的收益、波动、最大回撤、换手、费用、仓位暴露、交易数量和相对上一层的变化，并保留无法成交、涨跌停阻断及 T+1 限制等原因。若分层成本与成交结果无法逐笔对账，应标出差额来源，而不是把差值直接归为某个风险模块的贡献。

### 2.4 验收建议

1. 所有变体共享同一个 `dataset_hash`、日期范围、标的池、因子信号和调仓时点；报告记录差异开关。
2. `信号组合 → 风险组合 → 执行净值` 的每一步都能导出逐日净值、仓位和交易明细。
3. 最后一层的净值和成交逐笔结果与标准回测配置一致；差异超出约定精度时，报告失败并指出未对齐项。
4. 分层指标用来诊断，不自动挑选最优参数，也不改变生产发布配置。

## 3. 实施顺序与边界

建议先建立研究证据包与发布版本的关联，再在研究页面加入分层回测对照。两项工作都依赖现有数据集哈希、实验存储、成交内核和发布治理，不需要先迁移数据库或引入新的行情存储引擎。

本设计不要求自动连接券商、不要求把实盘交易交给模型，也不要求将系统扩展到美股、加密货币或 24/7 交易。指标阈值和纸面观察时长应先基于 AStock Quant 的样本和人工工作流设计，再由实际运行证据校准。

## 参考

- [PrismQuant Claims & Evidence Ledger](https://github.com/Alan-su712/PrismQuant/blob/master/docs/CLAIMS.md)：项目自述的公开/私有复现边界、测试和运行限制。其合成演示与私有历史数据研究应分开理解。
- AStock Quant 本地实现：`src/astock_quant/research/experiments.py`、`src/astock_quant/models.py`、`src/astock_quant/storage/releases.py`、`src/astock_quant/backtest/engine.py`、`docs/optimization.md`、`docs/todo.md`。
