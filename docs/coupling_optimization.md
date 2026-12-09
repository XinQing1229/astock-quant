# 耦合性优化方案（前两项）

- **整理日期**：2026-12-09
- **适用范围**：针对全栈架构审查中识别的两处高收益、低风险耦合问题
  - 优化项一：回测层 ↔ 研究层双向依赖（DSR 统计函数错配）
  - 优化项二：组合层 → 策略层反向依赖（限价计算归属错位）
- **状态说明**：本文是待执行方案，不代表改动已完成。所有行号基于当前 `main` 分支（`864b73f`），实施前请重新核对。

## 1. 背景与现状证据

项目采用单机模块化分层架构，以 `QuantService` 为统一门面。对全部 60 个源码文件做 AST import 分析后，依赖大方向符合「表现层 → 编排层 → 业务层 → 基础设施层」，没有大范围架构倒置。问题集中在少数结构性热点：

| 源层 ↓ / 目标层 → | models | config | data | strategy | portfolio | research |
|---|---:|---:|---:|---:|---:|---:|
| service | 1 | 1 | 5 | 7 | 4 | 3 |
| backtest | 2 | 1 | 3 | 6 | 4 | **1** |
| strategy | 8 | 8 | 3 | – | – | – |
| portfolio | 6 | 5 | 4 | **1** | – | – |
| research | 3 | 3 | 2 | 3 | 1 | – |

其中两个反向/双向边是本次优化目标：

1. `backtest.engine → research.experiments`（运行时为函数内延迟导入）与 `research.validation → backtest.engine/metrics` 构成层间双向依赖。
2. `portfolio.allocator → strategy.execution` 构成下层依赖上层的反向依赖。

> 已核实**不是**运行时循环依赖的项：`scheduler.daily_runner ↔ service`。其中 `scheduler → service` 仅位于 `TYPE_CHECKING` 块（`src/astock_quant/scheduler/daily_runner.py:22`），运行时由 `service` 单向依赖 `scheduler` 并通过参数注入 `QuantService`，属于健康的依赖倒置写法，**无需改动**。

---

## 2. 优化项一：DSR 统计函数下沉，消除回测 ↔ 研究双向依赖

### 2.1 问题

- `compute_return_moments`、`compute_deflated_sharpe_ratio` 定义在 `src/astock_quant/research/experiments.py:92` 和 `:114`，连同私有辅助 `norm_cdf`（`:29`）、`norm_ppf`（`:34`）。
- 它们是**纯统计函数**，不依赖任何实验记录、配置或回测状态，却放在研究层。
- `src/astock_quant/backtest/engine.py:2811` 在 `run_sensitivity_check()` 内部用函数级延迟导入这两个函数，以规避模块级循环导入 —— 这是典型的架构 hack。
- 反向地，`src/astock_quant/research/validation.py:9-10` 需要 `BacktestEngine` 与 `compute_backtest_metrics` 来做 Walk-Forward 验证。
- 结果：两个业务层互相牵制，无法独立演进；延迟导入掩盖了真实的依赖方向。

### 2.2 目标依赖图

```text
现状（双向）                  目标（单向）
backtest ──→ research        backtest ──→ stats（基础设施）
    ↑           │                 ↓         ↑
    └───────────┘            research ───────┘
                            （validation → backtest 保留，合法单向）
```

### 2.3 实施方案

**步骤 1：新建中立模块 `src/astock_quant/stats.py`**

- 与 `models.py` / `utils.py` / `time_utils.py` 同级，归入基础设施层，避免新建包结构。
- 原样迁入 4 个函数，不改动任何算法逻辑与数值：
  - `norm_cdf`（原 `:29`）
  - `norm_ppf`（原 `:34`）
  - `compute_return_moments`（原 `:92`）
  - `compute_deflated_sharpe_ratio`（原 `:114`）
- 保留 `from __future__ import annotations`、`import math`、`import numpy as np`、`from typing import Any`。

**步骤 2：改造 `research/experiments.py`**

- 删除 `import math`（原 `:3`）与 `import numpy as np`（原 `:6`）—— 已核实全文仅被上述 4 个函数使用（`:31/76/86/96-110/128/131/141/147`）。
- 顶部新增 `from astock_quant.stats import compute_deflated_sharpe_ratio, compute_return_moments`。
- `:162-163` 与 `:217-218` 的调用保持不变。
- 过渡兼容：在本模块保留两行 re-export，避免外部调用方一次性断裂；下个版本再移除。

**步骤 3：改造 `backtest/engine.py`**

- 删除 `:2811-2814` 的函数内延迟导入块。
- 顶部 import 区新增 `from astock_quant.stats import compute_deflated_sharpe_ratio, compute_return_moments`。
- `:2871-2872` 的调用保持不变（`sr_std_across_trials=sr_std` 的参数传递是敏感性分析的正确语义，勿丢）。

**步骤 4：更新测试导入（可选）**

- `tests/test_alpha_engine_and_experiments.py:30-33` 当前从 `research.experiments` 导入 DSR 函数。若步骤 2 保留了 re-export 则无需改动；否则改为从 `astock_quant.stats` 导入。

### 2.4 验证清单

```bash
.venv/bin/pytest --basetemp=.pytest_tmp -q tests/test_alpha_engine_and_experiments.py \
  tests/test_p2_research_and_validation.py
```

- [ ] DSR 单测通过（`:413-415`：`trial_count=1/10/100` 的单调性），数值与改动前一致。
- [ ] `run_sensitivity_check()` 的输出表 DSR 列与改动前一致（同一 `dataset_hash`、同一参数网格）。
- [ ] `astock walk-forward --save-exp` 写入的实验记录 DSR 与改动前一致。
- [ ] AST 检查：`backtest → research` 的运行时依赖边为 0。

### 2.5 风险与回滚

- **风险等级：低**。纯函数搬迁，无状态、无 I/O、无算法变更。
- 主要风险是遗漏 import 导致 `ImportError`，由 pytest 全量回归覆盖。
- 回滚：恢复 4 个文件即可；无需数据迁移或 schema 变更。

---

## 3. 优化项二：交易时点与限价计算归属调整，消除组合层反向依赖

### 3.1 问题与方案修正

- `src/astock_quant/portfolio/allocator.py:29` 从 `strategy.execution` 导入 `compute_suggested_limit_price`，并在 `:2179` 调用，构成组合层（下层）依赖策略层（上层）的反向依赖。
- 原建议「把该函数移到 portfolio」经代码核对**不可行**：`compute_suggested_limit_price` 内部调用 `is_closing_call_auction_window`（`src/astock_quant/strategy/execution.py:93`），而该函数又被 `strategy/risk.py:175` 使用。
  - 若只迁 `compute_suggested_limit_price`，`portfolio → strategy` 依赖仍然存在，问题未解决。
  - 若连 `is_closing_call_auction_window` 一起迁到 portfolio，则 `strategy/risk.py` 反过来要依赖 portfolio，产生新的反向依赖。
- **修正方案**：将这一组内聚的「交易时点 / L1 盘口限价」函数整体迁入**中立的基础设施模块**，使 strategy 与 portfolio 都合法地向下依赖。

### 3.2 目标依赖图

```text
现状                          目标
strategy/execution ──┐        strategy/risk ─┐
        ↑            │        strategy/__init__ ├─→ limit_price（基础设施）
portfolio/allocator ─┘        portfolio/allocator┘
   （portfolio → strategy）      （双方均为合法向下依赖）
```

### 3.3 实施方案

**步骤 1：新建 `src/astock_quant/limit_price.py`**

- 顶层模块，与 `utils.py` / `models.py` 同级，归属基础设施层。
- 将 `src/astock_quant/strategy/execution.py` 的 4 个顶层函数**整体迁入**，逻辑不变：
  - `_parse_quote_seconds`（原 `:10`）
  - `is_closing_call_auction_window`（原 `:29`）
  - `is_preclose_valid_window`（原 `:46`）
  - `compute_suggested_limit_price`（原 `:54`）
- 依赖保持不变：`data.symbol`（`calc_limit_prices` / `infer_price_tick`）、`models`（`AssetType` / `OrderSide` / `RealtimeQuote`）、`utils.round_to_tick`。

**步骤 2：处理 `strategy/execution.py`**

- 推荐：删除该文件，由新模块完全替代。
- 若需保留导入兼容（例如外部脚本），改为薄 re-export shim 并标注 deprecated：
  ```python
  from astock_quant.limit_price import (  # noqa: F401
      _parse_quote_seconds,
      compute_suggested_limit_price,
      is_closing_call_auction_window,
      is_preclose_valid_window,
  )
  ```

**步骤 3：更新调用方**

| 文件 | 改动 |
|---|---|
| `src/astock_quant/portfolio/allocator.py:29` | 改为 `from astock_quant.limit_price import compute_suggested_limit_price` |
| `src/astock_quant/strategy/risk.py:17-22` | 改为 `from astock_quant.limit_price import ...`（保留 `_parse_quote_seconds`、`is_closing_call_auction_window` 等） |
| `src/astock_quant/strategy/__init__.py:5-7` | 3 个 re-export 指向新模块；`:21/25/26` 的 `__all__` 同步 |
| `tests/test_phase5b_p1_fixes.py:49-52` | import 来源改为 `astock_quant.limit_price` |
| `tests/test_p0_automation_and_orderbook.py:48-52` | 当前从 `strategy.risk` 间接导入；若保留 risk 的 re-export 则无需改，否则改为新模块 |

### 3.4 验证清单

```bash
.venv/bin/pytest --basetemp=.pytest_tmp -q \
  tests/test_p0_automation_and_orderbook.py \
  tests/test_phase5b_p1_fixes.py \
  tests/test_risk_and_allocator.py
```

- [ ] `astock preclose` 输出的 `suggested_limit_price` / `limit_price_note` / `warnings` 与改动前逐字段一致。
- [ ] 集合竞价降级行为不变：14:57–15:00 深市无条件降级、沪市空盘口降级回退最新价。
- [ ] 涨跌停封板、盘口点差 > 30bps 的告警文案不变。
- [ ] AST 检查：`portfolio → strategy` 的运行时依赖边为 0。
- [ ] 未产生新的 `strategy → portfolio` 依赖边。

### 3.5 风险与回滚

- **风险等级：低到中**。函数逻辑不变，但涉及包级 re-export 与测试导入路径，需全量跑测试确认无遗漏。
- 主要风险是删除 `strategy/execution.py` 后外部脚本/文档示例的 import 断裂 —— 用 re-export shim 可消除。
- 回滚：恢复原文件与 import 即可；不影响持久化数据。

---

## 4. 验收标准（两项统一）

执行以下 AST 检查，确认反向依赖边归零且无新增边：

```bash
.venv/bin/python - <<'PY'
import ast, os
from collections import defaultdict

def top(m):
    p = m.split(".")
    return p[1] if p and p[0] == "astock_quant" and len(p) > 1 else None

edges = defaultdict(set)
for dp, _, fns in os.walk("src/astock_quant"):
    for fn in fns:
        if not fn.endswith(".py"):
            continue
        path = os.path.join(dp, fn)
        sl = os.path.relpath(path, "src").split("/")[1]
        tree = ast.parse(open(path, encoding="utf-8").read())
        for n in ast.walk(tree):
            mods = []
            if isinstance(n, ast.Import):
                mods = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.module:
                mods = [n.module]
            for m in mods:
                dl = top(m)
                if dl and dl != sl:
                    edges[(sl, dl)].add((path, n.lineno))

for s, d in [("backtest", "research"), ("portfolio", "strategy"), ("strategy", "portfolio")]:
    hits = edges.get((s, d), set())
    print(f"{s} -> {d}: {len(hits)}", sorted(hits)[:5])
PY
```

**期望输出**：三行均为 `0`。

最终验收：

```bash
.venv/bin/pytest --basetemp=.pytest_tmp -q
```

- [ ] 全套测试通过（当前基线以实际运行结果为准）。
- [ ] 依赖矩阵中不再出现两处反向边，`backtest → research` 归零，`backtest → stats` / `research → stats` / `strategy|portfolio → limit_price` 为新增合法边。
- [ ] `README.md` 的「系统架构」与「核心模块职责」表同步补充 `stats.py`、`limit_price.py` 两行。

## 5. 实施顺序建议

1. 先做**优化项一**：改动面最小、纯函数搬迁、独立可回滚。
2. 跑完对应测试与 AST 检查后，再做**优化项二**。
3. 两项都验收通过后，统一更新 `README.md` 架构说明，并关闭架构审查清单中对应条目。

> 两项均不涉及数据库 schema、配置格式或外部接口变更，可在同一分支内分两个 commit 完成，便于逐项回滚。
