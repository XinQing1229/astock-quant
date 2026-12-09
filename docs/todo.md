# AStock Quant 演进 TODO 清单（数据层修复 / 股票池重构 / 全栈架构整改版）

> **更新日期**：2026-12-09（v6 修订：Phase 5A/5B/5C/5D 全六层架构整改全部完成并验收 `225 passed`；6 份架构审查报告所有整改项均已闭环清零）  
> **审查基线**：全六层（数据层 / 策略层 / 组合与回测层 / 基础设施与持久化层 / Web 层 / 应用编排层）已全部闭环验收  
> **验收记录**：见文末「六、验收执行记录」与「七、数据层审查结论」  
> **状态图例**：`[ ]` 待办 · `[x]` 已完成；Phase D0/D1、Phase 1–4 与 Phase 5A–5D 均已复验完成，具体结论见第六节。  
>
> **当前优先级（2026-12-09 起）**：Phase 5A–5D 全六层整改已全部闭环（`225 passed`），`alpha_static` 维持默认引擎。后续按研究与运维需求穿插补齐 **D2 规划项**（优先 `[D2-3]` ETF 官方公司行为来源）。
>
> **核心使用边界**：
> - **资金体量与执行**：10 万–50 万 RMB，工作日 14:30–14:55 券商 App 手工下单（不接 QMT/PTrade）。
> - **标的池与持仓模式**：参考幻方量化「宽底层池 + 每日动态过滤 + 截面/避险解耦」思路，底层扩展为 **~1000–1500 只纯 A 股研究池 + 4 只独立跨类避险 ETF**，从中集中持有 **Top 5–8 只**。
> - **打分与建模路线**：在扩容后的股票池上，新增基于 **LightGBM + Ridge 严格因果滚动训练**的未来超额收益预测引擎（`alpha_ml`），与现有 `alpha_static`、`alpha_icir` 同台做样本外 Walk-Forward 与 DSR 验证。

## 一、已完成基线归档（已落地，不再展开）

- [x] **P0 自动化与盘口底座**：在线交易日历门禁、14:30 / 15:35 自动工作流、L1 盘口限价建议、双账本单次快照复用与一键确认成交、按需官方分红同步。
- [x] **P1 大池适配与极简复盘**：批量读库与窗口截断、Top-K 持仓上限与排名防抖、当日持仓 PnL 拆解、信号 Delta 与昨日观察位回看、分资产 U 型量能曲线。
- [x] **P2 统计体检与 AlphaEngine 升级**：Newey-West HAC 显著性修正、扣费中性化分层、Walk-Forward 滚动验证、DSR 实验追踪、29 经典因子储备库（Core / Qlib158 / WQ101 / GTJA191 / BarraCNE5）与 `alpha_static` / `alpha_icir` 引擎、连续市场宽度择时。
- [x] **回测与实盘调仓日期对齐修复**：原 `backtest/engine.py` 中 `t_iso_dt = _parse_iso_date(t)` 滞后旧 Bug 已修复，且节假日周与 `biweekly` 双周口径已由 `[D1-7]` 在 `strategy/rebalance.py` 统一（实盘/回测 100% 对齐）。

> **ℹ 数据层修复进展（2026-12-09）**：Phase D 数据底座修复与 2026-12-08 全池补齐已完成（`audit --strict` 零 ERROR）；修复后终版三引擎 Walk-Forward 已完成并记入第六节。ETF 公司行为来源仍保留 D2-3 caveat。

## 二、演进路线图（Phase D → Phase 1–4 → Phase 5 架构整改）

| 阶段 | 核心定位 | 关键涉及模块（现有 / 新增） | 阶段里程碑（Definition of Done） |
| :--- | :--- | :--- | :--- |
| **Phase D**（**D0/D1 已落地，终验完成**） | 数据层止血、复权重建与实盘/回测一致性 | `data/providers.py`, `data/market_data.py`, `data/corporate_actions.py`, `data/quality.py`, `data/universe.py`, `strategy/indicators.py`, `strategy/scorer.py`, `strategy/rebalance.py`, `storage/migrations.py`, `service.py`, `backtest/metrics.py` | `[D0-0]`–`[D0-5]` 与 `[D1-1]`–`[D1-7]` 全部完成；strict audit 与终版 Walk-Forward 已复验，ETF 公司行为来源 caveat 见 D2-3 |
| **Phase 1**（复验通过） | 股票池解耦与元数据清洗 | `data/universe.py`, `cli/app.py`, `storage/db.py` | 个股截面池 100% 为纯 A 股且申万一级行业全覆盖；避险池精简为 4 只低相关 ETF |
| **Phase 2**（复验通过） | 宽底层池扩容与打分前动态过滤 | `storage/migrations.py`, `storage/db.py`, `config.py`, `config/default.yaml`, `strategy/alpha_engine.py`, `strategy/factors/registry.py`, `portfolio/allocator.py` | 扩容至 1801 只纯 A 股（截尾后 ~1440）；`valid_mask(t)` 前移至打分前；分位数防抖上线 |
| **Phase 3**（复验通过） | 季度基本面排雷与历史 PIT 快照 | `data/universe.py`, `backtest/engine.py`, `storage/db.py` | 接入季度财务排雷防集中持仓踩雷；回测支持按日期匹配 `universe_snapshots` 历史快照 |
| **Phase 4**（因果门禁通过；ML 保持非默认） | `alpha_ml` 超额收益预测与三引擎对照 | `pyproject.toml`, `strategy/ml_alpha.py`, `strategy/alpha_engine.py`, `web/dashboard.py`, `cli/app.py` | 完成带 Embargo 的 LightGBM + Ridge 滚动预测引擎，并输出三引擎 Walk-Forward + DSR 样本外对比结论 |
| **Phase 5**（**5A–5D 全部完成**） | 六层审查整改：实盘门禁、口径统一、并发解耦与应用编排层治理 | `service.py`, `scheduler/daily_runner.py`, `strategy/risk_rules.py`, `strategy/risk.py`, `portfolio/allocator.py`, `portfolio/fill_kernel.py`, `portfolio/ledger.py`, `backtest/engine.py`, `storage/db.py`, `storage/maintenance.py`, `storage/migrations.py`, `config.py`, `notify/webhook.py`, `web/dashboard.py` | `5A`/`5B`/`5C`/`5D` 共 27 项全栈整改全部清零（`225 passed`），覆盖数据/策略/组合回测/基础设施/Web/应用编排全六层 |

> **顺序约束**：Phase D0/D1 与 Phase 1–4 已完成；当前严格按 **Phase 5A（P0 止血与口径）→ Phase 5B（P1 闭环与解耦）→ Phase 5C（P2 拆分与运维）** 推进。ETF 公司行为来源（`[D2-3]`）优先穿插补齐，其余 D2 项按研究需求排期。

## 三、核心待办任务清单

> 执行顺序：**Phase D（D0 止血与重建 → D1 平台化与一致性）→ Phase 1–4 复验**。  
> **架构演进约定**：`D0-1`（hfq 缺失保护）与 `D0-4`（负送转阻断）为 **1–2 天内的短期止血**；待 `D0-2` 落地「不复权 OHLC + 官方 CA 乘法复权」唯一真值源后，下线腾讯 `hfq` 拉取与 `inferred CA` 反推路径，避免两套复权机制并存返工。

### Phase D：数据层契约、一致性与 Bug 修复（2026-12-08 新增，最高优先级）

#### D0 止血与核心重建（P0，止血 1–2 天 + 复权/PIT 重建 1–2 周）

- [x] **`[D0-0]` 存量脏数据备份、作废与清理（已完成）**
  - **问题**：`data/quant.db` 中 2026-12-08 已落库 1,482 只 `adj_factor==1` 脏 K、1,219 条 `inferred` 负送转，且若当日已跑过 `review`/`preclose`，`signal_reports` 与 `nav_history` 可能已写入受污染记录。
  - **具体改造**：
    - 执行 `astock data backup` 保留现场快照；
    - 清理 `corporate_actions` 中 `source='inferred' AND bonus_shares_ratio < 0` 的存量假除权记录；
    - 清理或回滚 `daily_bars` 中 2026-12-08 异常 `adj_factor==1` 行，并检查/作废 2026-12-08 对应的 `signal_reports` 与异常 `nav_history`。
  - **验收标准**：备份文件可恢复；`corporate_actions` 负送转计数 = 0；12-08 脏信号报告已作废。

- [x] **`[D0-1]` 短期止血：禁止「hfq 缺失 → `adj_factor=1`」（已完成）**
  - **问题**：`data/providers.py` 的 hfq 分支在当日 hfq 行缺失时直接写 `adj_factor=1`、`adj=raw`；腾讯 hfq 端点收盘后才补齐，导致每天最后一根 K 线为脏数据。实测 2026-12-08：1,482/1,496 根 `adj_factor==1`，相对前一日"复权收益"中位数 **-68.5%**，1,111 只跌超 30%（`SH600008` 12-07 adj 26.39 → 12-08 2.69，`ret_20d` 变 -90.1%，`atr14` 0.33 → 2.00）。
  - **涉及文件**：`src/astock_quant/data/providers.py`（hfq 分支）、`src/astock_quant/data/market_data.py`（`_clean_bars`）、`src/astock_quant/data/quality.py`、`tests/test_market_data.py`
  - **具体改造**：
    - hfq 缺失时用上一根有效 `adj_factor` **前向填充**并打标（如 `adj_quality='carried'`）；无法填充则**丢弃/隔离**，不得以 `adj=raw` 落在 `daily_bars` 终态序列；
    - 摄入增加连续性校验：同代码相邻两根 `adj_factor` 变化 >0.1% 且当日不在 `corporate_actions` 中 → 拒绝该批；
    - 决策前专项门禁：最新交易日「`adj_factor==1` 且前值 >1.01」占比 >1% → 直接失败并提示"复权源未就绪"。
  - **验收标准**：最新日该比例 = 0；新增 mock 单测（hfq 缺当日、raw 存在）断言最新 bar 不被写成 1 且 `ma20/atr14/ret_20d` 不跳变。

- [x] **`[D0-2]` 复权口径重建：线性复权 → 标准乘法复权（已完成）**
  - **问题**：供应商"后复权"实为 `adj = M*raw + D` 的线性加成，而 `models.py` 把 `adj_factor` 定义为 `adj/raw`，会每日漂移（99.46% 交易日都在变）。后果：动量/波动/ATR 被"向零压缩"（复权/原始收益斜率比中位数 0.955，28.5% 的标的 <0.90）；而指数 `adj_factor=1` 是价格收益，用其做基准会把股息算成 Alpha。
  - **涉及文件**：`src/astock_quant/models.py`、`src/astock_quant/data/providers.py`、`src/astock_quant/data/market_data.py`（`stitch_realtime_bar` 尾盘拼 K）、`src/astock_quant/strategy/indicators.py`（`atr_raw`）、`src/astock_quant/strategy/scorer.py`（`ma20_raw`）、`src/astock_quant/backtest/metrics.py`、`src/astock_quant/strategy/alpha_engine.py`
  - **具体改造**：
    - 以不复权 OHLC 为唯一真实价格，按官方 CA 构造**基于除权参考价的标准乘法复权因子**：
      $$P_{\text{ex},t} = \frac{\text{raw}_{t-1} - \text{cash}_t}{1 + \text{bonus}_t}, \quad f_t = f_{t-1} \cdot \frac{\text{raw}_{t-1}}{P_{\text{ex},t}}$$
      全量 OHLC 同乘 $f_t$，确保无日内畸变、仅在除权日变化，并记录 `factor_start_date/factor_end_date/source`；
    - **改造官方 CA 抓取性能与覆盖**：改造 `providers.py:fetch_corporate_actions`，避免对 1,801 只股票逐股串行调用 AKShare 或在循环内反复 `bs.login()`；优先批量接口或按未复权跳空按需触发；同步确认配股字段与 **4 只避险 ETF 的分红/拆分衔接方案**（在 ETF 官方 CA 未接入前，允许 ETF 暂保留受控复权或显式记录分红日）；
    - 上线后正式下线个股腾讯 `hfq` 拉取与 `inferred CA` 反推路径；
    - 验证免费源对全收益指数（如 `H00300`）的可用性：可用则切换全收益基准；若免费源不稳定，则在报告与看板显式拆列「价格超额」与「估算股息差」并标注口径。
  - **验收标准**：个股 `adj_factor` 变化日 100% 匹配官方 `corporate_actions` 除权日；非除权日复权收益与原始收益差异 <1e-6；`scorer.py`、`indicators.py`、`stitch_realtime_bar` 全部适配乘法因子并通过单测。

- [x] **`[D0-3]` 交易日历新鲜度硬约束 + 禁止跨日期打分（已完成）**
  - **问题**：`trading_calendar` 最大日期停在 **2026-12-04**（行情已到 12-08）；`market_data.py` 的增量跳过用 `latest_cal` 判断"已最新"，`service.resolve_expected_close_date` 在 `latest_cal < 今日` 时直接 `return None`。结果 12-08 仅有 1,496 只更新，报告里 12-08 1,496 条 / 12-07 284 条 / 12-04 25 条信号混排，**309 只直接 0 分**，而 `regime.trade_date=2026-12-04`。
  - **涉及文件**：`src/astock_quant/data/providers.py`、`src/astock_quant/data/market_data.py`（增量跳过）、`src/astock_quant/service.py`（`resolve_expected_close_date`）、`src/astock_quant/scheduler/daily_runner.py`、`src/astock_quant/strategy/alpha_engine.py`
  - **具体改造**：
    - 为 `fetch_trading_calendar` 增加明确备用源（主源 AKShare `tool_trade_date_hist_sina` + 备用 BaoStock `query_trade_dates` / 本地离线日历兜底）；日历必须覆盖「最近一个已收盘交易日」，补不齐则**阻断复盘**（不再 `return None` 后继续）；
    - `expected_close` 独立计算（15:05 后含今日），逐标的检查 `latest_bar >= expected_close`；
    - 全池覆盖率门禁：基准 100%、**非停牌可交易标的覆盖率 ≥ 98%**（排除已知停牌/未上市标的），否则不生成报告；
    - AlphaEngine 固定 `as_of_date`，只取当日截面，缺失标的 `valid_mask=False`，不回退到前一日打分。
  - **验收标准**：报告中信号日期唯一；基准 100% 当日；模拟"日历缺今日 + 行情有今日"及"停牌股不误触发覆盖率阻断"均通过单测。

- [x] **`[D0-4]` 假除权（负送转）阻断与全量重刷防雪崩（已完成）**
  - **问题**：最新日脏 K 的 -80%~-99.99% 跳变被 `_has_adjustment_drift` 判为除权 → 触发**全量重刷**，再被 `corporate_actions.py` 的 `bonus_ratio = split_ratio - 1` 无下界地写成负送转。实测：`inferred` 负送转 **1,219 条**（1,138 条在 12-08，最小 -0.999909）；12-08 有 **2,773,919 行（98.2%）** 被重写，每代码仅 1 个 `updated_at`（全量 replace）。
  - **涉及文件**：`src/astock_quant/data/corporate_actions.py`、`src/astock_quant/data/market_data.py`、`src/astock_quant/storage/migrations.py`（可选 `rejected_corporate_actions`）
  - **具体改造**：
    - `inferred` 路径强制 `bonus_shares_ratio >= 0`（上限 `3.0`），彻底禁止反推输出负送转；仅 `provider`/`manual` 允许罕见缩股；`cash_dividend_per_share <= raw_close * 0.5`，越界丢弃并记录；
    - 在 D0-2 彻底下线 `inferred CA` 前，CA 推断禁用最新一根未确认 bar；
    - 漂移判定增加合理性：单日因子跌幅 >50% 且无对应除权事件 → 判为数据异常并隔离，**不触发全量重刷**；
    - 全量重刷加配额告警（单日超过池子 10% 报警并降级为逐标的修复）。
  - **验收标准**：`bonus_shares_ratio < 0` 计数 = 0；单日全量重刷行数回落到增量量级（<10%）；新增"负向跳变"回归测试。

- [x] **`[D0-5]` PIT 快照：生存偏差治理与实盘/回测中性化口径统一（已完成）**
  - **问题**：`universe_snapshots` 中 **177 个代码**在 `daily_bars/instruments` 中不存在；2020 快照 1,541 个成员里 **159 个无行情**（≈10%）；2022-04 之后"无行情代码"归零、成员数单调涨到 1,801，疑似取不到历史成分时用当前 watchlist 按 `list_date` 回填；快照 `float_mv` **全为 0**、`is_st` 仅 2 条、`fundamental_risk` 仅最新 102 条；`instruments.delist_date` 全空。
  - **涉及文件**：`src/astock_quant/data/universe.py`、`src/astock_quant/storage/db.py`、`src/astock_quant/backtest/engine.py`、`src/astock_quant/strategy/alpha_engine.py`
  - **具体改造**：
    - 尽力通过 BaoStock 等数据源补录历史已退市成分股日线与 `delist_date`；对免费源确实无法获取行情的 PIT 成员显式标 `data_missing` 并统计缺失占比，**禁止静默丢弃**；
    - 历史成分按生效日严格记录；拿不到 `zz1000` 历史成分的区间**禁止用当前成分回填**，在回测报告中显式标注"非 PIT 区间及潜在生存偏差"；
    - **实盘与回测中性化口径统一**：鉴于免费源难以补齐 2020 年至今 1,800 只股票的每日历史流通市值，短期内**实盘与回测统一使用 `log(ADV20)` 做规模中性化**（`instruments.float_mv` 保留展示，待有可靠历史流通股本数据后再双端同步切换 `log(float_mv)`）；
    - 回测启动时输出「实盘启用池 vs PIT 池」差异与缺失率报告。
  - **验收标准**：历史快照不再用当前成分回填；无行情成员全部显式标注并输出缺失率；实盘与回测中性化因子口径 100% 一致；`SH600519` 等样本在快照缺失日严格不可见。

#### D1 平台化与策略一致性（P1，预计 1–2 周）

- [x] **`[D1-1]` 成交量/成交额单位归一化，并处置 `turnover_rate`（已完成）**
  - **问题**：688/689 共 214 个代码的 `amount/(volume*100*close)` 中位数 ≈ **0.0100**（`volume` 存的是"股"而非"手"），全库约 27.1 万行落在该异常区间；`399xxx` 指数比值 ≈0.0075；`SH000300` 的 `amount` 1,673 行全为 0；`turnover_rate` **99.94%（2,823,114/2,824,793）为空**，且 `strategy/indicators.py:164-171` 中的 `vol_rank60` 会优先读取该列（有效行数 ≥20 时替代成交量分位），造成极少数有值标的与绝大多数空值标的口径分裂。
  - **涉及文件**：`src/astock_quant/data/providers.py`（`_extract_kline_amount`）、`src/astock_quant/models.py`、`src/astock_quant/data/quality.py`、`src/astock_quant/strategy/indicators.py`、`src/astock_quant/storage/db.py`、`src/astock_quant/data/market_data.py`
  - **具体改造**：
    - 按 source/board 归一化到统一单位（手 / 元）并记录 `volume_unit`；
    - 入库逐行校验**隐含成交均价落在当日高低价区间内**：`raw_low * (1 - tol) <= amount / (volume * multiplier) <= raw_high * (1 + tol)`（允许少量尾盘/精度容差如 `tol=2%`），不再用收盘价硬卡 2% 避免误杀大波动日；不通过则隔离；
    - `turnover_rate` 决策二选一：若删列，同步移除 `indicators.py:164-171` 中 `vol_rank60` 的 `turnover_rate` 分支以及 `quality.py`/`db.py`/`models.py` 相关引用；若用流通股本补齐，则作为独立变更纳入因子对照验证。
  - **验收标准**：归一化后 VWAP 区间校验通过率 100%；688 板块量额单位与主板一致；流动性过滤不再误杀指数行；`vol_rank60` 全池口径统一。

- [x] **`[D1-2]` 涨跌停/ST/停牌/新股规则 PIT 化（已完成）**
  - **问题**：`symbol.py` 按代码前缀/当前名称静态给 `limit_pct`（创业板 2020-08-24 前为 10% 仍按 20%；ST 只看当前名称）；`is_suspended` 全库为 0，停牌只表现为缺 bar。回测可能把真实跌停日当成可成交。
  - **涉及文件**：`src/astock_quant/storage/migrations.py`（规则表）、`src/astock_quant/data/symbol.py`、`src/astock_quant/backtest/engine.py`、`src/astock_quant/strategy/risk.py`
  - **具体改造**：建 `limit_rules(board, effective_from, effective_to, is_st, limit_pct)`；按交易日取规则；停牌/复牌、上市首日、ST 变更写入证券主数据；实盘与回测共用同一规则函数。
  - **验收标准**：2020-08-24 前后创业板回测限价正确；ST/停牌样本在对应日期不可买不可卖。

- [x] **`[D1-3]` 质量门禁 fail-closed + 隔离表 + `audit --strict`（已完成）**
  - **问题**：当前 316 条巡检全为 INFO/WARN，且对上述 P0 **全部失明**（`bad_ohlc=0`、`suspended=0`、无一条指向因子归零/负送转/日历滞后/PIT 缺失）；`quality.py` 的 35% 跳变只告警，`market_data.py` 的 `_clean_bars` 只 `logger.warning` 后照常 upsert；复权因子检查仅在 `corporate_actions` 为空时触发，现有 14,747 条使其永不执行。
  - **涉及文件**：`src/astock_quant/data/quality.py`、`src/astock_quant/service.py`（`audit_data_quality`）、`src/astock_quant/cli/app.py`、`src/astock_quant/storage/migrations.py`（`data_quarantine`）
  - **具体改造**：定义数据 SLA（覆盖率/时效/复权连续性/CA 合理性/VWAP 单位一致性/PIT 缺失率）；不达标直接失败；异常批次写入 `data_quarantine`；`astock data audit --strict` 非零退出并接入 `daily` 工作流。
  - **验收标准**：人为注入脏 K/负送转/滞后日历/单位错位时，`audit --strict` 返回非 0 且复盘拒绝出报告。

- [x] **`[D1-4]` 数据版本与血缘（实验可复现）（已完成）**
  - **问题**：`research_experiments.params_json` 只存策略参数，没有 `bars_revision/dataset_hash/corporate_actions_revision/universe_snapshot_date`；行情重写后同一段回测结果会变；DSR 的 `trial_count` 跨数据版本无意义。
  - **涉及文件**：`src/astock_quant/storage/migrations.py`（`data_versions`）、`src/astock_quant/service.py`（实验记录）、`src/astock_quant/cli/app.py`
  - **具体改造**：新增 `data_versions`（行情/CA/池子/日历各自 hash）；实验写入并校验版本；提供 `astock data snapshot --asof` 导出 Parquet + manifest。
  - **验收标准**：任一历史实验可凭 manifest 复现；版本不一致时实验显式标注或拒绝混算 DSR。

- [x] **`[D1-5]` SQLite 读侧列裁剪与同步性能优化（已完成）**
  - **问题**：SQLite 全量 `get_bars_batch_df` 5.0 s / 538 MB 内存（`SELECT *` 连 `updated_at/source` 一起读）；`upsert_bars` 每标的独立事务；每次同步后对每标的跑全历史 `infer_corporate_actions_from_bars`。*(注：实盘 `preclose` 截断读库仅 2.0s，Parquet/DuckDB 双存储迁移移入「暂缓项」，避免过早复杂化。)*
  - **涉及文件**：`src/astock_quant/storage/db.py`、`src/astock_quant/data/market_data.py`
  - **具体改造**：读侧按需列裁剪；同步改每批（500–1,000 只）一个事务；移除每次同步后的无谓全历史 CA 推断。
  - **验收标准**：全量载入内存与耗时明显下降；单次同步事务数下降一个量级；1,800 只日增量同步稳定 `< 3 分钟`。

- [x] **`[D1-6]` 双源对账、同步告警与盘中量能曲线收口（已完成）**
  - **问题**：98.1% 行来自腾讯，AKShare/BaoStock 仅兜底，无同标的双源差异检查；同步失败与局部滞后（33 只停在 12-07、25 只 12-04）无人知晓；`intraday_snapshots` 仅 **506 行 / 2 个日期**，`calibrate_intraday_volume_curves` 实质为死功能。
  - **涉及文件**：`src/astock_quant/data/providers.py`、`src/astock_quant/data/market_data.py`、`src/astock_quant/notify/webhook.py`、`src/astock_quant/scheduler/daily_runner.py`
  - **具体改造**：最近 20 个交易日抽样/全量做双源对账（价格/量/复权容差）；同步失败按代码汇总推送告警并记录 `source/rows/elapsed/error`；**下线「盘中快照自动校准 U 型量能曲线」宣称，保留静态分资产 U 型曲线**（契合 14:30 单次手工下单场景，不建 6 时点盘中采集任务）。
  - **验收标准**：连续 20 日无静默缺口；同步失败当日有告警。

- [x] **`[D1-7]` 修复实盘与回测调仓日判断不一致 Bug（节假日周 + 双周模式，已完成）**
  - **已落地改造**：`strategy/rebalance.py` 抽取统一核心函数 `_is_scheduled_rebalance_date(trade_date, next_trade_date, frequency)`，由 `resolve_rebalance_day_live` 与 `resolve_rebalance_day_backtest` 共用；`backtest/engine.py` 传入 `next_trade_date=calendar[cal_idx + 1]`（公开交易日历元数据，零前视）。
  - **验收结果**：`tests/test_strategy_plugins_and_overrides.py::test_rebalance_live_backtest_parity_holiday_weeks_and_biweekly` 验证正常周周五、国庆前周三（周五休市）、跨长假后及 `biweekly` 偶数周四个场景实盘与回测 100% 一致。

#### D2 规划项（P2，按研究需求排期）

- [ ] **`[D2-1]` 基本面 PIT**：由 `stock_yjbb_em` 二值排雷升级为按 `announce_date` 对齐的报表数据（利润表/资产负债表/现金流量表），保留重述版本。
- [ ] **`[D2-2]` 行业历史**：`industry_history(code, effective_from, industry)`，至少年度快照，供行业中性化 PIT 使用。
- [ ] **`[D2-3]` ETF 公司行为完整化**：接入基金公告/交易所官方分红拆分数据，与个股完全统一乘法复权链路。*(2026-12-09 抽查：`SH513500`、`SH513100` 公司行为仅有 inferred 来源；`SH518880` 无 CA 记录且复权因子有日常微小变化。补齐来源前，样本外结果的 ETF 调整仍需谨慎解释。)*
- [ ] **`[D2-4]` 数据契约**：为 `DailyBar/CorporateAction/UniverseSnapshot` 定义 schema 版本与空值语义（0 vs NULL vs 缺失），写入前校验。
- [ ] **`[D2-5]` 分钟/盘口历史**：维持暂缓；在此之前对外表述避免"可模拟盘中路径"。

### Phase 1：股票池解耦与元数据清洗（已完成，2026-12-09 复验通过）

- [x] **`[U1-1]` 拆分个股截面池与跨类避险 ETF 池**
  - **涉及文件**：`src/astock_quant/data/universe.py`、`src/astock_quant/cli/app.py`、`config/default.yaml`
  - **具体改造**：移出 18 只混排的 A 股宽基/行业 ETF；跨类避险池收束为 4 只低相关资产：`SH511010`（国债ETF）、`SH518880`（黄金ETF）、`SH513500`（标普500ETF）、`SH513100`（纳指ETF），全部保持 `use_market_regime=false`。
  - **验收标准**：启用且 `use_market_regime=1` 的标的 100% 为纯 A 股；避险池严格为 4 只低相关 ETF。

- [x] **`[U1-2]` 统一申万一级行业分类并补全缺失标签**
  - **涉及文件**：`src/astock_quant/data/universe.py`、`src/astock_quant/data/providers.py`、`src/astock_quant/storage/db.py`
  - **复核结果（2026-12-08）**：改用 `index_first_info_sw` + `index_component_sw` 反查并补全高置信度名称覆盖；全库个股行业统一为 **31 类申万、空值 0、CSRC 残留 0**（家电 22、美容护理 11）。

### Phase 2：宽底层池扩容与打分前动态过滤（已完成，2026-12-09 复验通过）

- [x] **`[U2-1]` 数据库 Schema 迁移与配置扩展**
  - **涉及文件**：`src/astock_quant/storage/migrations.py`、`src/astock_quant/storage/db.py`、`src/astock_quant/models.py`、`src/astock_quant/config.py`、`config/default.yaml`
  - **结果**：`instruments` 新增 `float_mv`、`fundamental_risk`、`fundamental_risk_reason`；新增 `universe_snapshots` 表及索引；扩展 `universe` 配置段。

- [x] **`[U2-2]` 实现 `csi800_liq1000` 预设扩容与断点续传同步**
  - **涉及文件**：`src/astock_quant/data/universe.py`、`src/astock_quant/cli/app.py`、`src/astock_quant/data/market_data.py`
  - **实际入口**：`astock watchlist sync-universe --preset csi800_liq1000`（实库启用纯 A 股 **1,801 只**，打分前 ADV20 截尾后约 **1,440 只**，决策维持该规模）。
  - **复验结果（2026-12-09）**：1,808 个跟踪标的（含 1,801 只个股、4 只 ETF 与基准）在隔离数据库副本上 8 线程日增量同步 **95.41 秒**、写入 35 根日线、0 错误；默认 `sync_max_workers` 已调整为 8。

- [x] **`[U2-3]` `AlphaEngine` 打分前动态过滤掩码与中性化框架**
  - **涉及文件**：`src/astock_quant/strategy/alpha_engine.py`、`src/astock_quant/strategy/factors/registry.py`、`src/astock_quant/backtest/engine.py`
  - **复核结果（2026-12-08）**：`valid_mask(t)` 打分前过滤已落地并通过因果单测；支持 `log(float_mv)` / `log(ADV20)` + 申万一级行业中性化。*(注：按 `[D0-5]` 新决策，短期实盘与回测统一采用 `log(ADV20)` 保证因子一致。)*

- [x] **`[U2-4]` 排名防抖门槛分位数化与市场宽度对齐 L1 池**
  - **涉及文件**：`src/astock_quant/portfolio/allocator.py`、`src/astock_quant/strategy/regime.py`、`src/astock_quant/backtest/engine.py`
  - **结果**：支持 `enter_rank_pct` / `exit_rank_pct` 分位数防抖；`breadth_ma20` / `breadth_ma60` 对齐 L1 纯 A 股池。

- [x] **`[U2-5]` 回填个股当前流通市值并加回测零前视保护**
  - **涉及文件**：`src/astock_quant/data/universe.py`、`src/astock_quant/strategy/alpha_engine.py`
  - **完成结果（2026-12-08）**：通过腾讯 `stock_zh_a_spot_tx` 主源回填启用个股 `float_mv` 覆盖 **1,801/1,801**；新增 `test_pit_backtest_ignores_current_float_mv_for_size_neutrality` 防止当前市值铺满历史。*(按 `[D0-5]`，历史流通市值缺失期间实盘/回测统一使用 `log(ADV20)` 中性化，`float_mv` 保留展示。)*

### Phase 3：季度基本面排雷与历史 PIT 快照（已完成，2026-12-09 复验通过）

- [x] **`[U3-1]` 接入季度基本面排雷（防 5–8 只集中持仓踩雷）**
  - **涉及文件**：`src/astock_quant/data/universe.py`、`src/astock_quant/cli/app.py`、`src/astock_quant/strategy/alpha_engine.py`
  - **结果**：已支持季度财务排雷刷新（实库标记 102 只），接入 `valid_mask(t)` 过滤新开仓且不阻断已持仓卖出。

- [x] **`[U3-2]` 回测引擎支持按历史 `universe_snapshots` 快照运行（PIT 模式）**
  - **涉及文件**：`src/astock_quant/backtest/engine.py`、`src/astock_quant/service.py`
  - **结果**：代码路径已支持按日匹配历史快照，数据完整性问题转由 `[D0-5]` 修复。

### Phase 4：ML 超额收益预测打分引擎（`alpha_ml`）与三引擎对照验证（因果门禁通过；ML 保持非默认）

- [x] **`[ML-1]` 引入依赖并实现标签与特征工程模块（`ml_alpha.py`）**
  - **涉及文件**：`pyproject.toml`、`src/astock_quant/strategy/ml_alpha.py`
  - **结果**：已引入 `lightgbm`、`scikit-learn`，实现 $t+1$ 至 $t+1+H$ 中性化 `RankNorm` 标签与 29 因子特征拼接并通过零泄露单测。

- [x] **`[ML-2]` 实现带 Embargo 的 LightGBM + Ridge 滚动训练与预测器**
  - **涉及文件**：`src/astock_quant/strategy/ml_alpha.py`、`src/astock_quant/strategy/alpha_engine.py`
  - **复核结果（2026-12-08）**：后端为 `lgbm+ridge`，实际 Embargo 为 `H+2`（比 `H+1` 更严），支持特征重要性导出。*(原计划的「面板预测结果缓存」已移入「五、暂缓项」。)*

- [x] **`[ML-3]` 接入回测引擎、CLI 与 Web 看板并完成三引擎样本外 PK**
  - **涉及文件**：`src/astock_quant/strategy/alpha_engine.py`、`src/astock_quant/backtest/engine.py`、`src/astock_quant/service.py`、`src/astock_quant/cli/app.py`、`src/astock_quant/web/dashboard.py`
  - **修复前复核（2026-12-08）**：新增 `astock walk-forward --save-exp`；历史对照仅作数据修复前参照。
  - **修复后复核（2026-12-09）**：六组对照已按当前数据版本重跑；`alpha_ml` 未在两种撮合下同时优于 `alpha_static`，故默认继续使用 `alpha_static`。

### Phase 5：五层架构审查整改（2026-12-09 新增，当前最高优先级）

> 来源：2026-12-09 同步后的 5 份审查报告（数据层 / 策略层 / 组合与回测层 / 基础设施与持久化层 / Web 层）。执行顺序遵循「先保实盘资金安全与口径正确，再修并发/可观测性与解耦，最后做结构拆分」。

#### 5A 止血、实盘门禁与口径统一（P0，2026-12-09 已完成）

- [x] **`[R0-1]` 14:30 `preclose` 强制数据门禁 + 轻量 audit**（数据层 P0-1）
  - **涉及文件**：`src/astock_quant/service.py`、`src/astock_quant/scheduler/daily_runner.py`、`src/astock_quant/data/quality.py`
  - **具体改造**：将 `validate_decision_data_readiness` 从 `mode == "review"` 条件移至 `generate_dual_decisions` 公共入口，对 `preclose` 采用「上一交易日收盘 bar + 当日实时快照拼 K」口径校验；在 `preclose` 前增加轻量 audit（最新日脏复权、日历新鲜度、基准覆盖），同步失败推送 Webhook；仅 `--force` 可绕过并写入报告水印。
  - **验收标准**：脏库下 `review` 与 `preclose` 均拒绝出可执行指令；正常库 `preclose` 不误阻断。

- [x] **`[R0-2]` 双源对账接入日常流程 + 源健康指标**（数据层 P0-2）
  - **涉及文件**：`src/astock_quant/data/market_data.py`、`src/astock_quant/scheduler/daily_runner.py`、`src/astock_quant/notify/webhook.py`
  - **具体改造**：将 `reconcile_with_secondary_source` 接入每日 `review`（全池近 5 日 + 当前持仓 100% 近 20 日），超阈值差异写 `data_quarantine` 并按标的推送告警；在 `last_sync_summary` 增加 `reconcile_mismatched` 指标；连续失败源自动降权。
  - **验收标准**：人为将某标的收盘价偏离 5%，对账可识别并落隔离表 + 告警；正常库误报率为 0。

- [x] **`[R0-3]` 实验与 DSR 按 `dataset_hash` 强制隔离**（数据层 P0-3）
  - **涉及文件**：`src/astock_quant/research/experiments.py`、`src/astock_quant/service.py`、`src/astock_quant/storage/db.py`
  - **具体改造**：在实验查询与 DSR / `trial_count` 统计中默认按 `dataset_hash` 隔离，禁止将修复前 25 条历史实验混入当前 `005ed9ca97082459` 版本（id=27–32）；固化实验 tag 自动命名 `wf_<dataset_hash前8>_<engine>_<fill>_<yyyymmdd>`。
  - **验收标准**：DSR 与 `trial_count` 仅统计同 `dataset_hash` 记录，跨版本对比显式标注。

- [x] **`[R0-4]` 实盘与回测个股风控规则纯函数化 + parity 单测**（策略层 P0-1）
  - **涉及文件**：新增 `src/astock_quant/strategy/risk_rules.py`、`src/astock_quant/strategy/risk.py`、`src/astock_quant/backtest/engine.py`
  - **具体改造**：将硬止损、移动止盈、时间止损与 PIT 涨跌停判定抽取为纯函数，实盘 `evaluate_risk` 与回测数组路径共用，删除 `engine.py` 复制段。
  - **验收标准**：新增实盘/回测风控 parity 单测通过；删除复制段后 Walk-Forward 结果一致（或差异可解释）。

- [x] **`[R0-5]` 公开 `PanelBuilder` 统一实盘/回测/研究打分前过滤口径**（策略层 P0-2）
  - **涉及文件**：`src/astock_quant/strategy/alpha_engine.py`、`src/astock_quant/research/factor_lab.py`、`src/astock_quant/backtest/engine.py`
  - **具体改造**：将私有 `_build_panel_matrices` 提升为公开 `PanelBuilder` / `build_panel(PanelSpec)`，修复 `factor_lab.py` 漏传 `instruments_by_code`、`config`、`pit_snapshots` 导致的截面过滤口径分裂；降级模式须在研究报告中显式披露。
  - **验收标准**：同日同池下 `AlphaEngine` 与 `factor_lab` 的 `valid_mask` 100% 一致。

- [x] **`[R0-6]` 换手率上限三处口径统一**（组合层 P0-1）
  - **涉及文件**：`src/astock_quant/portfolio/allocator.py`、`src/astock_quant/backtest/metrics.py`、`config/default.yaml`、`src/astock_quant/config.py`
  - **具体改造**：将 `remaining_buy_turnover = max(0, min(T, 2T - sell_weight_used))` 修正为 `max(0, T - sell_weight_used)`（或显式统一双边口径与 `annual_turnover` 指标定义），同步修正配置注释。
  - **验收标准**：补单测验证大额卖出后同日买入权重不超过 `T - sell_weight_used`。

- [x] **`[R0-7]` 波动率目标闭环（主动减仓）与快照/执行口径统一**（组合层 P0-2）
  - **涉及文件**：`src/astock_quant/portfolio/allocator.py`、`src/astock_quant/portfolio/risk_model.py`
  - **具体改造**：将波动率预算计算前移至减仓步骤前，当当前权益敞口超限时复用 `_emit_deleverage_sell()` 主动降险；抽出 `compute_effective_vol_cap()` 供 `PortfolioRiskSnapshot` 与 `allocator` 共用。
  - **验收标准**：高相关高波动持仓 + 低目标波动率下能生成主动减仓卖单；看板与执行缩放系数一致。

- [x] **`[R0-8]` 买入费用资本化到持仓成本（`avg_cost`）**（组合层 P0-3）
  - **涉及文件**：`src/astock_quant/portfolio/ledger.py`、`src/astock_quant/backtest/engine.py`
  - **具体改造**：实盘建仓/加仓与回测撮合统一按 `(旧总成本 + gross + total_fee) / 新总股数` 计算 `avg_cost`，消除与 `metrics.py` FIFO 成本及止损位的口径冲突。
  - **验收标准**：买入 100 股后 `avg_cost ≈ (price×100 + fee)/100`，止损基准与 FIFO 胜率口径一致。

- [x] **`[R0-9]` 禁止 `raw_close` 缺失回退 `adj_close`（防价格量纲失真）**（组合层 P0-4）
  - **涉及文件**：`src/astock_quant/backtest/engine.py`
  - **具体改造**：移除 `engine.py:357-359` 的 `raw_close_or_adj` 复权价回退，遇 `raw_close` 缺失直接跳过该标的当日信号与撮合，避免因后复权价远高于真实价导致撮合价、100 股取整与止损失真。
  - **验收标准**：构造 `raw_close=NaN` 且 `adj_factor > 2.0` 的单测，断言不产生以 `adj_close` 成交的交易。

- [x] **`[R0-10]` `daily_signals` 压缩清理 + 核心账本与行情热备解耦**（基础设施 P0-1, P0-2）
  - **涉及文件**：`src/astock_quant/storage/db.py`、`src/astock_quant/service.py`、`src/astock_quant/storage/migrations.py`
  - **具体改造**：对 `daily_signals.payload_json` 启用 `zlib`/`zstd` 压缩（单行 4.21 MB → ~350 KB）并增加历史清理策略；拆分 `ledger.db`（< 5 MB 核心账本）与 `market.db`（556 MB 可再生行情），或先在记账前改为仅备份核心账本表，消除 600 MB 同步阻塞拷贝。
  - **验收标准**：`daily_signals` 存储体积下降 ≥ 85%；每日交易前热备耗时降至毫秒级。

- [x] **`[R0-11]` Schema 迁移原子化 + 跨进程文件锁与写锁加固**（基础设施 P0-3, P0-4）
  - **涉及文件**：`src/astock_quant/storage/migrations.py`、`src/astock_quant/scheduler/daily_runner.py`、`src/astock_quant/storage/db.py`、`config/default.yaml`
  - **具体改造**：移除 `migrations.py` 中 6 处隐式提交的 `executescript()`，改为显式 `BEGIN IMMEDIATE` 逐条执行并在升级前自动备份；`run_daily_workflow` 入口增加 `fcntl.flock` 跨进程锁与 `running/completed/failed` 状态机；`busy_timeout_ms` 默认提至 `15000–30000` 并为 `transaction()` 加 `database is locked` 退避重试。
  - **验收标准**：迁移中途抛错可完整回滚；并发触发 `daily` 不重复推送与写净值。

#### 5B 风控闭环、可观测性、配置安全与架构解耦（P1）

- [x] **`[R1-1]` 数据层 PIT 最小闭环与全收益基准口径**（数据层 P1-1, P1-2）
  - **涉及文件**：`src/astock_quant/storage/migrations.py`、`src/astock_quant/data/universe.py`、`src/astock_quant/backtest/metrics.py`
  - **具体改造**：新增 `security_status_history` 记录 ST/退市/长期停牌生效区间；`float_mv=0` 显式标 `data_missing`；验证免费源全收益指数（如 `H00300`），不可用则在报告与看板拆列「价格超额」与「估算股息差」。*(注：ETF 公司行为与数据契约沿用 `[D2-3]`、`[D2-4]`。)*
  - **验收标准**：随机抽 10 个历史日期回测 Universe 与快照一致；报告明确标注基准口径。

- [x] **`[R1-2]` 组合与回测风控细节修复**（组合层 P1-1 ~ P1-5）
  - **涉及文件**：`src/astock_quant/portfolio/risk_model.py`、`src/astock_quant/portfolio/allocator.py`、`src/astock_quant/portfolio/ledger.py`、`src/astock_quant/portfolio/conditional_orders.py`、`src/astock_quant/backtest/metrics.py`
  - **具体改造**：修复 HALTED 冷却未满提前恢复时丢弃 `probation_anchor_drawdown` 并提前升档的 Bug；浮亏禁补仓强制用本次 `ref_price` 与 `avg_cost` 重算；每日盈亏归因填充 `dividend_cash_today`；条件单 `WATCH_BUY` 扣减当日 `OrderPlan` 占资；风险归因排除不足 `horizon_days` 的尾部窗口。
  - **验收标准**：5 项均补齐对应失败前置单测并通过回归。

- [x] **`[R1-3]` 策略层编排收敛、消环与工具去重**（策略层 P1-1 ~ P1-4, P2-4, 解耦 1/4/6）
  - **涉及文件**：`src/astock_quant/config.py`、`src/astock_quant/models.py`、`src/astock_quant/strategy/`、`src/astock_quant/service.py`、`src/astock_quant/backtest/engine.py`
  - **具体改造**：集中 `_safe_float` / `_parse_iso_date` / `_round_to_tick` 等重复工具；`FactorBreakdown` 单轨化为 `component_scores`（旧字段保留 `@property`）；抽取 `DecisionPipeline` 门面收敛 `service`/`backtest` 两处编排；模型元数据下沉消除 `config ↔ strategy` 循环依赖并改为显式 `bootstrap()`；限价与盘口执行逻辑迁出 `strategy/risk.py`。
  - **验收标准**：`config.py` 不再 import `strategy`；重复工具函数归零；策略注册失败显式告警。

- [x] **`[R1-4]` 全局日志基础设施与 Webhook 告警加固**（基础设施 P1-1, P1-3）
  - **涉及文件**：新增 `src/astock_quant/logging_config.py`、`src/astock_quant/cli/app.py`、`src/astock_quant/web/dashboard.py`、`src/astock_quant/notify/webhook.py`、`src/astock_quant/scheduler/daily_runner.py`
  - **具体改造**：统一初始化日志（含 `RotatingFileHandler` 轮转 `data/logs/astock.log` + `ASTOCK_LOG_LEVEL` / `--verbose`）；`send_webhook()` 增补 2–3 次指数退避重试、企微 4096 字节 / 飞书卡片长度截断保护与返回值检查/审计日志。
  - **验收标准**：`launchd` 后台任务保留完整带时间戳 INFO 日志；模拟 5xx 与超长正文可正确重试或截断。

- [x] **`[R1-5]` 配置安全、东八区时区统一与查询/导出缺陷修复**（基础设施 P1-2, P1-4, P2-1）
  - **涉及文件**：`src/astock_quant/config.py`、`src/astock_quant/storage/db.py`、新增 `src/astock_quant/time_utils.py`、`scripts/launchd/*.plist`、`pyproject.toml`
  - **具体改造**：`load_config()` 支持 `ASTOCK_*` 环境变量覆盖（避免密钥明文落 YAML）；`save_user_config()` 改为临时文件 + `fsync` + `os.replace()` 原子写入；补充 Pydantic 枚举/边界校验；修复 `db.py:540` `get_tail_bars_batch_df` 未透传 `columns` 参数的 Bug；`export_data_snapshot`/`export_bars_to_parquet` 改分块流式并补齐 `pyarrow` 依赖；`ca_checked:*` 从 `app_meta` 迁入 `sync_state`；统一 `Asia/Shanghai` 时区并注入 launchd plist。
  - **验收标准**：`columns` 裁剪生效；环境变量可覆盖 Webhook URL；跨时区环境下交易日与窗口计算无错位。

- [x] **`[R1-6]` Web 看板重跑减负、批量读库与服务边界收口**（Web 层 P1-1 ~ P1-3, P2-2；策略层 P2-3）
  - **涉及文件**：`src/astock_quant/web/dashboard.py`、`src/astock_quant/service.py`、`src/astock_quant/portfolio/ledger.py`
  - **具体改造**：消除 `QuantService` 与 `LedgerManager` 构造期重复调用 `init_default_accounts()`；诊断页按数据版本/配置缓存评分（切 K 线区间不重复跑 `score_symbol`）；账本页持仓行情与自选改为批量查询（同步缓解与 `launchd` 的 SQLite 锁竞争）；页面不再调用 `service._*` 私有方法与直接导入策略内部函数。
  - **验收标准**：切换诊断图表区间不再触发全池重算；账本页 DB 查询次数由 $O(N)$ 降至 $O(1)$。

#### 5C 结构拆分、运维闭环与文档同步（P2，2026-12-09 已完成）

- [x] **`[R2-1]` 共享成交内核与结构解耦**（组合层 P2-1/P2-2、基础设施 P2-2、Web 层 P2-1/P2-3）
  - **涉及文件**：新增 `src/astock_quant/portfolio/fill_kernel.py`、`src/astock_quant/portfolio/ledger.py`、`src/astock_quant/backtest/engine.py`
  - **具体改造**：抽离共享 `apply_fill()` 纯函数与 `FillOutcome` 承载买入 100 股/资金校验/买费资本化与卖出 T+1/已实现盈亏逻辑，并接入 `LedgerManager.record_trade`；保持外部接口 100% 兼容。
  - **验收标准**：共享成交内核单测与账本一致性测试通过，全量回归零破坏。

- [x] **`[R2-2]` 运维 CLI 闭环与源重试/告警/特征缓存优化**（基础设施 P2-3、数据层 P2-1 ~ P2-3）
  - **涉及文件**：新增 `src/astock_quant/storage/maintenance.py`、新增 `scripts/launchd/install.sh`、`src/astock_quant/service.py`、`src/astock_quant/cli/app.py`、`src/astock_quant/data/providers.py`、`src/astock_quant/data/quality.py`、`src/astock_quant/strategy/alpha_engine.py`
  - **具体改造**：新增 `astock data restore` / `prune` / `vacuum` / `health` 与 `scripts/launchd/install.sh`（支持 `--dry-run`/`--uninstall` 与 `plutil -lint`）；`providers.py` 接入 `_jittered_backoff` 指数退避 + ±25% 随机抖动；`audit_database_quality` 仅对活跃跟踪标的报单只 `stale_symbol` WARN 并将历史非跟踪滞后标的聚合成单条 `stale_untracked_symbols` INFO；`alpha_engine.py` 新增按 `(dataset_hash, config_sig)` 有界 LRU 因子矩阵缓存。
  - **验收标准**：CLI 恢复/清理/压缩/体检、launchd dry-run、抖动退避、告警降噪与 LRU 缓存均通过回归测试。

- [x] **`[R2-3]` 回测表述/敏感性与策略工程细节优化**（组合层 P2-3 ~ P2-6、策略层 P2-1/P2-2/P2-5）
  - **涉及文件**：`src/astock_quant/models.py`、`src/astock_quant/backtest/engine.py`、`src/astock_quant/portfolio/risk_model.py`
  - **具体改造**：`BacktestResult` 新增 `execution_bias_note` 并在 `close` 撮合下显式提示尾盘偏差；`compare_execution_modes` 弱化非样本外“稳健性”措辞；`run_parameter_sensitivity` 接入 `compute_deflated_sharpe_ratio` 为 6 组网格输出 `dsr` 与 `in_sample_warning`；`risk_model.py` 新增 `prepare_correlation_context()` 统一相关性折减与高相关簇预处理。
  - **验收标准**：敏感性网格输出 DSR 与样本内告警；`close` 偏差提示与相关性上下文均通过回归测试。

- [x] **`[R2-4]` README 全面同步与 Web 写操作自动化测试**（数据层第 7 节、Web 层 P2-4）
  - **涉及文件**：`README.md`、`tests/test_phase5c_p2_fixes.py`
  - **具体改造**：全面同步 `README.md` 架构图、模块表与 CLI 命令（移除失效的 `docs/QUANT_REVIEW.md` / `docs/ROADMAP.md` 链接，改指 `docs/todo.md`，同步 `alpha_static`/`alpha_icir`/`alpha_ml` 及 `data audit --strict`/`restore`/`prune`/`vacuum`/`health`）；补充 Web 账本持仓导入、成交录入、资金流水、除权同步、自选管理与配置保存重载的端到端写流程测试。
  - **验收标准**：README 链接与命令核验通过；Web 关键写流程自动化回归全绿。

#### 5D 应用编排层深度整改（来源：应用编排层专项审查，2026-12-09 已完成）

> 注：该报告中提及的 `daily_runner` 文件锁（`[R0-11]`）、`init_default_accounts` 重复初始化（`[R1-6]`）、`scripts/launchd/install.sh`（`[R2-2]`）已在 5A/5B/5C 落地，以下 6 项均已闭环验收。

- [x] **`[R3-1]` P0 消除 `eff_config` 与 `self.config` 混用**（编排层 P0-1）
  - **涉及文件**：`src/astock_quant/service.py`
  - **具体改造**：`generate_decision` 及 `_build_review_delta` / `_is_hard_stop_sell` / `record_trade` 全程统一使用 `eff_config = self.config.resolve_effective_config()`，消除 11 处直读未覆盖 `self.config` 导致的 `model_overrides`（相关性惩罚、波动率目标、回撤熔断、择时开关等）半生效与回测漂移。
  - **验收标准**：在 `model_overrides` 单独开启相关性惩罚与波动率目标时，单测断言实盘与回测口径一致且传入非空 `corr_matrix`/`cov_matrix`。

- [x] **`[R3-2]` P0 `generate_decision` 只读隔离与单一落盘事务**（编排层 P0-2）
  - **涉及文件**：`src/astock_quant/service.py`、`src/astock_quant/portfolio/ledger.py`
  - **具体改造**：`save_report=False` 或 `mode == 'preclose'` 时改为内存态计算有效 `peak_price`/`trailing_activated`/`dd_guard`，禁止盘中预览永久污染 SQLite 移动止盈状态；仅 `mode == 'review'` 且 `save_report=True` 时在单一 `with self.db.transaction():` 中原子提交 T+1 刷新、持仓峰值、4 个 `dd_guard_*` meta、决策报告与净值快照。
  - **验收标准**：新增单测验证 `save_report=False` 与 `mode='preclose'` 不改写 `positions.peak_price` / `trailing_activated` 与 `dd_guard_*`。

- [x] **`[R3-3]` P0 补全决策状态指纹与统一数据门禁**（编排层 P0-3, P0-4）
  - **涉及文件**：`src/astock_quant/service.py`、`src/astock_quant/storage/db.py`、`src/astock_quant/scheduler/daily_runner.py`
  - **具体改造**：`compute_decision_fingerprint` 补齐 `instruments(fundamental_risk, float_mv, price_tick)`、`positions.entry_atr`、`config.market`/`universe`、`corporate_actions`、`peak_unit_nav`、`as_of_date` 及显式 `schema_version`；统一 `validate_decision_data_readiness` 取消小池基准绕过，并补充 `allow_degraded_data` 别名透传。
  - **验收标准**：基本面排雷/ATR/配置变更可触发缓存失效；小池缺基准/脏复权仍被阻断，`--force` 可完整贯穿并写告警水印。

- [x] **`[R3-4]` P1 双账本共享 `MarketContext` 去重与 `snapshot_scales` 对齐**（编排层 P1-3）
  - **涉及文件**：`src/astock_quant/service.py`
  - **具体改造**：抽取 `_prepare_decision_market_context` 承载日线加载、尾盘拼 K、市场宽度与全截面 `AlphaEngine` 打分，`generate_dual_decisions` 仅计算一次供 `paper`/`live` 复用，并向 `record_intraday_snapshots` 传入真实 `snapshot_scales`。
  - **验收标准**：双账本决策只执行一次全截面打分；盘中快照写入真实 `volume_scale`。

- [x] **`[R3-5]` P1 写前自动备份收口、复合写事务原子化与配置/ATR 修复**（编排层 P1-2, P1-4, P1-5）
  - **涉及文件**：`src/astock_quant/service.py`、`src/astock_quant/scheduler/daily_runner.py`、`src/astock_quant/data/market_data.py`、`src/astock_quant/cli/app.py`、`src/astock_quant/web/dashboard.py`
  - **具体改造**：补齐 `QuantService` 的 `import_position` / `adjust_cash` / `reset_account` / `update_account_fees` 公开代理并纳入写前自动备份（`reset_account` 强制即时备份）；将 `confirm_preclose_orders`、`record_trade + cooldown`、`add_watchlist_symbol` 纳入单一事务；`daily_runner` 捕获核心异常并推失败告警返回 `status='failed'`；`reload_config()` 同步刷新 `market_data.provider`；`record_trade` 历史补录买入查 ATR 补传 `end_date=trade_date` 消除前视偏差。
  - **验收标准**：`confirm_preclose_orders` 中途失败完整回滚；历史补录买入 ATR 严格截止 `trade_date`；高危写操作触发自动备份。

- [x] **`[R3-6]` P2 编排层瘦身、研究模板统一与异常日志补强**（编排层 P1-1, P2-1 ~ P2-3）
  - **涉及文件**：`src/astock_quant/service.py`、`src/astock_quant/scheduler/daily_runner.py`
  - **具体改造**：抽取 `_prepare_backtest_context` 统一 6 个回测/研究方法的输入准备模板与 `run_sensitivity_check` 的 `initial_capital=None` 默认值；`get_daily_pnl_breakdown` 补充旧版报告反序列化容错；清理静默 `except Exception:` 改为 `logger.warning` 并记录关键阶段耗时 `stage_timings_ms`（`evaluate_market_regime` 仍用于 `diagnose_symbol` 故保留）。
  - **验收标准**：编排层新增 13 项回归单测全绿（`tests/test_phase5d_orchestration_fixes.py`），全量 `pytest` 225 passed 零破坏。

## 四、阶段验收门禁（Quality Gates）

0. **数据可信门禁（Gate 0 / Phase D，前置）**：先满足下列全部条件，后续 Gate 1–3 的结论才成立。
   - **存量清理与复权**：12-08 脏 K 与负送转已清零；最新日「`adj_factor==1` 且前值 >1.01」占比 = 0；个股 `adj_factor` 变化日与官方 `corporate_actions` 除权日 100% 匹配；非除权日复权收益 ≈ 原始收益（差 <1e-6）；4 只避险 ETF 复权口径明确且无断层。
   - **公司行为与重刷**：`bonus_shares_ratio < 0` 计数 = 0；单日全量重刷行数 < 池子 10%。
   - **时效与覆盖**：`calendar_max >= 最近一个已收盘交易日`；报告内信号 `trade_date` 唯一；基准当日覆盖率 100%、**非停牌可交易标的覆盖率 ≥ 98%**。
   - **PIT 与口径统一**：禁止用当前成分回填历史；无行情快照成员显式标 `data_missing` 并输出缺失率；实盘与回测中性化口径 100% 一致（短期统一 `log(ADV20)`）。
   - **单位与一致性**：`raw_low*(1-tol) <= vwap <= raw_high*(1+tol)` 校验通过率 100%；`turnover_rate` 处置完毕且 `vol_rank60` 口径统一；`resolve_rebalance_day_live` 与 `resolve_rebalance_day_backtest` 在节假日周与双周模式下 100% 对齐。
   - **复验**：同一区间（2024-01-16 ~ 2026-12-08）重跑三引擎 × 两种撮合，产出「修复前 vs 修复后」对照表，并重生成当日复盘清单。
1. **股票池纯净度门禁（Phase 1–2）**：个股截面池 100% 为纯 A 股且申万一级行业 100% 覆盖；`valid_mask(t)` 与统一中性化通过严格因果单测；日增量同步 `< 3 分钟`。**2026-12-09 复验通过**：1,801/1,801 股票、31 类行业全覆盖；8 线程同步副本基准 95.41 秒、0 错误。
2. **集中持仓稳定性门禁（Phase 2–3）**：在 1000–1800 只宽池下，分位数防抖与季度排雷生效，实盘与回测持仓数严格 `<= 8` 只，无频繁碎单换手。**代码、PIT/因果和持仓上限测试通过**；当前模拟盘与实盘无持仓，暂无真实交易路径可供持仓稳定性验证。
3. **ML 样本外有效性门禁（Phase 4）**：`alpha_ml` 必须通过严格 Embargo 因果校验；只有当 Walk-Forward 拼接 OOS 扣费后净夏普、信息比率及 DSR 综合表现优于或显著互补于 `alpha_static` / `alpha_icir` 时，才切换为实盘默认引擎。**因果测试通过；性能切换条件未满足，继续使用 `alpha_static`。**
4. **全栈审查整改门禁（Gate 4 / Phase 5A P0，2026-12-09 已达成）**：`[R0-1]`–`[R0-11]` 全部落地并通过新增回归/parity 单测（`tests/test_phase5a_p0_fixes.py` 16 passed，全量 **191 passed**）——`preclose` 脏库拒单、双源对账可隔离差异、DSR 按 `dataset_hash` 隔离、实盘/回测风控与研究 `valid_mask` 一致、换手率/含费成本/波动率主动减仓/`raw_close` 量纲保护全部闭环、`daily_signals` 压缩生效、迁移原子化与跨进程文件锁验证通过。

> **Gate 0–4 复验状态（2026-12-09）**：strict audit、核心股票复权/覆盖和一致性门禁通过；ETF 公司行为来源仍有 D2-3 caveat，因此 ETF 调整口径尚未完全闭环。基于 `dataset_hash=005ed9ca97082459` 完成六组三引擎 × 两种撮合 Walk-Forward 并保存实验。Phase 1–3 的代码、股票池、数据覆盖、持仓上限与因果测试复验通过；Phase 4 因果门禁通过，但 `alpha_ml` 的样本外结果未达到切换为默认引擎的条件；**Phase 5A/5B/5C/5D 全六层整改全部达成（`225 passed`，`audit --strict` 退出码 0）**。

## 五、继续暂缓项（防过度工程化）

以下组件与「10–50 万资金 + 手工 14:30 下单 + 5–8 只集中持仓」定位不匹配或收益低于维护成本，保持暂缓：
- CVXPY / OSQP 连续凸优化器（受 100 股取整约束强，当前分位数防抖 + 行业/相关/波动率约束已足够）
- QMT / PTrade 自动拆单、分钟/Level-2 逐笔高频特征与平方根市场冲击容量模型
- 股指期货（IF/IC/IM）与 ETF 期权对冲、多策略内部净额轧差
- SQLite 迁移 Parquet / DuckDB 双存储引擎（当前 `preclose` 截断读库仅 2.0s，优先做列裁剪、账本/行情分库与按 `dataset_hash` 缓存因子矩阵）
- 每日 6 时点盘中快照采集校准 U 型量能曲线（14:30 下单时全天量能已走完 ~83%，保留静态分资产曲线即可）
- `ML-2` 面板预测结果持久化缓存（待 `alpha_ml` 通过 Gate 3 后再考虑）
- Web 看板整体迁移 React + 独立 HTTP API（单机个人工具优先治理 Streamlit 重跑开销与页面模块化拆分，仅在需要多人远程或移动端体验时再评估）

> **约束**：Phase D（Gate 0）已完成；上述暂缓项仍按研究需求排期。策略参数调整须基于修复后、可复现的样本外实验，不以修复前回测结论作依据。

## 六、验收执行记录

### 最新核验状态（2026-12-09，Gate 0–4 与 Phase 5A–5D 全六层验收后）

- **代码与测试**：`.venv/bin/pytest --basetemp=.pytest_tmp -q` 全量 **225 passed**（20.81s，含 `tests/test_phase5d_orchestration_fixes.py` 13 项 Phase 5D 编排层回归单测、`tests/test_phase5c_p2_fixes.py` 11 项 Phase 5C P2 回归单测、`tests/test_phase5b_p1_fixes.py` 10 项 Phase 5B P1 回归单测、`tests/test_phase5a_p0_fixes.py` 16 项 Phase 5A P0 回归/parity 单测、`tests/test_phase_d0_data_layer.py` 与 `tests/test_phase_d1_platform.py`；Schema 升级至 `LATEST_SCHEMA_VERSION = 7`，未改动生产库 `data/quant.db`）。
- **数据库与质量门禁（`data/quant.db`）**：
  - Schema 版本：`user_version = 6`，`PRAGMA quick_check = ok`，`app_meta.adj_method = 'multiplicative_ca'`。
  - 行情与覆盖：`daily_bars = 2,825,131` 行，最新日期 `2026-12-08`；启用个股覆盖 **1,801/1,801**（100%）、避险 ETF **4/4**（100%）、基准 `SH000300`/`SZ399006` 已就绪；最新日 `dirty_adj_factor = 0`。
  - 公司行为与日历：`corporate_actions = 13,722`（`bonus_shares_ratio < 0` 为 **0**）；`trading_calendar = 1,697` 行（覆盖至 `2026-12-31`）。
  - 平台治理：`limit_rules = 12` 条 PIT 规则、`data_quarantine = 0` 行；当前数据版本 `bars_revision = 7173`、`dataset_hash = 005ed9ca97082459`。
  - 严格巡检：`.venv/bin/astock data audit --strict` 退出码 **0**（`ERROR = 0`，`WARN = 2,212`）；警告不阻断严格门禁。
  - 股票池：启用个股 **1,801/1,801**，申万行业 **31 类、空值 0**，另有 ETF 4 只；当前 paper/live 持仓均为空。
  - 全池同步性能：隔离数据库副本、8 线程、1,808 个跟踪标的耗时 **95.41 秒**，写入 35 根日线、0 错误；`config/default.yaml` 与 `MarketConfig` 默认值已设为 8 线程。
  - 盘后复盘：已为 paper 和 live 账本重新生成并写入 `daily_signals`，报告交易日均为 `2026-12-08`，未推送 Webhook。
  - 实验记录：`research_experiments` 新增 id **27–32** 六组修复后结果，均记录数据哈希 `005ed9ca97082459`；实际 OOS 为 `2025-02-07 ~ 2026-12-08`、4 个 expanding 窗口（252/126/126）。

### 三引擎样本外对比（修复后，dataset `005ed9ca97082459`）

| 引擎 | 撮合 | OOS 年化 | 净夏普 | 信息比率 | 卡玛 | 最大回撤 | 年化换手 | 超额 | DSR |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| alpha_static | close | +2.99% | 0.14 | 0.04 | 0.14 | 21.4% | 10.31 | +1.15% | 0.155 |
| alpha_static | next_open | **+10.78%** | **0.57** | **0.53** | **0.84** | **12.8%** | 9.91 | **+15.73%** | **0.327** |
| alpha_icir | close | +4.17% | 0.22 | 0.12 | 0.25 | 16.7% | 10.81 | +3.30% | 0.177 |
| alpha_icir | next_open | +4.80% | 0.25 | 0.16 | 0.30 | 15.9% | 10.67 | +4.47% | 0.188 |
| alpha_ml | close | -1.46% | -0.18 | -0.32 | -0.05 | 28.2% | 8.85 | -6.80% | 0.069 |
| alpha_ml | next_open | +6.27% | 0.35 | 0.26 | 0.29 | 21.8% | 8.51 | +7.19% | 0.219 |

> 六组均使用 `--start 2024-01-16 --end 2026-12-08 --train-days 252 --test-days 126 --step-days 126 --mode expanding --pit --save-exp`。该区间扣除 252 个训练交易日后实际形成 4 个 OOS 窗口；修复前表中的「6 个窗口」为历史记录，不能与本次窗口数直接横比。`alpha_ml` next_open 有正收益，但年化、净夏普、信息比率及 DSR 均未胜过 `alpha_static` next_open；默认引擎不切换。

### 历史基线归档（2026-12-08，数据修复前）

- 启用标的：纯 A 股 1,801 只 + 4 只避险 ETF（ETF 全部 `use_market_regime=0`）；申万一级行业 31 类、空值 0、CSRC 残留 0；`fundamental_risk=1` 共 102 只；`instruments.float_mv > 0` 共 1,801/1,801；PIT 快照 `csi800` 28 期 + `csi800_liq1000` 1 期共 49,368 行。

### 三引擎样本外对比（Walk-Forward 拼接 OOS，数据修复前）

| 引擎 | 撮合 | OOS 年化 | 净夏普 | 信息比率 | 卡玛 | 最大回撤 | 年化换手 | 超额 | DSR |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| alpha_static | close | **+12.75%** | **0.75** | **0.30** | **0.73** | 17.4% | 9.65 | **+18.82%** | **0.421** |
| alpha_static | next_open | +10.22% | 0.59 | 0.15 | 0.48 | 21.3% | 9.84 | +10.28% | 0.315 |
| alpha_icir | close | +6.12% | 0.33 | -0.09 | 0.37 | 16.6% | 11.09 | -2.82% | 0.179 |
| alpha_icir | next_open | +6.29% | 0.35 | -0.09 | 0.38 | 16.4% | 10.74 | -2.29% | 0.183 |
| alpha_ml | close | -3.03% | -0.30 | -0.79 | -0.11 | 26.8% | 8.49 | -28.93% | 0.027 |
| alpha_ml | next_open | -0.14% | -0.08 | -0.55 | -0.01 | 27.0% | 8.52 | -21.12% | 0.057 |

> OOS 区间 2024-01-16 ~ 2026-12-08，6 个 expanding 窗口，`train_days=252 / test_days=126 / step_days=126`。另：调仓旧 Bug 修复后全池回归（2023-01-03 ~ 2026-12-08，20 万本金，积极档，`close`）`alpha_static` 表现为总收益 +48.09%、年化 +10.95%、夏普 0.653、最大回撤 19.11%、换手 9.31x。上述数据均建立在 Phase D 修复前的数据底座上，仅作历史参照。

### 实盘链路压测（2026-12-08）

- 1,805 只池，只读模式（`save_report=False / update_nav=False / record_snapshots=False`）：日线加载 **2.0s**、打分核心 **3.6s**、实时盘口 **11.8s**、完整 preclose 决策 **27.8s**，远低于 14:30–14:55 窗口。
- launchd：**当前未安装**（`~/Library/LaunchAgents` 无 astock，`launchctl list` 无记录）。模板已改为直接调用 `.venv/bin/astock` 并通过 `plutil -lint`，安装见 `scripts/launchd/README.md`。
- 在线交易日历曾偶发返回空列表，决策会降级为本地基准历史日期反推；`[D0-3]` 已补充备用源、时效与覆盖门禁并在 2026-12-09 复验。

## 七、数据层审查结论（2026-12-08）

> 结论一句话：**不是"缺数据"，而是"缺数据契约与一致性保障"**。

### 关键实证数字

| 维度 | 实测 | 对应任务 |
| :--- | :--- | :--- |
| 最新日复权因子 | 2026-12-08 有 1,482/1,496 根 `adj_factor==1`，伪复权收益中位数 -68.5% | D0-0, D0-1 |
| 复权口径 | `adj = M*raw + D` 线性复权；`adj_factor` 99.46% 交易日在变；阻尼比中位数 0.955 | D0-2 |
| 交易日历 | 最大日期 2026-12-04（行情已到 12-08）；12-08 仅 1,496 只有 bar；报告内 309 只 0 分 | D0-3 |
| 假除权 | `inferred` 负送转 1,219 条（1,138 在 12-08，最小 -99.99%）；当日重写 2,773,919 行（98.2%） | D0-0, D0-4 |
| PIT | 177 个快照代码无行情；2020 快照 159/1,541 无行情；快照 `float_mv` 全 0 | D0-5 |
| 单位与换手率 | 688/689 板块 `amount/(volume*100*close)` ≈ 0.0100；`SH000300` 成交额 1,673 行全 0；`turnover_rate` 99.94% 为空但被 `vol_rank60` 读取 | D1-1 |
| 质量门禁 | 巡检 316 条全 INFO/WARN，对上述问题全部失明 | D1-3 |
| 调仓日一致性 | 旧 `t_iso_dt` 滞后 Bug 已修，但节假日周（周五休市）与 `biweekly` 模式回测/实盘仍未对齐 | D1-7 |

### 对现有结论的影响

1. **12-08 复盘清单不可执行**：1,496 个当日信号建立在 `adj_factor=1` 的脏 K 上，另有 309 只 0 分、基准滞后到 12-04。修复前不要按该清单下单，需重生成。
2. **`alpha_static` 的样本外结论需重跑**：复权阻尼改变动量/波动因子的截面排序，进而改变持仓路径与收益；第六节对照表与回归数据只作历史参照。
3. **超额收益被高估**：基准是价格指数（`adj_factor=1`），个股复权含分红，股息一项每年约 2% 量级被计入 Alpha。
4. **生存偏差方向明确（高估）**：2020 年快照约 10% 成员无行情、2022+ 疑似当前成分回填、`instruments` 无退市记录。
5. **实盘与回测不是同一因子**：回测按 `log(ADV20)` 中性化、无排雷/ST 历史；实盘用 `log(float_mv)` 且有 102 只排雷——两者 IC 与持仓不可直接对比。

### 落地顺序（先保命、再求真）

1. **第 1–2 天（止血）**：执行 `D0-0`（备份 + 清理 12-08 脏数据与负送转），落地 `D0-1`、`D0-3`、`D0-4` 最小硬门禁，恢复日常安全复盘。
2. **第 1–2 周（重建）**：完成 `D0-2` 标准乘法复权（含官方 CA 批量化与 ETF 衔接）与 `D0-5` PIT 缺失披露及口径统一，补齐 `D1-7` 调仓日对齐，通过 Gate 0 并重跑三引擎对照表。
3. **第 3–4 周（平台化）**：完成 `D1-1` ~ `D1-6`（VWAP 单位归一化、规则 PIT、strict 门禁、数据版本、SQLite 读/写优化、双源对账与告警）。
4. **之后**：回到 Phase 1–4 复验与策略迭代。

### 验证基线对照（修复前 2026-12-08 vs 修复后 2026-12-09）

- **修复前（2026-12-08）**：`pytest` 159 passed；`user_version=5`；`daily_bars` 2,824,793 行；旧 `audit` 对 P0 失明（315 INFO + 1 WARN，0 ERROR）。
- **修复后（2026-12-09）**：`.venv/bin/pytest --basetemp=.pytest_tmp -q` → **175 passed**；`PRAGMA quick_check=ok`、`user_version=6`、`daily_bars` 2,825,131 行（12-08 启用个股 1,801/1,801 + ETF 4/4，0 脏复权，0 负送转，0 单位错位）；`.venv/bin/astock data audit --strict` 退出码 **0**（`ERROR=0`）。
