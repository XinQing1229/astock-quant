# frontend/AGENTS.md — 前端开发规范

本文件作用于 `frontend/` 目录，补充根目录 `AGENTS.md` 的前端专项约束。

## 1. 技术栈与结构
- **框架与构建**：React 19 + TypeScript + Vite 6 + Tailwind CSS v4 + TanStack Query + ECharts / Lightweight Charts。
- **路由边界**：
  - `/front`（决策前台）：`src/pages/front/`、`src/components/front/` — 聚焦尾盘执行、盘后复盘与标的查询。
  - `/admin`（治理后台）：`src/pages/admin/`、`src/components/admin/` — 模拟盘账本、配置草稿/发布中心、研究实验室、诊断与运维任务。
- **API 契约**：`src/api/types.ts` 由 `frontend/openapi.json` 自动生成，**禁止手改 `types.ts`**；后端 DTO 变更后必须运行 `npm run sync:types`。

## 2. UI 与交互规范
- **极简优先**：保持高信噪比、低视觉噪音；前台优先呈现可执行动作与关键风控状态，避免堆叠冗余提示或装饰元素。
- **表格与数值**：金额、净值、涨跌幅统一对齐与格式化（`tabular-nums`）；缺失值显式渲染占位符，禁止静默显示 `NaN` / `undefined`。
- **异步与错误状态**：写操作必须具备防重提交、加载态与明确错误反馈；发布/草稿编辑需保留脏状态并处理 `409` 并发冲突。
- **策略隔离**：ETF 轮动模拟盘与股票多因子模拟盘的表单字段、费率与诊断标签需按策略线隔离，避免串用股票专属字段。

## 3. 改动后必跑验证
- 日常验证：`npm run typecheck && npm run lint && npm test`（或根目录 `./scripts/verify.sh --fast`）。
- 涉及路由、构建配置或核心页面流改动时，额外执行 `npm run build` 与 `npm run test:e2e:fullstack`（或 `./scripts/verify.sh --full`）。
