# src/etf_quant/AGENTS.md — 独立 ETF 策略引擎规范

本文件作用于 `src/etf_quant/` 目录，补充根目录 `AGENTS.md` 的策略与架构红线。

## 1. 架构依赖红线
- `src/etf_quant/` 是独立只读 `data/quant.db` 的双引擎 ETF 轮动包，通过 `astock_quant/services/etf_*` 适配层接入主平台。
- **仅允许复用 `astock_quant.core.*`**，严禁 import `astock_quant.web_server`、`services`、`service`、`cli`、`jobs`、`scheduler`（已由 `tests/test_repo_invariants.py` 通过 AST 扫描强制守护）。

## 2. 策略与防前视偏差红线
- **撮合口径**：`config/etf_strategy.yaml` 中 `execution.fill_price_mode` 生产冻结为 `"next_open"`（`etf_quant` 仅支持 `"next_open"` 与研究对照用 `"same_close_approx"`，不支持 `next_vwap`）。
- **因果计算**：所有动量、斜率×R²、EWMA Yang-Zhang 波动率与均线过滤必须严格使用 T 日及之前可得数据；信号生成日与成交执行日（T+1 开盘）分离。
- **Core / Satellite 0 重叠**：当前 v1.7.0-aggressive 主线保持 Core 75%（红利/标普500/黄金）与 Satellite 25%（P3_cross_equity）零标的池重叠，改动资产池前须评估重叠与换手影响。

## 3. 实盘执行与风控护栏
- **QDII 溢价双保护**：保留新买入 IOPV 溢价上限（`max_premium_rate: 0.03`）与持仓高溢价主动轮换（`holding_high_premium_rotate_rate: 0.08`）及 `fallback` 同类替代逻辑。
- **手数与成本约束**：严格遵循 A 股 ETF 100 份整数手向下取整（`lot_size: 100`）、最小交易额（`min_trade_amount: 3000.0`）、现金缓冲（`cash_buffer_ratio`）与万 2.5 不免 5（`min_commission: 5.0`）费率模型。

## 4. 验证要求
- 修改引擎或参数逻辑后，至少运行 `.venv/bin/pytest -q tests/test_etf_quant.py tests/test_etf_orthogonal.py tests/test_etf_rotation_adapter.py tests/test_repo_invariants.py`。
