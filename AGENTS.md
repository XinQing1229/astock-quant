# AGENTS.md — 仓库导航地图与工程红线

本文件为 AI Agent 入口索引（保持精简，详细背景见 `docs/` 与 `README.md`）。

## 1. 仓库三大边界

| 边界 | 路径 | 职责与依赖规则 |
| :--- | :--- | :--- |
| **主平台后端** | `src/astock_quant/` | 13 个子模块：FastAPI (`web_server/`)、领域服务 (`services/`)、多模拟盘与回测 (`portfolio/`, `backtest/`)、多源数据 (`data/`)、策略与研究 (`strategy/`, `research/`)、SQLite 仓储 (`storage/`, `jobs/`)、CLI (`cli/`)、调度 (`scheduler/`) |
| **独立 ETF 引擎** | `src/etf_quant/` | 独立只读 `quant.db` 的双引擎 ETF 轮动包；**只允许复用 `astock_quant.core.*`**，严禁反向 import `web_server` / `services` / `cli` / `jobs` / `scheduler` |
| **Web 前端** | `frontend/` | React 19 + TypeScript + Vite + Tailwind + Vitest + Playwright（`/front` 决策前台、`/admin` 发布治理与研究后台） |

## 2. 环境与统一验证命令

- **Python 环境**：固定使用仓库虚拟环境 `.venv/bin/python` 与 `.venv/bin/pytest`（Python 3.12，由 `uv` 管理）。
- **Node 环境**：前端需要 Node 24+（本机由 nvm 管理，`scripts/verify.sh` 会自动探测 `PATH` 或 `~/.nvm/versions/node/v24*/bin`）。
- **日常快速验证（改完代码必跑）**：
  ```bash
  ./scripts/verify.sh --fast
  ```
  执行：架构与契约守护测试 (`tests/test_repo_invariants.py`) + 核心 API 回归测试 + 前端 `typecheck` / `lint` / `vitest`。
- **提交前 / 大改全量验收**：
  ```bash
  ./scripts/verify.sh --full
  ```
  执行：全量后端 `pytest`（含 OpenAPI 契约防漂移） + 前端 `typecheck` / `lint` / `vitest` / `build` + 真后端全栈 E2E (`npm run test:e2e:fullstack`)。
- **后端 DTO 变更后同步前端契约**：
  ```bash
  cd frontend && npm run sync:types
  ```

## 3. 五条不可违背的红线

1. **禁写 `config/user.yaml`**：运行时配置一律走 SQLite `ReleaseRepository` 草稿与发布流，禁止创建或修改 `config/user.yaml`。
2. **禁读 / 禁改 / 禁打印 `.env`**：`.env` 含外部行情与通知密钥，禁止任何工具读取、输出或修改。
3. **禁直改生产数据库**：禁止直接写/删/用 `sqlite3` 修改 `data/quant.db*` 与 `data/ops.db*`；所有测试必须使用 `tmp_path` 或隔离临时库。
4. **严格防前视偏差**：
   - `astock_quant` 回测撮合锁定 `next_open` / `next_vwap`；
   - `config/etf_strategy.yaml` 的 `execution.fill_price_mode` 锁定为 `"next_open"`（`etf_quant` 仅支持 `next_open` / `same_close_approx`，默认冻结 `next_open`）。
5. **契约同步不漂移**：改动 `src/astock_quant/models.py` 或 `src/astock_quant/web_server/` 的接口/DTO 后，必须执行 `cd frontend && npm run sync:types` 更新 `frontend/openapi.json` 与 `frontend/src/api/types.ts`。

> 红线 1–3 已由 `.agents/hooks.json` 的 `PreToolUse` 钩子机械拦截；红线 4–5 及模块分层已由 `tests/test_repo_invariants.py` 自动化校验。

## 4. 文档与关键入口指针

- 项目总览与 CLI 命令：`README.md`
- 系统架构与模块地图：`docs/architecture.md`
- 复杂任务计划目录：`docs/plans/README.md`
- 目录专项规范：`frontend/AGENTS.md`、`src/etf_quant/AGENTS.md`
- ETF 策略说明（最新）：`docs/v1.7.0-aggressive策略说明.md`（历史版本：`docs/v1.6.0-aggressive策略说明.md`）
- OpenAPI 导出脚本：`scripts/export_openapi.py`
- 全栈 E2E 隔离后端启动器：`frontend/e2e/start_fullstack_server.py`
- 仓库不变量守护测试：`tests/test_repo_invariants.py`
- Antigravity 硬护栏配置：`.agents/hooks.json`
