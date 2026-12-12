# AStock Quant 路线图与待办（v11）

- **更新日期**：2026-12-10
- **文档说明**：已将原 `/docs` 下的 `todo.md`、`optimization.md`、`universe-optimization.md` 与 `prismquant-architecture-takeaways.md` 统一整合至此，作为唯一路线图与待办入口；已完成项归档至第四节，过时基线已替换为 2026-12-10 清理后的零告警基线。
- **系统定位**：个人 A 股纯多头日频研究 + 双账本（`paper` 20 万 / `live` 10 万，适用 10 万–50 万 RMB）+ 14:30–14:55 尾盘人工执行（1,800 纯 A 股 + 4 跨类避险 ETF，持仓 Top 5–8，默认引擎 `alpha_static_pit`）。
- **当前进度**：前期基线、Phase D（D0/D1）、Phase 1–4、Phase 5（5A–5D）、Phase 6（Web 前后台与发布治理）、Phase 7（模块化、提速与事件排雷）、Phase 8（P0–P2 交易规则、回测真实性与实盘闭环）及 D2 的 `[D2-1]`/`[D2-2]` 已完成；当前重点转向剩余回测真实性缺口、研究发布证据链与大池参数适配。

---

## 一、当前待办清单

### P0：回测真实性、规则核实与风控复盘

- [~] **退市历史补录、长期停牌估值与退市清算压力情景**（引擎侧已于 2026-12-11 完成，余历史退市股在线日线补录）
  - **已完成**：在 `backtest/engine.py` 落地退市清算折价压力情景（`delist_liquidation_haircut`，opt-in）、长期停牌估值统计（`long_suspended_position_days`）、跨日卖单优先级（`硬止损 > 续挂卖单 > 信号反转`）与 TTL 过期计数，单测覆盖通过。
  - **待补齐**：历史退市股在线日线与 `delist_date` 补录（当前实库 `instruments.delist_date` 为 0 条）及 `universe_snapshots` 联动重建。

- [x] **中性撮合基准、成交量约束与滑点压力校准**（2026-12-11 完成；待 L5 浸泡积累盘口快照后再做分板块滑点微调）
  - **已完成**：核实 `daily_bars.volume` 为手（100 股）；新增严格因果全日 `next_vwap` 撮合基准（显式标注全日近似非 14:35–14:50 分钟 VWAP）、单日成交量参与率上限与按 `LotRule` 部分成交（与未成交卖单续挂协同）；补跑 `v3` 11 年 `0.5x–5.0x` 滑点压力曲线（盈亏平衡倍数 `> 5.0x`）与 4Y/11Y `close / next_open / next_vwap / vol_cap+carryover` 对照。

- [ ] **盘中止损阈值与触发逻辑复盘**
  - **背景**：2016–2026 干净基线对照显示，开启盘中止损在 `close`（年化 `+9.41% → +7.35%`，MaxDD `16.74% → 21.72%`）与 `next_open`（年化 `+11.29% → +6.46%`，MaxDD `19.58% → 22.56%`）两种模式下均同时拉低收益并扩大回撤。
  - **要点**：排查止损触发频率、假突破洗出与再入场摩擦，确认是否调整阈值、改为收盘/ATR 触发或默认关闭。

- [x] **科创板及主板 ST 规则的日期化核实与更新**（2026-12-11 完成）
  - **已完成**：核实沪深北交易所 2026-04-24 修订——主板 ST/*ST 自 `2026-07-06` 起由 5% 调至 10%，已通过 Schema v11 迁移按生效日切分 `limit_rules` 并同步 `symbol.py` 与引擎快路径；核实科创板 `200+1`（上交所 2026 修订 Art. 6.7）自 `2019-07-22` 起未变；单测覆盖新旧切换日与迁移幂等性。

- [ ] **回测口径纠偏与收益/显著性归因**
  - **口径纠偏**：统一检查 README、todo 与报告表述，在仅有日线 `close`/`next_open` 时不得声称“14:30 分钟截面对齐”或“严格分钟级无未来函数”，改为明确披露日线近似与撮合模式差异。
  - **归因与检验**：分拆佣金、印花税、过户费、滑点、红利税及漏单/部分成交统计；单次报告模式可选启用 Barra 风格与行业/Brinson 归因（批量搜索默认关闭）；补充 Moving Block Bootstrap 区间与 Sharpe>0 概率，策略变体足够多且样本覆盖跨牛熊 PIT 后再评估 CSCV/PBO（不把统计门槛替代样本质量与经济逻辑判断）。

### P1：实盘闭环、研究发布治理与宽池适配

- [x] **[D2-3] ETF 官方公司行为完整化**（2026-12-11 完成）
  - **已完成**：在 `data/corporate_actions.py` 接入东方财富 F10（`fundf10.eastmoney.com/fhsp_<digits>.html`）作为 ETF 官方分红/拆分主源，并修复停牌折算日向首个复牌交易日（`<= +7d`）自动对齐；同时修复了新浪 `fund_etf_dividend_sina` 返回**累计分红**导致 `SH511010` 金额偏大的隐蔽缺陷。
  - **实库核验**（`astock watchlist sync-etf-ca`，0 失败）：`SH511010` 7 条真实逐次现金分红（`0.28 / 1.00 / 1.45 / 0.6542 / 0.5715 / 0.8144 / 0.6204`）、`SH513100` 1 条官方拆分（`2022-01-13` 停牌折算 `1:5` → `2022-01-14` 复牌除权 `bonus_shares_ratio=+4.0`）、`SH513500` 1 条官方拆分（`2022-03-29` 停牌折算 `1:2` → `2022-03-30` 复牌除权 `bonus_shares_ratio=+1.0`）、`SH518880` 2015 年以来 0 次分红/拆分（2013-07-24 上市前折算 `-0.6224` 已由边界守卫拦截）。

- [x] **多策略参数与版本线完全隔离（Schema v12）**（2026-12-11 完成）
  - **已完成**：升级 SQLite Schema v11 → v12（无损原子迁移并保留原 `v1`/`v2`/`v3` 与 `alpha_static_pit@r12` 草稿），为每个已注册策略（`alpha_static_pit`、`alpha_static`、`alpha_ml`）建立完全独立的配置草稿（`config_drafts`）、发布版本线（`UNIQUE(strategy_key, version_tag)`）、审计日志与生效指针（`active_release_id:<strategy_key>` + 全局 `active_strategy_key`）；同步打通 `ReleaseRepository`、`QuantService`、异步任务、CLI 研究命令、FastAPI `/api/admin/strategies` 及 React 后台「策略版本线切换栏 + 一键设为线上生产策略」与分策略草稿股票池管理。

- [x] **多模拟盘独立策略验证与可选自动入账（Schema v13）**（2026-12-12 完成）
  - **已完成**：升级 SQLite Schema v12 → v13（无损原子迁移并保留 `v3` 与 `alpha_static_pit@r12` 草稿），在 `accounts` 新增 `account_type`、`strategy_key`、`release_id`、`profile_name`、`auto_fill_mode`（`manual` / `preclose_ref` / `review_close`）与 `status`（`active` / `archived`），并强制锁定 `live` 实盘仅限人工确认与活跃状态；后端打通多模拟盘 CRUD、按绑定策略分组生成决策（跨组共享一次实时报价）、幂等自动入账（`preclose_ref` 盘中预览不触发、`review_close` 自动刷新净值）与跨盘横向对比接口；前端在前台增加多模拟盘动态切换与自动入账标识，在后台「账本运维」落地多模拟盘策略验证、自动入账模式切换与净值/回撤/浸泡天数对比面板。后端全量 `331 passed`，前端 `25 passed` 且 `vite build` 通过。

- [x] **独立 `alpha_ml` 策略线研究升级与 `v2` 发布（绑定 `paper_ml`，不触碰生产 `alpha_static_pit@v3`）**（2026-12-12 完成）
  - **已完成**：在 `ml_alpha.py` 与 `ml_alpha_model.py` 新增严格因果 20 日波动率标准化标签（`ml_vol_adjust_label=True`）、按训练样本量缩放的 Ridge 正则化（`ml_ridge_alpha_per_row=0.5`）、统一 `reg_sample_w` 均值归一化（确保 `sklearn.Ridge` 与 `_NumpyRidge` 数值等价）、纯 Ridge 特征权重输出及 `ml_feature_subset="core_active_pit"`（10 active 量价 + 7 PIT 基本面）；同时修复 `research_service.py` 回测链路未像 `decision_service.py` 那样为 `alpha_ml` 自动加载 `pit_financials` 的实盘-回测口径差异。
  - **实测验证（2016–2026 含 258 只退市股 PIT 实库，零 monkeypatch）**：`alpha_ml@v2`（`h=20`, `win=1000`, `hl=500`, `lgbm_weight=0.0`, `core_active_pit`, `vol_adj`, `alpha_per_row=0.5`）在 4 组执行与风控配置下全部转正且 `next_open >= close`：`close/agg` 年化 `+2.98%`（MDD `28.7%`、OOS22–26 `+5.81%`、4Y23–26 `+12.13%` / Sharpe `0.91`）、`next_open/agg` `+3.14%`（4Y `+5.55%`）、`close/bal` `+1.85%`（MDD `26.3%`）、`next_open/bal` `+5.53%`（Sharpe `0.35`、MDD `26.6%`、Calmar `0.21`、4Y `+10.15%` / Sharpe `0.98`）；复合风格择时（`COMP_40_30_30`）在 3/4 组合劣化，按 Fail-Closed 拒收。
  - **发布与模拟盘绑定**：已在独立 `alpha_ml` 策略线发布为 `alpha_ml@v2`（`active_release_id:alpha_ml=5`），`paper_ml` 模拟盘（`strategy_key='alpha_ml'`, `auto_fill_mode='preclose_ref'`, 初始资金 20 万）自动切换至 `alpha_ml@v2` 进入 L5 浸泡观察；全局生产策略 `alpha_static_pit@v3`（`live`/`paper`）与 `alpha_static@v1`（`paper_static`）保持原样未改动。

- [x] **研究证据包与配置发布版本关联**（已落地并核验完成）
  - **已完成**：`research/evidence_pack.py`（`ReleaseEvidencePack`、`build_release_evidence_pack`、`evaluate_l5_gate`、`collect_paper_soak_summary`、`compute_release_content_hash`）与 `storage/releases.py`、`astock release-l5` 已打通候选配置 `content_hash`、实验 ID、`dataset_hash`、Walk-Forward/DSR、纸面账本浸泡诊断与逐项发布门禁阻断，支持 JSON/Markdown 导出且全流程只读不改生产配置。

- [x] **大池排名防抖门槛切换为分位数口径**（已落地并核验完成）
  - **已完成**：生产激活配置 `v3` 已切换为大池分位数防抖门槛（`enter_rank_pct: 0.015` / `exit_rank_pct: 0.25`），`config/default.yaml` 保留 `null` 默认值以兼容旧小池回归测试。

- [x] **报价时间差监控与个股量能校准**（2026-12-11 完成）
  - **已完成**：在 `data/market_data.py` 实现严格因果（`< as_of_date`）个股近 20 日 `14:30` 累计量能占比校准（样本 `<10` 回退资产类别 U 型曲线并标注 `degraded=True`）并接入 `stitch_realtime_bar()`；在 `RealtimeQuote` 新增本地批次抓取时间戳 `fetch_ts`（保留供应商 `quote_time`），于 `TencentHttpProvider`/`SinaQuoteProvider` 分批打标并在 `MarketDataService.summarize_quote_fetch_span()` / `last_quote_fetch_meta` 汇总首末批跨度（`>30s` 触发告警）。

- [x] **双处流动性门槛注释与股票池治理 SOP 固化**（2026-12-11 完成）
  - **已完成**：在 `config/default.yaml` 明确注释 `universe.min_avg_daily_amount`（5,000 万，宽池层绝对底线）与 `strategy.min_avg_daily_amount`（3,000 万，策略层单标事前风控兜底）的层级分工；在 `README.md` 新增 `股票池治理与财报季维护 SOP` 章节，固化 5/9/11 月财报季 `screen-fundamentals` + `sync-events` 节奏与 `manual:<reason>` 临时观察标注规范。

### P2：数据契约、持续监控与可选工具

- [x] **[D2-4] 数据契约**（2026-12-11 完成）：定义 `DATA_CONTRACT_VERSION = "v1"` 及 `DailyBar` / `CorporateAction` / `UniverseSnapshotRow` 写前强校验与空值语义（拦截负送转/负分红、`provider` 优先去重、`float_mv <= 0` 显式标为 `data_missing`），已接入 `upsert_corporate_actions` 与 `upsert_universe_snapshots`。
- [x] **风格与大小盘暴露定期监控**（2026-12-11 完成首轮体检与复合择时落地）：实测 `alpha_static_pit` 4Y PIT Barra 暴露为 `beta60=-0.353 / rstr120=-0.455 / hsigma60=-0.695 / cmra120=-0.441 / liq20=-0.465`；已在 `regime.py` 落地 opt-in 复合风格择时 `blend_composite_regime`（默认关闭，`COMP_40_30_30` 在 4Y/11Y × agg/bal 4 组一致正增益，11Y bal Calmar 升至 `0.50`），待审批晋级 `v4`。
- [x] **避险 ETF 池定期复核**（2026-12-11 完成受控消融）：已同步 `SH511090`/`SH511360`/`SH511260` 行情与官方 CA 供研究验证（未改写现役 watchlist），6-ETF 与 7-ETF 扩容在 4Y/11Y `next_open` 消融中均弱于 4-ETF 核心基线，Fail-Closed 拒收并维持 4 只核心避险 ETF。
- [ ] **可选执行与展示工具（按实际价值排序）**：
  - Web 研究页面增加三层归因（`信号组合 → 风险组合 → 执行净值`）交互对照；
  - 盘口深度不足时提示拆单（先验证个人订单规模与数据源深度字段可靠性）；
  - 评估 `etf_exempt_min5` 配置的误用风险，核实费率规则后决定禁用或加醒目提示；
  - 双通道备用通知推送、完整 Brinson 报告（不作为核心上线前置条件）。

---

## 二、设计原则、变更约定与暂缓边界

### 1. 核心原则与变更约定

1. **先正确，再加速**：规则、数据可用时点、撮合和成本模型优先明确；纯性能改造必须保证信号、订单与回测输出等价（Golden Snapshot 0 diff）。
2. **区分“零数值扰动”与“真实性改基线”**：红利税、退市折价、成交量约束等真实性改造会合理改变净值，必须标记模型假设与影响范围并建立新基线，不可要求与旧收益一致。
3. **主参考与敏感性对照分离**：`close` 与 `next_open` 并行对照并披露所有撮合与成本假设；所有分层诊断与发布检查仅用于验证与归因，不自动挑选参数或改写生产配置。
4. **规则与数据可追溯**：板块交易单位、涨跌幅、红利税按生效日期与官方来源管理，完成 PIT 边界验证；数据改动须明确来源、可用时点、缺失回退与质量门禁。
5. **文档与实现同步**：每阶段完成后同步检查 `README.md` 与 `docs/todo.md` 中的命令、配置、限制和基线，避免文档领先于实现。

### 2. 不纳入当前路线 / 继续暂缓项（防过度工程化）

- **优化器与执行系统**：CVXPY / OSQP 凸优化器（Top 5–8 持仓下启发式规则已足够）、QMT / PTrade 自动拆单与券商 API 自动下单、L2 逐笔队列与高频冲击模型。
- **多市场与衍生品**：股指期货 / ETF 期权 / 融券对冲、美股 / 加密货币或 24/7 实盘架构（仅借鉴 PrismQuant 的证据链与分层思想，不照搬多市场引擎）。
- **基础设施与算力**：SQLite 迁 Parquet / DuckDB 双引擎、分布式 / GPU 回测（单机 SQLite + Parquet 侧车缓存已满足当前规模）。
- **股票池与数据反模式**：盲目扩大到全 A 股 5,000+ 只（微盘/北交所拖慢同步且增加停牌退市摩擦）、将 A 股宽基/行业 ETF 混回个股截面池（坚持 `defensive_etfs_only: true`）、每日 6 时点盘中采集校准 U 型曲线。
- **虚假精确性**：用固定退市折价模拟所有退市、把全日 VWAP 当作盘中可成交价、把统计显著性门槛当作策略有效证明。
- **暂缓 ML 工程化**：`[ML-2]` 面板预测持久化缓存（待 `alpha_ml` 通过 Gate 3 后再立项）。

---

## 三、当前核验快照与干净基线（2026-12-10）

### 1. 系统与生产库状态

- **测试与 Schema**：历史全量回归记录 `.venv/bin/pytest --basetemp=.pytest_tmp -q` 为 **283 passed, 0 failed**（早于当前工作区后续修改；公司行为修复单测 `17 passed`）。Schema 为 `user_version = 10`（含 `pit_financials`、`industry_history`、`restricted_unlocks`、`earnings_forecasts`）。
- **默认配置**：行情同步起点 `2015-01-01`，默认打分模型 `alpha_static_pit`；限售解禁门禁默认开启（未来 15 交易日且占流通股 `>5%` 拦截新开仓）；业绩预告风险提示默认开启（同比预减阈值 `-50%`）。
- **Web 与运维**：`uv run astock ui [--host 127.0.0.1] [--port 8000]` 启动双子进程托管器（`/front` 与 `/admin`）；`launchd` 模板已就绪（见 `scripts/launchd/install.sh`，当前未安装）。
- **本地生产库（`data/quant.db`，2026-12-10 实查）**：
  - 行情与事件：`daily_bars = 4,212,587`（`2015-01-05` ~ `2026-12-10`，100% 覆盖启用股票且均 `>= 65` 根 K 线）、`corporate_actions` 已清理 `2,161` 条冗余/误推断行、`pit_financials = 169,686`（55 报告期 `2013-03-31` ~ `2026-09-30`）、`industry_history = 1,856`、`restricted_unlocks = 58`、`earnings_forecasts = 97`、`trading_calendar = 2,916`（至 `2026-12-31`）、`limit_rules = 12`、`data_quarantine = 2,371`。
  - PIT 快照：`universe_snapshots` 中 `csi800` 48 期（`63,568` 条）、`csi800_liq1000` 49 期（`76,454` 条，`2015-01-01` ~ `2026-12-08`）。
- **股票池构成（`csi800_liq1000` v1）**：沪深300（300）+ 中证500（500）+ 中证1000（1,000）+ 4 只跨类避险 ETF（`SH511010` 国债、`SH518880` 黄金、`SH513500` 标普500、`SH513100` 纳指），合计启用 **1,804 只**（另 20 只 A 股 ETF 停用）；行业与 `float_mv` 覆盖 100%；ADV20 20 分位 **1.11 亿元**、中位数 **2.49 亿元**（低于 5,000 万仅 56 只 / 3.1%），剔除尾部 20% 后有效打分池约 **1,440 只**；季度基本面排雷命中 `fundamental_risk = 1` 共 **102 只**。

### 2. 三层归因与撮合对比干净基线（2026-12-10 零告警重跑）

> 2026-12-10 修复 `inferred` 公司行为越界告警与伪造现金分红污染（`_MAX_INFERRED_BONUS_RATIO` 提至 `5.0`、过滤 `adj_factor` 无变动误推断、官方 `provider` 优先不叠加 `inferred`、清理 `2,161` 条脏行）后重跑；配置为发布配置 `aggressive` + `alpha_static_pit` + `--pit`。

**A. 2016–2026 跨牛熊三层归因（`2016-01-04` ~ `2026-12-10`）**

| 层级 | 年化收益 | Sharpe | 最大回撤 | 换手 | 交易笔数 | 费用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `L1_SIGNAL`（纯信号） | +10.15% | 0.51 | 28.31% | 8.27x | 1,706 | ¥0 |
| `L2_RISK_OVERLAY`（信号+风控） | +9.50% | 0.68 | 21.95% | 7.28x | 2,221 | ¥0 |
| `L3_EXECUTION_NET`（执行净值） | +9.41% | 0.68 | 16.74% | 7.28x | 2,253 | ¥25,724 |

- 同口径 **2023–2026 参考**：`L1 +10.62%`（Sharpe `0.58`，MaxDD `14.03%`）→ `L2 +11.97%`（`0.90`，`8.55%`）→ `L3 +10.00%`（`0.74`，`9.68%`，费用 `¥7,890`）。

**B. 2016–2026 撮合模式与盘中止损对照**

| 执行假设 | 累计收益 | 年化收益 | Sharpe | 最大回撤 | 基准超额 | 费用 | IS / OOS 摘要 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `close`（尾盘成交） | +158.06% | +9.41% | 0.68 | 16.74% | +142.26% | ¥25,724 | IS +8.09% (0.56) / OOS +11.42% (0.88, MaxDD 9.49%, Calmar 1.20) |
| `close` + 盘中止损 | +111.16% | +7.35% | 0.52 | 21.72% | +95.37% | ¥23,644 | 收益下降且回撤扩大 |
| `next_open`（次日开盘） | +208.97% | +11.29% | 0.82 | 19.58% | +193.17% | ¥27,419 | IS +8.53% (0.58) / OOS +15.56% (1.23, MaxDD 8.43%, Calmar 1.85) |
| `next_open` + 盘中止损 | +93.57% | +6.46% | 0.45 | 22.56% | +77.78% | ¥22,790 | 收益下降且回撤扩大 |

---

## 四、已完成阶段归档

| 阶段 | 状态 | 核心交付与闭环内容 |
| --- | --- | --- |
| 前期基线（P0–P2） | `[x]` | 在线交易日历门禁、14:30/15:35 自动工作流、L1 盘口限价建议、双账本快照复用与一键确认、Top-K 分位数防抖、PnL/Delta 复盘、Newey-West HAC / Walk-Forward / DSR、29 经典因子库与 `alpha_static`/`alpha_icir`、连续市场宽度择时 |
| Phase D（D0/D1） | `[x]` | `[D0-0]`–`[D0-5]`、`[D1-1]`–`[D1-7]`：清理 12-08 脏 K 与负送转、标准乘法复权（`multiplicative_ca`）、交易日历硬门禁与 98% 覆盖率、负送转阻断、PIT 快照与 `log(ADV20)` 统一中性化、VWAP 单位归一化与 `turnover_rate` 处置、PIT 涨跌停规则表、`data_quarantine` + `audit --strict`、`data_versions` 数据血缘、SQLite 列裁剪与批量事务、双源对账与节假日/双周调仓对齐 |
| Phase 1–4（股池与 ML） | `[x]` | `[U1-1]`–`[U3-2]`、`[ML-1]`–`[ML-3]`：1,800 纯 A 股 + 4 跨类避险 ETF（`use_market_regime=false`）、31 类申万一级行业 0 空值、打分前 `valid_mask(t)` 与季度排雷、PIT 历史快照回测；`alpha_ml`（LightGBM + Ridge，Embargo `H+2`）通过因果门禁但样本外未胜出 |
| Phase 5A–5D（全六层整改） | `[x]` | `[R0-1]`–`[R0-11]`、`[R1-1]`–`[R1-6]`、`[R2-1]`–`[R2-4]`、`[R3-1]`–`[R3-6]`（共 27 项）：`preclose` 强制门禁与双源对账、DSR 按 `dataset_hash` 隔离、实盘/回测纯函数风控与 `PanelBuilder` 统一、双边换手/波动率主动减仓/买费资本化/`raw_close` 保护、`daily_signals` zlib 压缩与轻量账本热备、原子迁移与 `fcntl.flock`、`apply_fill` 共享成交内核、运维 CLI（`restore`/`prune`/`vacuum`/`health`）与 `scripts/launchd/install.sh`、编排层 `eff_config` 统一、盘中只读隔离与复盘单一事务、指纹 v2、双账本共享 `MarketContext`、高危写前强制备份与原子批量确认 |
| Phase 6（P0–P3 前后台双端重构） | `[x]` | Schema v8 发布治理与控制面/数据面分离、无损 `v1` 导入、独立 `data/ops.db` 作业队列与 `JobWorker`、`astock ui` 双子进程托管器、FastAPI `/api/front/*` & `/api/admin/*`（含 `Last-Event-ID` SSE）、React 前后台工程、全面下线 Streamlit |
| Phase 7（2026-12-10 模块化、提速与风控增强） | `[x]` | 核心模块拆分（`core/`、`services/`、仓储层、React 前后台）；5 大无损性能优化（Parquet 侧车缓存 `db_load 24.54x`、端到端回测 `4.46x`、Golden Snapshot 0 diff）；三阶段 45 组因子/策略消融，产出 9/9 门禁晋级候选 `alpha_static_pit`（`S3-Fund20-F3`）；`[D2-1]` Schema v9 `pit_financials`（55 报告期 `169,686` 行）与 `[D2-2]` `industry_history`（`1,856` 行）接入 PIT 中性化；Schema v10 集中持仓事件排雷（`sync-events` + `pretrade_gate` 解禁拦截与业绩预告预警）；固化 4 个 A 股极端压力情景切片 |
| Phase 8（2026-12-10 P0–P2 真实性与实盘闭环） | `[x]` | 清理残留股 `SH600487` 并补强季度基本面排雷（审计意见解析、覆盖率告警与本地 PIT 回退，实库 100% 评估命中 102 只）；全链路统一板块 `LotRule`（科创板 200+1、北交所 100+1、主板/ETF 100+100 与零股整卖）；轻量执行缺口与影子信号统计（`astock account slippage`）；回测可选 FIFO 红利税（`enable_dividend_tax`）与跌停/停牌卖单 TTL 跨日续挂；接入 ETF 官方公司行为同步器（`SH511010` 已有 7 条）；`csi800_liq1000` 历史 PIT 代理快照因果回填（`backfill-pit-proxy`，49 期 `76,454` 条）；三层归因回测（`astock backtest-layered`）并完成公司行为脏数据清理（`2,161` 行）与 2016–2026 干净基线重跑；宽池过滤漏斗、fail-closed 运维自检（`astock ops premarket-check` / `unfilled-reminder`）与券商交割单 CSV 导入（`astock account import-csv`） |
| Phase 9（2026-12-12 策略隔离、业绩预告接线与退市 A 股回填） | `[x]` | 完成多策略线完全隔离（Schema v12 独立草稿/发布/账本映射）；修复 `earnings_forecasts` 在 `pipeline`/`engine`/`services`/`validation`/`factor_lab` 全链路透传并完成 `v4+ES_POS` 联合消融（2 胜 2 负维持 `reserve`）；独立 `alpha_ml` 策略线消融锁定 `ml_time_decay_halflife=250`（11Y 年化 `-0.44% → +5.87%`，写入隔离草稿 `alpha_ml@rev2`）；回填 259 只 2015–2026 沪深退市 A 股（257 只 / `435,582` 行日线、`518` 条 `NORMAL→DELISTED` 状态区间），重建 48 期 `csi800_liq1000` PIT 快照（258 只退市股因果入池 `7,496` 行）并在 `ResearchServiceMixin` 自动纳入历史退市股，实测 11 年幸存者偏差为年化 `2.19%–4.50%` 且 50% 退市清算折价压测 `forced_del=0` |
