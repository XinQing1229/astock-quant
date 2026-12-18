# 执行计划目录 (`docs/plans/`)

复杂或多会话任务在动手编码前，先在本目录落一份轻量计划文档（命名建议：`YYYY-MM-DD-<topic>.md`），跨会话交接时直接读取对应计划文件即可恢复上下文。

## 轻量计划模板

```markdown
# <任务名称>

- **目标**：一句话说清要解决的问题与边界。
- **涉及模块**：列出预计改动的目录（如 `src/astock_quant/services/`、`frontend/src/pages/front/`）。
- **验收标准**：
  - [ ] 核心行为与边界条件有对应自动化测试覆盖
  - [ ] 若改动后端 DTO/路由，已运行 `cd frontend && npm run sync:types`
  - [ ] `./scripts/verify.sh --full` 全部通过
- **实施步骤**：
  1. ...
  2. ...
- **收尾审查顺序**：先审测试 diff → 跑 `./scripts/verify.sh --full` → 再审业务代码 diff。
```
