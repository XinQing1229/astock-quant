# Stage 8: Intermediate Zoom-Out Review Report

- **Target**: `docs/designs/frontend-backend-split-and-release-governance.md`
- **Reviewer**: `egm-zoom-out` (Intermediate Zoom-Out, auditing Stage 5–7 systemic interactions & end-to-end blind spots)
- **Date**: 2026-12-09

---

## 一、跨维度系统性冲突

### 1. `🔴 Blocker` G5“不改 `strategy/`”与“脱池保护态 + 配置收口”构成硬性逻辑互斥
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G5（“不删除、不改写 `src/astock_quant/strategy/` 下任何现有策略算法代码”）、`## Detailed Implementation Plan`（P0“配置拆分”“脱池持仓保护态”）。
- **冲突分析**：若在 `strategy/` 内部增加过滤分支或强制改为接收 `release` 对象，直接违背 G5 并导致现有 225 个单测大面积重写；若死守 G5 仅在 `QuantService` 外壳层做后置过滤，脱池标的已参与横截面打分分母，产生实盘信号漂移。
- **裁决建议**：执行“内核零侵入 + 外壳双通道”。`strategy/` 保持函数签名与默认 `AppConfig` 构造路径完全不变；在 `QuantService` 组装输入阶段仅将“在池标的”送入打分引擎，将 `protected_holding=True` 持仓剥离为独立的 Exit-Only Overlay（仅触发卖出/风控退出通道）在打分后合并进调仓单；env 屏蔽仅作用于线上守护进程入口（`web_server/`、`daily_runner`、Worker），禁止在 `AppConfig` 构造层阻断测试环境加载。

### 2. `🔴 Blocker` “单库极简（Non-Goals）”与“拆库解耦 + `MAINTENANCE_EXCLUSIVE` 排他恢复”的双向反噬
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Non-Goals`（“不引入 PostgreSQL、Redis、Celery 等外部重型运维中间件”）、`## Technical Plan (Architecture)` 第 4 节（`MAINTENANCE_EXCLUSIVE`）。
- **冲突分析**：若将业务与行情全量拆库，SQLite 跨库将失去单库原子事务与备份一致性，P0 迁移与测试成本翻倍；若维持单库并试图在库内补齐“三档锁 + 排空在途连接 + 503 停服 + `_VERIFIED_SCHEMAS` 跨进程失效”，则会在本地 SQLite 之上硬造脆弱的微型分布式协调器。
- **裁决建议**：业务数据与行情数据仍保留在单一 `quant.db` 以维持单事务和备份原子性；仅将运维控制面（锁文件 `.maintenance.lock`、任务调度队列/独立极简 `ops.db`）移出 `quant.db`。排他恢复降级为进程外冷替换（由 `supervisor` 停止 API 与 Worker 进程 → 校验并替换 `quant.db` → 重启进程），彻底删除在线 503 排空与进程内缓存失效状态机。

### 3. `🔴 Blocker` P1–P2“双轨并存”与 P0“`watchlist` 纳入发布治理”制造管理能力真空
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan`（P0 `storage/releases.py`、P1“同步在旧 `web/dashboard.py` 禁用直写 `config/user.yaml` 与破坏性恢复操作”、P2“标的池草稿管理”、P3“下线 Streamlit”）。
- **冲突分析**：若在 P0 封死 `universe.py` 直写并要求经由发布流变更，但 React 标的池/排雷页要到 P2 才交付，则整个 P0–P1 期间用户既无法在旧 `dashboard.py` 维护标的池，又没有新 UI 可用，出现运维真空；若保留直写后门，P0 发布治理即形同虚设。
- **裁决建议**：在 P0 将 `universe.py` 写入路径收敛为生成新发布版本的领域服务，并配套极简 CLI 子命令作为 P0–P1 合法变更入口；旧 `dashboard.py` 在 P0 收尾即切为只读或提前下线，不留绕过发布表的写后门。

### 4. `🟡 Major` “14:25–15:05 尾盘绝对让路”与“同步 `def` SSE + 无让出协议长任务”形成级联阻塞
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 3、4、5 节（FastAPI 路由全用同步 `def`、SSE、`14:25–15:05` 让路）。
- **裁决建议**：统一尾盘保护窗常量（`14:25–15:05`）并在 `14:20` 设置新重任务准入截止线；取消 SSE（改用 TanStack Query 轮询）或强制使用 `async def` 配合短生命周期只读查询；在途重任务在批边界（`≤100` 行）检查取消信号协作退出。

---

## 二、反膨胀审计（守卫单人本地 MacBook 简洁性）

### 5. `🔴 Blocker` 逐项补全企业级发布与交易状态机将导致严重过度设计
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Overview`、`## Technical Plan (Architecture)` 第 2、5 节（`config_drafts` + `revision` 乐观锁、`rollback_from_id`、`order_confirmations`）。
- **膨胀风险**：按多租户金融系统标准补全草稿乐观锁、双工厂路径、原地回滚与跨日/跨版本拆单补偿状态机，将把单人本地工具拖入极高维护成本。
- **裁决建议**：做减法收口：
  1. **合并草稿与发布**：考虑合并为不可变 `config_snapshots` 表（或保留单行草稿但不引入多租户并发乐观锁），消除 `for_release`/`for_draft` 双路径；同时移除日线同步对草稿标的的并集依赖，严守生产隔离。
  2. **统一回滚模型为 Append-Only（或明确纯指针）**：推荐 Append-Only 复制目标历史版本参数创建新行（写入 `rollback_from_id`）+ 单事务切换 `active_release_id`，保持完整单调递增审计链；若坚持原地切指针则删除 `rollback_from_id`。
  3. **简化交易确认幂等模型**：按“单次确认提交批次 ID + SQLite 单事务整批先卖后买写入 + 唯一索引防双击”闭合；部分成交仅记录实成交量，剩余头寸由后续持仓快照自然吸收，避免设计跨日/跨版本补偿状态机。

### 6. `🟡 Major` 自研 Pydantic Schema 动态表单 + 双图表库 + React 研究实验台性价比失衡
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 6 节（`lightweight-charts` + `echarts`、Pydantic JSON Schema 表单）、`## Detailed Implementation Plan` P3。
- **裁决建议**：前端图表统一仅使用 `echarts`；配置编辑改为核心高频参数静态表单 + 低频参数结构化 JSON/YAML Diff 编辑器；审慎评估是否将 P3 研究实验室保留在 Python CLI/Notebook 中以大幅压缩迁移范围。

### 7. `🟡 Major` 警惕为凑齐“225 测试全绿”引入生产路径静默 Fallback 垫片
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Goals` G5、`## Detailed Implementation Plan` Verification Plan。
- **裁决建议**：强制 **Fail-Closed**：生产入口缺失有效 `active_release_id` 必须显式报错阻断；测试基线通过测试专属工厂或直接调用 `strategy/` 维持，绝不向生产服务层注入隐式回退 env/YAML 的垫片。

---

## 三、端到端全局盲区

### 8. `🔴 Blocker` 缺失 Schema v7 → v8 存量数据迁移契约与 P0 上线失败回退演练
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Technical Plan (Architecture)` 第 2 节、`## Detailed Implementation Plan` P0 `migrations.py`。
- **裁决建议**：在 P0 增设硬性准出项：① 迁移前自动通过 `sqlite3.Connection.backup` 冷备 `quant.db`；② 明确存量历史信号与流水的 `release_id` 回填默认值及外部路径配置引导方式；③ 交付并实测 v8→v7 停服回切备份的紧急回退 Runbook。

### 9. `🔴 Blocker` 本地 MacBook 多进程生命周期、休眠唤醒与前端打包拓扑未定义
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` P0 `jobs/`、P1 `web_server/` + `frontend/`。
- **裁决建议**：锁定“构建期依赖 Node，运行期纯 Python 单入口静态托管 `frontend/dist`”；`supervisor.py` 使用独立进程组（`os.killpg` + 启动时清理过期 PID/锁）防止孤儿 Worker 驻留；在 `daily_runner.py` 增加交易时段新鲜度校验，MacBook 合盖休眠跨过尾盘窗口唤醒后拒绝自动补发过期下单建议。

### 10. `🟡 Major` 缺失前后端 API 契约同步机制（Pydantic ↔ TypeScript）
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan` P1 `frontend/src/api/types.ts`、`web_server/schemas.py`。
- **裁决建议**：在 P1 接入从 FastAPI `openapi.json` 自动生成 TypeScript 类型的脚本，并将 `pytest` + `tsc --noEmit` + `vite build` 合并为本地验收命令。

### 11. `🟡 Major` 4 期 21 组文件的长交付周期存在“半途停滞成为缝合怪”的演化风险
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Detailed Implementation Plan`（P0–P3）。
- **裁决建议**：将最小可独立止损闭环前移至“P0 + P1（React 极简前台 + CLI 发布与运维）+ 尽早下线 `dashboard.py`”，避免长期卡在半套 React + 半套只读 Streamlit 状态。

### 12. `🟢 Nit` 缺少文档级常量与术语基准表，导致跨章节规范漂移
- **引用**：`docs/designs/frontend-backend-split-and-release-governance.md` — `## Overview`、`## Goals`、`## Detailed Implementation Plan`。
- **裁决建议**：在文档首部增设“全局常量与命名基准表”统一版本号格式、时间窗与配置键名。
