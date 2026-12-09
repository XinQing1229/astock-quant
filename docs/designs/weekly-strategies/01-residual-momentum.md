# W-RMOM：周频残差动量策略

- **策略代码**：`weekly_rmom`
- **定位**：股票核心引擎，替代 `alpha_static` 中的趋势家族，赚中期趋势的钱
- **建议优先级**：P1（在 `W-XASSET` 之后，与 `W-LVD` 同批）
- **一句话**：在行业中性后，买入“剔除最近一个月、过去半年残差收益最强”的 8 只股票，持有 4–10 周。

## 1. 收益来源与经济逻辑

### 1.1 为什么有效

1. **中期动量在 A 股存在但噪声大**：1 个月以内的动量常被反转效应覆盖，3–12 个月动量更稳定。跳过最近 4 周，可以避开短期反转与追高。
2. **残差化剔除 beta 与行业**：直接买“过去半年涨幅最大”的股票，往往买到高 beta、周期行业或主题股；对市场和行业做回归后取残差，剩下的是个股特质趋势。
3. **按残差波动缩放**：高波动股票的原始动量天然更大，不缩放会集中到高波动小盘股。用残差 t 值（累计残差 / 残差波动）可以买“稳定跑赢”而不是“波动大”。
4. **周频降低换手**：日频动量每周都在换手，周频只在趋势真正变化时换仓，费后收益更可靠。

### 1.2 失效条件

- **动量崩溃**：市场从单边上涨快速转向普跌，前期强势股补跌最猛。2021 年春节后、2024 年初小盘流动性危机都属于此类。
- **风格极端反转**：低波/红利突然跑赢，成长动量组合会连续跑输。
- **行业历史缺失**：2024 年前行业分类使用当前映射，行业中性化存在前视，可能高估残差动量的纯度。
- **交易拥挤**：当全市场都在做动量时，入场价格已包含过多预期，后续超额收窄。

应对：市场状态过滤（BEAR/CRASH 降仓）、行业上限、单票上限、动量崩溃监控（见第 6 节）。

## 2. 信号定义

### 2.1 数据与窗口

| 项目 | 取值 | 说明 |
| --- | --- | --- |
| 收益价格 | 后复权 `adj_close` | 避免除权假跌 |
| 市场基准 | 沪深300 `SH000300` 日收益 | 复用 `market.benchmark_code` |
| beta 窗口 | 250 个交易日 | 约 1 年，覆盖一个完整风格周期 |
| 动量窗口 | 最近 12 周，跳过最近 4 周 | 即 `t-12` 至 `t-5` 周，约 40 个交易日 |
| 最小历史 | 250 个交易日 | 不足则不参与 |
| 有效数据占比 | ≥ 90% | 窗口内有效交易日比例 |

> 所有窗口按**交易日**计，不按自然周。长假周只有 3 个交易日时，不会把 12 周动量压缩成 8 周。

### 2.2 残差收益

对每只股票 `i`，在截至信号日 `asof` 的 250 个交易日上估计：

```text
r_i,d - r_f,d = alpha_i + beta_i * (r_m,d - r_f,d) + eps_i,d
```

其中：

- `r_i,d`：个股日收益；
- `r_m,d`：沪深300 日收益；
- `r_f,d`：无风险日收益，简化为 0（短周期影响可忽略；若后续接入国债收益率再替换）；
- `eps_i,d`：残差收益。

用 OLS 或滚动协方差闭式解：

```text
beta_i = cov(r_i, r_m, 250d) / var(r_m, 250d)
eps_i,d = r_i,d - beta_i * r_m,d
```

### 2.3 残差动量分数

在动量窗口 `W = [asof-39, asof]`（40 个交易日，跳过最近 20 日）上：

```text
RMOM_i = sum(eps_i,d for d in W) / (sigma_eps_i * sqrt(N_W))
```

- `sigma_eps_i`：250 日残差日波动；
- `N_W`：窗口内有效残差天数（正常 40）；
- 分母是残差的标准误，因此 `RMOM` 近似“残差收益的 t 值”。

解释：`RMOM = 2.0` 表示过去 8 周残差累计收益约为其标准误的 2 倍，不是“涨了 2 倍”。

### 2.4 截面处理

1. **去极值**：对 `RMOM` 做截面 MAD 去极值，截断在 ±3 个截面标准差。
2. **中性化**：申万一级行业 + `log(ADV20)`，`neutralize_strength=0.70`，复用 `normalize_cross_section_panel`。
3. **标准化**：截面 z-score，输出给引擎；引擎再用 `ScoreCalibrator` 转 0–100 分。
4. **辅助过滤**（不参与打分，只做排除）：
   - 24 周累计收益 < -10%：不买，避免下跌趋势中的“假残差”；
   - 近 5 日单日跌幅 > 9.5%（主板）/ 19%（双创）：本期不买；
   - 停牌、ST、次新、ADV20 < 3000 万：由 `valid_mask` 排除。

### 2.5 信号时点

- 调仓日 `D` = 周内最后交易日；
- 信号截止 `asof` = `D` 的前一交易日收盘；
- 模型只使用 `<= asof` 的数据；
- `D` 日 14:30 执行，回测主口径 `next_open`。

## 3. 选股与组合构建

### 3.1 选股规则

| 规则 | 取值 | 说明 |
| --- | --- | --- |
| 持仓数 | 8 只 | 与 `max_positions: 8` 对齐 |
| 新开仓门槛 | 全池前 1% | `enter_rank_pct: 0.01` |
| 保留门槛 | 全池前 5% | `exit_rank_pct: 0.05`，排名防抖 |
| 单行业持仓 | ≤ 2 只 | `max_positions_per_industry: 2` |
| 单行业权重 | ≤ 30% | `max_industry_weight: 0.30` |
| 单票权重 | ≤ 20% | 均衡档；积极档 25% |
| 权重方式 | 等权 | 避免分数集中与额外换手 |
| 调仓死区 | 6% | 权重变化 < 6% 不交易 |
| 周换手上限 | 12% | 超过则只做分数最高的必要替换 |

### 3.2 为什么等权而不是分数加权

- 分数加权会把 40% 以上权重压在前 2 名，放大单票风险；
- 周频信号误差较大，分数差异不稳健；
- 等权换手更低，单次替换只影响 12.5% 仓位。

若后续要改，最多用 `weight ∝ score^0.5`，且单票仍受 20% 上限约束。

### 3.3 排名防抖

使用现有 `enter_rank_top_k` / `exit_rank_top_k` 机制，但按分位数配置更适合 1,800 只池：

- 新开仓：排名前 1%（约 18 只）才买；
- 已持仓：跌出前 5%（约 90 只）才卖；
- 中间区域不动，避免“本周第 17 名、下周第 19 名”来回交易。

## 4. 调仓、执行与成本

### 4.1 调仓节奏

- 每周五（或周内最后交易日）评估一次；
- 只有满足以下任一条件才交易：
  1. 新标的进入前 1%，且当前持仓跌出前 5%；
  2. 单票权重偏离目标 > 6%；
  3. 风控触发（止损、行业超限、回撤熔断）；
- 不满足条件时，即使排名变化也不动，降低换手。

### 4.2 执行

| 环节 | 做法 |
| --- | --- |
| 决策 | `D` 日 14:30 `preclose`，读取 `D-1` 收盘信号 |
| 限价 | 买 `ask1 + 1 tick`，卖 `bid1 - 1 tick`；沿用 `limit_price.py` |
| 未成交 | 当日未成交不追高，次日重新评估；不改为市价单 |
| 涨停 | 目标股涨停则跳过，顺延到下一名 |
| 跌停 | 卖出遇跌停则顺延，不按跌停价假设成交 |
| 周末跳空 | `next_open` 回测已包含周五收盘到周一开盘的跳空 |

### 4.3 成本估算

| 项目 | 估算 |
| --- | --- |
| 往返成本（70% 主板 + 30% 双创） | 约 0.35% |
| 年化单边换手 | 5–6 倍 |
| 年化成本 | 1.75%–2.1% |
| 单次调仓成本（替换 1 只，12.5% 仓位） | 约 0.044% 组合净值 |

> 若实际换手超过 6 倍，优先收紧 `enter_rank_pct` 到 0.008、`exit_rank_pct` 到 0.04，而不是提高交易频率。

## 5. 风控与择时耦合

### 5.1 沿用现有风控

- 硬止损：积极档 14%（最低 5%，ATR 3.8 倍）；
- 移动止盈：浮盈 12% 激活，回撤 8% 离场；
- 浮亏 3% 禁补仓；
- 单票/行业/相关簇上限；
- 账户回撤 15% 降档、22% 熔断；
- T+1、100 股整手、涨跌停校验。

### 5.2 周频特有调整

| 项目 | 日频默认 | 周频建议 | 原因 |
| --- | --- | --- | --- |
| `min_holding_days` | 5 | 10 | 周频信号至少持有 2 周，避免周内噪声 |
| `alpha_ema_span` | 8 | 1 | 周信号已平滑，再 EMA 会滞后 |
| 止损检查 | 每日 | 每日 | 风控不能等周五 |
| 调仓评估 | 每日 | 每周 | 只在锚点日换仓 |
| 市场状态 | ma20 slope5 | 保持 | 日频择时反应更快，作为周频的补充 |

### 5.3 市场状态过滤

沿用 `regime_exposure`，但周频策略对 BEAR 更保守：

| 状态 | 积极档仓位 | 说明 |
| --- | ---: | --- |
| BULL | 100% | 满仓 |
| NEUTRAL | 75% | 略低于日频的 80%，留缓冲 |
| BEAR | 35% | 动量在熊市容易崩，主动降仓 |
| CRASH | 10% | 只留避险 ETF 或现金 |

### 5.4 动量崩溃监控

每周计算组合等权收益与沪深300 的 4 周相对收益：

- 若连续 2 周相对收益 < -4%，且市场宽度 < 0.35，下周仓位降至 50%；
- 若单周相对收益 < -6%，触发一次“动量崩溃”审查，不自动加仓；
- 该规则只减仓、不加仓，避免在崩溃中抄底。

## 6. 参数表

| 参数 | 默认 | 范围 | 说明 |
| --- | ---: | ---: | --- |
| `lookback_weeks` | 12 | 8–16 | 动量回看周数 |
| `skip_weeks` | 4 | 2–6 | 跳过最近周数 |
| `beta_window_days` | 250 | 120–500 | beta 估计窗口 |
| `min_history_days` | 250 | 120–500 | 最小历史 |
| `min_valid_ratio` | 0.90 | 0.80–0.95 | 窗口有效数据占比 |
| `winsor_z` | 3.0 | 2.5–3.5 | 截面去极值 |
| `top_n` | 8 | 6–10 | 持仓数 |
| `enter_rank_pct` | 0.01 | 0.005–0.02 | 新开仓分位 |
| `exit_rank_pct` | 0.05 | 0.03–0.10 | 保留分位 |
| `max_weekly_turnover` | 0.12 | 0.08–0.20 | 周单边换手上限 |

参数不超过 10 个，其中真正影响收益的是 `lookback_weeks`、`skip_weeks`、`top_n` 三个；其余是风控与工程约束，不做寻优。

## 7. 配置示例

```yaml
strategy:
  scoring_mode: "weekly_rmom"
  alpha_ema_span: 1
  rebalance_frequency: "weekly"
  min_holding_days: 10
  max_positions: 8
  max_positions_per_industry: 2
  max_industry_weight: 0.30
  enter_rank_pct: 0.01
  exit_rank_pct: 0.05
  rebalance_deadband: 0.06
  max_daily_turnover: 0.35
  neutralize_strength: 0.70
  model_overrides:
    weekly_rmom:
      max_single_weight: 0.20

weekly:
  rmom:
    lookback_weeks: 12
    skip_weeks: 4
    beta_window_days: 250
    min_history_days: 250
    min_valid_ratio: 0.90
    winsor_z: 3.0
    top_n: 8
    max_weekly_turnover: 0.12
    momentum_crash:
      rel_return_2w: -0.04
      breadth_threshold: 0.35
      exposure_cut: 0.50
```

`weekly:` 段需要新增 Pydantic 模型；若暂时不想改 schema，可先用 `model_overrides` 扁平字段，但字段名会与日频参数混在一起，不推荐长期使用。

## 8. 实现落点

### 8.1 新增文件

| 文件 | 内容 |
| --- | --- |
| `src/astock_quant/strategy/weekly/bars.py` | `WeeklyPanel` 与 `build_weekly_panel()` |
| `src/astock_quant/strategy/weekly/residual.py` | beta 估计、残差、`compute_rmom()` |
| `src/astock_quant/strategy/models/weekly_rmom.py` | `WeeklyResidualMomentum` 模型，注册名 `weekly_rmom` |
| `tests/test_weekly_rmom.py` | 因果性、窗口、去极值、换手上限 |

### 8.2 关键接口

```python
@dataclass(frozen=True)
class WeeklyPanel:
    dates: list[str]          # 周锚点（周内最后交易日）
    asof: list[str]           # 锚点的前一交易日
    close: pd.DataFrame       # 周收盘后复权
    ret: pd.DataFrame         # 周收益
    amount: pd.DataFrame      # 周成交额
    n_days: pd.Series         # 周内交易日数
    mask: pd.DataFrame        # 周末可交易


def compute_residual_momentum(
    daily_ret: pd.DataFrame,
    bench_ret: pd.Series,
    asof_idx: int,
    *,
    beta_window: int = 250,
    lookback_days: int = 40,
    skip_days: int = 20,
    min_valid_ratio: float = 0.90,
) -> pd.Series:
    """Return cross-sectional RMOM t-stat at `asof_idx`, strictly causal."""
```

模型：

```python
@register_alpha_model(AlphaModelSpec(
    name="weekly_rmom",
    label="周频残差动量",
    description="行业中性后买入剔除最近4周的中期残差动量，周频调仓",
    supports_factor_lab=True,
    calibration_method="logistic",
))
class WeeklyResidualMomentum(BaseAlphaModel):
    def compute_equity_z(self, ctx: AlphaContext) -> EquityAlphaResult:
        ...
```

### 8.3 与引擎的衔接

- 引擎按日调用 `compute_equity_z`，但周频信号只在锚点更新；
- 非锚点日必须把最近一个锚点的分数 **ffill** 到当日，否则周一会因分数为 `NaN/0` 触发误卖；
- ffill 只能向前，不能把未来锚点回填到过去；
- `alpha_ema_span: 1`，避免引擎再做日频 EMA；
- `raw_composite_z` 的锚点行使用 `asof` 数据计算，锚点行本身不使用 `D` 日收盘。

### 8.4 性能

- beta 与残差用全历史矩阵一次算完，再按 `asof` 切片；
- 1,800 只 × 1,500 日矩阵约 270 万单元，NumPy 向量化后可控制在秒级；
- 周线面板按 `(dataset_hash, "weekly_v1")` 缓存，回测多折复用。

## 9. 验证方案

### 9.1 因子层

| 检验 | 目标 |
| --- | --- |
| 周度 RankIC | 均值 ≥ 0.03，ICIR ≥ 0.3 |
| 五分组单调性 | top 组 > 第 4 组 > ... > bottom 组，允许 1 处逆序 |
| top 组周留存率 | 60%–80%；过高说明信号太慢，过低说明换手太大 |
| 分年度 IC | 至少 4/6 年为正，不依赖单一年份 |
| 行业暴露 | 中性化后行业净暴露 ≤ 5% |

### 9.2 组合层

- 2024-01 起 Walk-Forward，expanding 窗口，至少 3 折；
- `next_open` 主口径，1.0/1.5/2.0 倍成本；
- 对比基准：`alpha_static` 日频、沪深300、等权池；
- 报告年化换手、平均持仓天数、未成交率、分年度收益。

### 9.3 通过门槛

| Gate | 条件 |
| --- | --- |
| A | 因果性测试通过：篡改 `D` 日及以后数据，`D` 日信号不变 |
| B | 1.5 倍成本下 OOS Sharpe ≥ 0.45，最大回撤 ≤ 22% |
| C | 参数 ±20% 后 Sharpe 下降 ≤ 30%；分年度不出现单年贡献 > 60% |
| D | 年换手 ≤ 6 倍；500 万资金下 2% ADV 可容纳；未成交率 ≤ 5% |

未通过 B 的情况下，不进入实盘，即使因子 IC 显著。

## 10. 风险清单

| 风险 | 触发信号 | 应对 |
| --- | --- | --- |
| 动量崩溃 | 组合 4 周相对收益 < -8%，宽度 < 0.35 | 降至 50% 仓位，暂停新开仓 |
| 风格反转 | 低波/红利连续 4 周跑赢 | 不强行切换，等信号自然衰减；检查行业暴露 |
| beta 估计失真 | 个股停牌多、上市不足 1 年 | 最小历史 250 日；有效数据占比 90% |
| 行业前视 | 2024 前行业映射 | 行业中性强度敏感性 0.5/0.7/1.0；披露偏差 |
| 换手超预算 | 周换手 > 12% | 收紧 enter/exit 分位；延长最短持有 |
| 执行缺口 | 信号价与成交价偏差 > 0.5% | 记录 implementation shortfall；限价单不追高 |
