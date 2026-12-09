# AStock Quant 前后台双端重构与显式发布治理设计文档

*   **Author:** minrongli
*   **Status:** Proposed (Revised after Goldfish Review)
*   **Date:** 2026-12-09

## Overview

AStock Quant 是一套运行在个人 MacBook 本机上的日频 A 股量化决策与双账本管理系统（Python 3.12，本地 SQLite `data/quant.db` 存有约 282 万行日线与 **1,808 只标的**：1,801 只纯 A 股 + 4 只跨类避险 ETF + 3 只风格基准 `style_benchmarks`，核心应用门面为 `src/astock_quant/service.py`）。系统当前通过 3,114 行单文件 Streamlit 看板（`src/astock_quant/web/dashboard.py`）同时承载日常看单下单、双账本记账、数据运维、回测与因子研究。

本设计将彻底废弃现有 Streamlit 看板，按 **P0–P3 四期**重构为**仅运行于本地 MacBook（`127.0.0.1`）**的 React + 后端 API 前后台双端系统：

*   **极简前台**：严格聚焦交易日 14:30 持仓建议与盘后复盘两项日常动作，排除配置与研究干扰，支持模拟盘（`paper`）/实盘（`live`）强视觉隔离切换、手动触发最新 14:30 实时盘口计算、展开单标的止损位与推荐理由，以及下单后幂等确认成交或跳过。
*   **研究与运维后台**：承接数据同步/质量体检/热备恢复/清理压缩、标的池与基本面排雷、完整双账本管理、个股 K 线与因子诊断、回测/四变体执行差距/敏感性、因子实验室、Walk-Forward 与实验台以及策略/风控/因子参数编辑，所有长耗时作业通过独立异步作业队列执行。
*   **显式发布治理**：后台对策略模型、风控档位、因子配置与逻辑标的池的改动均隔离在草稿态，须经结构化 Diff 预览并显式“发布”后生效，支持版本历史与 $O(1)$ 回滚（纯指针原子切换）；React 前台、`astock daily` CLI 与 Webhook 统一消费同一份已发布生产配置。

## The Problem

当前单文件 Streamlit 架构与直写配置模式在实际交易与研究迭代中暴露出五类具体痛点与工程缺陷：

1.  **交易窗口界面干扰与交互受限**：[`src/astock_quant/web/dashboard.py`](../../src/astock_quant/web/dashboard.py) 将 5 个高频/低频页面混装在单一入口，视觉与交互受限于 Streamlit 整页重跑模型；同时全端口径不统一（CLI 绿买红卖与 Web 红买绿卖相反，且历史文案中的 `14:40–14:55` 与实际 `14:30–14:55` 决策窗口表述混用），在尾盘窗口期增加误操作与看错 `paper`/`live` 账本的风险。
2.  **研究调参与实盘生产无隔离，且存在配置四源脑裂**：[`src/astock_quant/config.py`](../../src/astock_quant/config.py) 与 [`src/astock_quant/service.py`](../../src/astock_quant/service.py) 将设置直接写入 `config/user.yaml` 并即时生效，[`src/astock_quant/data/universe.py`](../../src/astock_quant/data/universe.py) 中 6 个函数直接读写全局 `watchlist` 表，且策略类环境变量无条件覆写 YAML。结果后台试错会直接污染当日 14:30 建议，且 Web、CLI（`astock daily`）与 Webhook 可能读到不同策略参数，数据库热备恢复时也会与磁盘 `user.yaml` 版本错位。
3.  **长耗时任务阻塞前台并争抢 SQLite 写锁**：1,808 只标的 8 线程增量同步需约 95 秒、回测/Walk-Forward/因子研究耗时约 30–180 秒且内存峰值达 1–3 GB、14:30 实时盘口计算需约 28 秒。当前在同进程同步执行且存储层默认使用 deferred 事务（读升写会绕过 15 秒 `busy_timeout`），同时热备恢复直接删除 `-wal`/`-shm` 并替换文件，在多进程/并发下存在锁错与在线损库风险。
4.  **成交确认缺乏幂等保护与部分成交余量追踪**：交易流水表缺少唯一幂等键约束，前端连点或请求重试会造成重复记账扣资；未确认尾盘建议单未绑定发布版本且按 `code:side` 粗粒度去重，导致部分成交后剩余未成交建议单消失；待同步公司行为（Corporate Actions，CA，含除权除息）事件仅弱提示，易造成除权日误判止损。
5.  **单次全量重写风险不可控**：现有 4 个自动化测试文件耦合于 `web/dashboard.py`，若一次性重写全部 3,114 行代码并删除旧看板，开发周期长且回归风险集中。

## Goals

*   **G1｜极简无干扰前台**：本地浏览器前台仅提供「14:30 持仓建议」与「盘后复盘」；`live` 与 `paper` 采用高对比视觉隔离与弹窗二次账本锁定；单次下发裁剪后的轻量决策数据传输对象（Data Transfer Object，DTO，载荷控制在 20–50 KB，上限 < 100 KB，不再传输全池 1,808 只完整明细）；支持单飞限流触发 14:30 实时盘口计算（带服务端推送事件 Server-Sent Events，SSE 异步进度展示）、展开单只标的止损/移动止盈/触发价/推荐理由，以及带幂等键的逐笔/批量确认成交（支持修改实价实股、保留部成余量、标记跳过，并在存在待处理 CA 时置顶阻断提醒）；全端统一红买绿卖与「尾盘决策 14:30–14:55」口径（彻底废弃旧 `14:40–14:55` 表述）。
*   **G2｜显式发布与三端一致消费**：策略模型、风控档位、因子配置与逻辑标的池均通过「草稿编辑 → 结构化 Diff 预览 → 显式发布 → 版本历史与 $O(1)$ 回滚」流转，统一存储于 SQLite Schema v8 发布版本表，由唯一生效发布指针驱动 React 前台、`astock daily` CLI 与 Webhook 消费完全一致的生产配置；生产入口停止使用 `config/user.yaml` 与策略类环境变量覆写生产配置，仅保留数据库路径、日志级别、Webhook URL 与监听端口等本机基础设施配置（缺失有效发布版本时 Fail-Closed 报错，绝不静默回退）。
*   **G3｜控制面与数据面解耦**：策略发布与回滚仅切换控制面指针，永不删除或篡改历史行情、历史时点快照（Point-in-Time，PIT）标的池记录、双账本持仓与成交流水；日线同步覆盖「已发布池 ∪ 活跃草稿池 ∪ 当前持仓 ∪ 风格基准（`style_benchmarks`）」；原 `watchlist` 表在 v8 后冻结为只读废弃表，标的元数据与基本面排雷结果归属数据面主表；若发布新版本或回滚移除了已持仓标的，该标的自动进入**保护态**（继续同步行情、计算止损并允许卖出，仅禁止新开仓/加仓），杜绝孤儿持仓。
*   **G4｜后台全量异步化与 SQLite 并发安全**：同步、回测、Walk-Forward、因子研究、ML 训练、基本面排雷与标的池同步全部由独立 Worker 子进程经持久化作业队列异步执行，支持进度回报、取消与进程异常重启后的僵尸任务自动回收；写事务统一 `BEGIN IMMEDIATE`，`14:25–15:05` 写保护窗口默认让路重型写入任务（含在途任务批边界让步重排），热备恢复与 `VACUUM` 实行跨进程排他维护锁与父进程冷替换编排。
*   **G5｜现有策略零删除与无损迁移**：不删除、不改写 `src/astock_quant/strategy/` 下任何现有策略算法代码（`alpha_static`/`alpha_icir`/`alpha_ml`、29 经典因子、风控、仓位与回测核心保持不变），原有 225 项回归测试继续作为验收基线；Schema v8 升级前自动执行在线热备，并将现有 `default.yaml` + `user.yaml` + `watchlist` 无损导入为初始生效版本 `v1`（旧 `config/user.yaml` 仅停止读取，不强制删除本地文件）。
*   **G6｜按 P0–P3 分期交付并彻底下线 Streamlit**：每期具备独立可验证交付门槛与端到端可运行性（P0 即为旧看板加只读护栏，P1–P2 保留只读 `astock ui --legacy` 兜底后台/研究入口）；P3 完成全部后台研究页面迁移并以 API 契约测试替代原有 4 个耦合 `dashboard.py` 的测试后，彻底删除 `dashboard.py` 与 `streamlit` 依赖。

## Non-Goals

*   **不做手机端界面适配、公网域名暴露、内网穿透（Cloudflare Tunnel / FRP / Tailscale）与公网鉴权系统**（仅在本地 MacBook 电脑端运行，绑定 `127.0.0.1`）。
*   **不做多用户、多租户或 RBAC 权限管理**（严格个人单用户工具）。
*   **不做券商自动下单对接（QMT / PTrade）或分钟级/逐笔高频行情引擎**。
*   **不引入 PostgreSQL、Redis、Celery 等外部重型运维中间件**（保持单机 SQLite + 独立 Python Worker 子进程架构）。
*   **不将首屏毫秒级优化或服务端渲染（Server-Side Rendering，SSR）作为验收目标**。
*   **不在本次重构中修改底层 Alpha 策略算法或提前耦合数据纵深二期任务（Data Depth Phase 2，D2，如 ETF 官方公司行为）**。

## Open Questions

当前无未决架构问题。原 OQ1（单命令双子进程托管）、OQ2（单一 React 前端工程同源托管）与 OQ3（`lightweight-charts` + `echarts` 双图表库及 Pydantic JSON Schema 表单）的裁决理由已归档至下方 `Alternatives Considered`（Alternative E / F / G）。

## Critical User Journeys (CUJs)

### CUJ 1: 14:30 尾盘看单、手动触发实时盘口重算、幂等确认成交与跳过

*   **Given**: 系统已激活生产版本 `vN`，后端本地监听 `127.0.0.1`，用户在工作日 `14:30–14:55` 尾盘决策窗口打开前台页面并处于 `live` 实盘视图（顶栏显示高对比红橙实盘标识与 `vN` 编号）。
*   **When**: 用户点击「刷新最新 14:30 盘口」触发一次异步重算（若当前版本已有进行中的 `preclose` 任务则直接复用进度），待计算完成后展开某只建议买入标的查看止损位、移动止盈与推荐理由；在券商 App 完成部分或全部下单后，于对应建议单卡片修改实际成交价/股数并点击「确认成交」（即使因误操作连点两次），或对不打算执行的建议单点击「跳过」。
*   **Then**: 前端仅渲染裁剪后的可执行单/持仓/Top 观察，重算期间不阻塞页面且不重复向免费行情源发起并发拉取；重复提交同一批次幂等键仅入账一次，账本现金与持仓与 `astock account status` 误差 `<= 1e-6`（金额精确到分）；买入严格校验 100 股整数倍（卖出仅零股全卖豁免），超额成交返回 `409 Conflict`；若为部分成交，原建议单保留剩余待成交股数而不静默消失；若处于 14:30 前预览态（`is_intraday_preview=true`），确认按钮保持锁定并明示预览状态。
*   **Edge & Failure Paths**:
    *   **行情源超时/拉取失败**：异步重算标为 `failed`，前台继续展示上一份有效快照并高亮 `generated_at` 过期时长与「重试刷新」按钮，绝不清空页面。
    *   **SSE 断线重连**：前端监听 SSE 连接断开后按指数退避（1s/2s/4s）自动重连，并回退轮询任务状态接口直至终态，确保进度条不卡死。

### CUJ 2: 15:35 盘后复盘与待处理除权阻断核对

*   **Given**: 收盘后 `astock daily --slot review`（或后台异步同步任务）已完成当日日线同步与双源对账，且某持仓标的在当日存在尚未同步至账本的除权除息事件（`pending_corporate_actions`）。
*   **When**: 用户打开前台「盘后复盘」页并切换查看 `paper` 与 `live` 账本。
*   **Then**: 页面清晰展示当日持仓 PnL 拆解、相对昨日的信号变化（Delta）、回撤风控护栏（Drawdown Guard，`dd_guard`）状态、次日临界观察价与止损警戒价，并在顶部以高优先级阻断横幅提示待处理 CA 标的与跳转后台同步入口，防止用户基于未除权成本误判次日止损位；全端方向颜色严格遵循红买绿卖。

### CUJ 3: 后台草稿调参/换池、异步回测验证与显式发布

*   **Given**: 当前生效生产版本为 `v1`（`alpha_static` + 既有标的池），用户希望在后台测试新的风控阈值与调整后的标的池。
*   **When**: 用户在后台草稿区修改风控参数与逻辑标的池（草稿增删标的），触发后台异步同步新增标的日线并提交异步回测与 Walk-Forward 验证；在点击「发布」之前，前台与 `astock daily` 被触发执行；验证通过后，用户在后台查看草稿与 `v1` 的结构化 Diff 并填写发布说明点击「发布为 `v2`」。
*   **Then**: 在点击发布前，所有草稿修改与异步回测均隔离在草稿上下文中，前台与 `astock daily` 仍 100% 按 `v1` 生成决策且无 SQLite 锁错；发布完成后，生效版本指针原子切换为 `v2`，前台页面立即提示已有新发布版本并可按需重算，同日若已有 `v1` 成交记录，重算后的新建议单自动按当日实际成交与持仓扣减，旧版本未终结建议单标记为 `superseded`；后续 `astock daily` 与 Webhook 自动消费 `v2`。

### CUJ 4: 生产配置一键回滚与脱池持仓保护态

*   **Given**: 生产版本已升级至 `v2` 且账本在 `v2` 下买入了标的 `SH600XXX`；原 `v1` 的逻辑标的池中不包含 `SH600XXX`。
*   **When**: 用户在后台发布历史中将生产版本一键回滚至 `v1`，随后运行盘后复盘或 `astock daily --no-notify`。
*   **Then**: 回滚在 $O(1)$ 时间内原子切回 `v1` 不可变快照（`release_id == 1`）并写入发布审计日志，且**不篡改或删除**任何历史日线、历史 PIT 快照与双账本成交流水；前台、CLI 与 Webhook 统一命中 `v1` 哈希；已持仓的 `SH600XXX` 自动进入**保护态**（不进入策略横截面打分，仅走退出通道评估硬止损/移动止盈与卖出建议，且后端强拒买入确认），不会沦为孤儿持仓。

### CUJ 5: 交易窗口并发保护、崩溃恢复与安全热备恢复

*   **Given**: 后台存在正在排队或运行的重型数据同步/回测任务，或用户需要在后台执行数据库热备恢复 / `VACUUM`。
*   **When**: (a) 时间进入 `14:25–15:05` 写保护窗口；(b) Worker 进程在执行长任务途中异常崩溃后重启；(c) 用户在后台发起从备份文件恢复数据库（含误选损坏备份文件场景）。
*   **Then**: (a) 写保护窗口内新提交的重型写任务自动延后至 `15:05`，在途同步任务在当前 ≤ 100 只批次提交后主动让出写锁并重排至 `not_before=15:05`，不阻塞前台 `14:30–14:55` 查单与确认成交；(b) Worker 重启时自动扫描 `data/ops.db` 并将遗留僵尸 `running` 任务标为 `failed` 并释放单飞锁；(c) 恢复前先校验备份文件 `PRAGMA integrity_check` 与 Schema 兼容性（损坏备份直接返回 `400 Bad Request` 拒绝恢复，不触碰生产库）；校验通过后由父进程托管器编排冷替换（API 进入 `503 Maintenance` → 停 Worker → 跨进程排他锁 → 在线备份 API 生成 `pre_restore` 并替换 → 重启 API 与 Worker 彻底刷新连接与缓存），杜绝自覆盖与旧句柄损库。

## Technical Plan (Architecture)

### 1. 系统总体拓扑与进程模型

系统采用单机双子进程托管架构，全部监听本地回环地址 `127.0.0.1`（零公网暴露），并将运维作业控制库 `data/ops.db` 与业务主库 `data/quant.db` 物理分离以彻底消除数据库恢复时的自指覆写悖论：

```text
                        本地浏览器 (http://127.0.0.1:8000)
                       ┌──────────────────┬───────────────────┐
                       │  /front/* 前台    │   /admin/* 后台    │
                       │ (14:30建议/复盘)  │ (数据/研究/发布)   │
                       └────────┬─────────┴─────────┬─────────┘
                                │                   │
┌───────────────────────────────▼───────────────────▼───────────────────────────────┐
│                  astock ui 父进程托管器 (web_server/supervisor.py)                  │
│   · 单实例锁 (.supervisor.lock)  · 进程组清理 (os.killpg)  · 休眠唤醒时钟跳转守卫    │
│   ┌─────────────────────────────────────┐   ┌──────────────────────────────────┐  │
│   │  子进程 A: FastAPI + Uvicorn         │   │  子进程 B: 独立异步 Worker        │  │
│   │  · 托管 frontend/dist 静态资源       │   │  (python -m astock_quant.jobs.worker)│
│   │  · /api/front/* (裁剪DTO/单飞/幂等)  │   │  · 轮询 ops.db 异步作业队列       │  │
│   │  · /api/admin/* (草稿/发布/运维/账本)│   │  · 三档锁: READONLY/WRITE/MAINT  │  │
│   │  · SSE 推送任务阶段进度              │   │  · 启动自动回收僵尸 running 任务  │  │
│   └───────────┬──────────────────┬──────┘   └──────────┬──────────────────┬────┘  │
└───────────────┼──────────────────┼─────────────────────┼──────────────────┼───────┘
                │                  │                     │                  │
                ▼                  ▼                     ▼                  ▼
┌───────────────────────────────────────┐   ┌───────────────────────────────────────┐
│   SQLite data/ops.db (作业与维护控制)  │   │ SQLite data/quant.db (Schema v8, WAL) │
│   · async_jobs (持久化任务/进度/单飞)  │   │ · 控制面: 发布快照/草稿/审计日志/指针  │
│   · maintenance_state (503 维护标志)   │   │ · 数据面: 行情/主数据/PIT快照/双账本   │
└───────────────────────────────────────┘   └───────────────────▲───────────────────┘
                                                                │
                  astock daily (CLI / macOS launchd 14:30 & 15:35)
                  · 读取同一生效发布指针  · 严格遵循全局统一锁序 (.maintenance → .daily_runner)
```

*   **单命令托管与生命周期安全**：`astock ui [--host 127.0.0.1] [--port 8000]` 启动父进程托管器，同时拉起 Uvicorn 与独立 Worker 子进程（统一入口 `python -m astock_quant.jobs.worker`）。托管器持有 `data/.supervisor.lock` 防止多开冲突；子进程均以独立进程组启动，收到 `SIGINT`/`SIGTERM` 时先通知优雅停机，超时 10 秒后通过 `os.killpg` 整组清理杜绝孤儿进程；Worker 异常退出时按指数退避（`1s → 2s → 4s → 8s`，最多连续 5 次）重启并触发僵尸任务回收；托管器同时监控单调时钟与墙钟差值（MacBook 合盖休眠唤醒检测），若检测到时钟跳跃 > 60 秒则自动刷新心跳容错并校验当前是否已跨出交易窗口，防止误触发过期任务。
*   **三段式时间窗口统一约定**：
    *   **尾盘决策窗口（`14:30–14:55`）**：全端（React 前台、CLI、Webhook、文档）统一使用的业务决策与确认成交窗口（彻底废弃旧版 `14:40–14:55` 口径）。
    *   **SQLite 写保护窗口（`14:25–15:05`）**：提前 5 分钟预热保护、延后 10 分钟缓冲，期间 `preclose_refresh` 与 `trades/confirm` 最高优先级放行，其余重型写任务与维护任务让路至 `15:05`。
    *   **盘后复盘窗口（`15:35+`）**：执行全池日线增量同步、双源对账与复盘报告生成。

### 2. 控制面/数据面解耦与版本治理模型

Schema v8 在 `data/quant.db` 内严格区分**控制面**与**数据面**，并将异步作业队列下沉至独立的 `data/ops.db`（具体建表 DDL、索引与迁移脚本见 `Detailed Implementation Plan`）：

1.  **不可变发布快照与纯指针 $O(1)$ 回滚**：
    *   每次发布在不可变发布快照表生成新版本（版本标签统一为 `v1`、`v2`、…、`vN`，含规范化配置与冻结生效标的清单及 SHA-256 哈希）。
    *   当前生产版本由全局生效指针指向；**回滚锁定为纯指针原子切换**（仅将指针切回目标历史 `release_id`，不在发布表新建回滚行），同时向独立的发布审计日志表追加一条不可变 `publish` / `rollback` 记录。
2.  **草稿态与乐观锁**：
    *   后台所有参数与标的池修改写入草稿表（带递增 `revision` 乐观锁），任何草稿保存与发布请求必须携带 `expected_revision`（发布与回滚还须校验 `expected_active_release_id`），冲突一律返回 `409 Conflict`。
3.  **`watchlist` 废弃与主数据分离**：
    *   “标的成员资格”由控制面发布快照/草稿管理；“标的元数据（名称、资产类型、涨跌停幅度）与季度基本面排雷结果”归属数据面 `instruments` 主表。
    *   v8 迁移将既有 `watchlist` 无损导入 `v1` 后，`watchlist` 标记为只读废弃表，所有标的池与排雷函数重构为显式接收目标代码列表与 `release`/`draft` 上下文，不再隐式读写 `watchlist`。
4.  **交易幂等、部分成交与跨版本同日扣减状态机**：
    *   **幂等键粒度**：前端每次提交确认批次生成 `<submission_batch_uuid>`，后端按 `<submission_batch_uuid>:<code>:<side>` 生成每笔成交的幂等键；同一批次重试命中唯一索引直接返回既有成交记录，而同一建议单后续二次分批部分成交使用新的批次 UUID，互不冲突。
    *   **批量原子性与交易校验**：批量确认按“先卖后买”顺序包裹在单个 `BEGIN IMMEDIATE` 事务中全成或全败；买入严格校验 100 股整数倍，卖出仅零股全卖豁免；若累计确认股数超过建议股数（超额成交），返回 `409 Conflict` 拒绝。
    *   **同日跨版本重算扣减**：同日从 `v1` 切换至 `v2` 并重算决策时，系统基于当日真实 `trades` 流水与最新 `positions` 重新核算净剩余建议股数，并将旧版本未终结的 `order_confirmations` 统一标记为 `superseded`，避免重复建议或丢失已成交扣减。
5.  **历史信号版本隔离与 v8 无损导入**：
    *   每日信号报告主键扩展纳入 `release_id`，迁移前历史存量行统一赋哨兵值 `release_id = 0` 以区别于正式治理后的 `v1`；v8 迁移前自动热备并无损导入既有 `default.yaml` + `user.yaml` + `watchlist` 为 `v1`（不删除本地 `user.yaml`）。

### 3. 配置所有权矩阵、无状态服务与“内核零侵入”策略隔离

*   **`AppConfig` 9 个子模型与 7 个环境变量穷举归属矩阵**：

| 配置项 / 环境变量 | 归属平面 | 生产加载来源 | 说明 |
| :--- | :--- | :--- | :--- |
| `DatabaseConfig`、`NotifyConfig` | 基础设施面 | `default.yaml` + `local.yaml` + 基础设施 env | 仅本机有效，绝不写入发布快照或前端产物 |
| `StrategyConfig`、`RiskProfile`（3 档）、`WatchlistSeed`（逻辑池规则） | 发布控制面 | SQLite `config_releases` / `config_drafts` | 受草稿 Diff、发布与 $O(1)$ 回滚治理 |
| `MarketConfig`、`FeeConfig`、`AccountConfig`、`BacktestConfig` | 基准/账本配置面 | `default.yaml`（`FeeConfig` 支持账本表覆盖） | 与研究回测或账本运行时绑定，不随策略发布热改 |
| `ASTOCK_DB_PATH`、`ASTOCK_NOTIFY_WEBHOOK_URL`、`ASTOCK_NOTIFY_PROVIDER`、`ASTOCK_NOTIFY_ENABLED`（及新增 `ASTOCK_LOG_LEVEL`） | 基础设施面 | 环境变量（最高优先级） | 生产路径放行，允许按本机环境配置 |
| `ASTOCK_ACTIVE_PROFILE`、`ASTOCK_SCORING_MODE`、`ASTOCK_CFG__*` | 已废弃策略覆写 | **生产入口强制屏蔽** | 仅在旧 `load_config()` 保留以兼容既有 225 项单测；线上 `for_release` / `for_draft` / `daily_runner` 严格忽略并在缺失 `active_release_id` 时 Fail-Closed 报错 |

*   **内核零侵入 + 外围双通道（解决 G5 与脱池持仓保护态冲突）**：
    *   为严格履行 G5（零修改 `src/astock_quant/strategy/`），`QuantService` 仅将当前发布池 `resolved_universe` 送入 `strategy/` 进行横截面因子打分与排名，绝不将脱池持仓混入打分池污染排名。
    *   对于不在 `resolved_universe` 中但当前账户仍有持仓的标的，在外围编排层标记 `protected_holding=True`，走独立的 **Exit-Only Overlay** 通道直接调用既有单标的硬止损/移动止盈评估函数生成卖出建议；同时在 `allocator` 与 `POST /api/front/trades/confirm` 后端双层强拒受保护标的的 `BUY` 请求（返回 `409 Conflict`）。
*   **消除可变单例与线程安全漏洞**：
    *   `QuantService` 通过无状态工厂 `for_release` / `for_draft` 绑定单次请求/任务级不可变快照；行情同步返回不可变报告对象；数据库读路径使用只读连接（且在活跃写事务内强制复用当前线程写连接以保证读己之写），写路径全量经 `BEGIN IMMEDIATE` + 退避重试；FastAPI 端点统一采用同步 `def` 在独立线程池执行，杜绝跨 `async def` 协程污染线程局部事务状态。
    *   同步范围默认覆盖 `active_release.resolved_universe ∪ draft.resolved_universe ∪ all_held_positions ∪ style_benchmarks`；决策缓存指纹纳入 `release_id` 与 `content_hash`，并在发布、回滚或 `trades/confirm` 成交落账后主动失效。

### 4. 独立 Worker 子进程、三档锁分级与进程外安全恢复

Worker 子进程以单主循环轮询 `data/ops.db` 的 `async_jobs` 表，按 `lock_class` 调度执行；全系统（Web、Worker、CLI、`daily_runner`）严格遵循**统一全局锁序：先获取 `data/.maintenance.lock`（常规任务 `LOCK_SH`，维护任务 `LOCK_EX`），再获取 `data/.daily_runner.lock`**，杜绝双锁交叉死锁。`.maintenance.lock` 文件内写入 `{pid, acquired_at, ttl_sec}`，若持锁 PID 不可达或超过 TTL（默认 600 秒）则自动判定为陈旧锁并回收。

| 锁级别 | 覆盖任务 | 执行隔离机制 | 写保护窗口（`14:25–15:05`）策略 |
| :--- | :--- | :--- | :--- |
| `CPU_READONLY` | 回测、四变体执行差距、敏感性、因子实验室、Walk-Forward、ML 训练、诊断重算 | 以 `spawn` / `subprocess.Popen(start_new_session=True)` 派生隔离执行子进程（macOS 下严禁 `fork` 防止 SQLite/BLAS 状态损坏），支持 `SIGTERM` 整组取消与独立内存回收；计算期只读连接，结束时短事务写结果 | 允许运行（不持 SQLite 写锁；并发数上限 = 1 防争抢本机 CPU） |
| `DATA_WRITE` | 全池/增量日线同步、标的池预设同步、季度排雷、历史快照回填、14:30 盘口刷新 | 单写串行执行；全池同步按批提交短事务（每批 ≤ 100 只）；`preclose_refresh` 带版本绑定单飞键 `preclose:<trade_date>:<active_release_id>` 并遵守统一锁序 | `preclose_refresh` 最高优先级放行；新提交重型写任务默认延后至 `15:05`；**在途同步任务每完成 ≤ 100 只批次即检查时钟，若进入 `14:25–15:05` 则主动提交当前批次、释放锁并重排剩余批次至 `not_before=15:05`**（除非显式勾选强制执行） |
| `MAINTENANCE_EXCLUSIVE` | `data_restore`、`data_vacuum`、`data_prune` | 由 `supervisor.py` 编排冷维护：先校验备份文件完整性 → 写入 `ops.db` 维护标志通知 API 返回 `503 Maintenance` → 停止 Worker 并获取 `.maintenance.lock (LOCK_EX)` → 执行 `PRAGMA wal_checkpoint(TRUNCATE)` → 用 `sqlite3.Connection.backup` 生成 `pre_restore` 快照并安全替换 `quant.db` → 清理维护标志并重启 API 与 Worker（彻底刷新所有进程连接与 Schema 缓存） | 交易窗口默认禁止触发（需显式二次确认） |

*   **崩溃恢复**：Worker 启动时扫描 `data/ops.db` 中 `status='running'` 且 `worker_pid` 不可达或心跳超时（> 60 秒）的任务，统一置为 `status='failed'`（`error_message='worker_interrupted'`）并释放 `dedupe_key` 占位。

### 5. REST + SSE API 契约（`/api/front/*` 与 `/api/admin/*`）

所有接口返回统一 JSON 结构，数值保留原始精度由后端同时提供语义标签，全端统一 A 股红买绿卖口径；P1 起将后端 `openapi.json` 自动同步生成 `frontend/src/api/types.ts` 作为前后端契约门禁。

#### 5.1 前台窄接口（`/api/front/*`）
*   `GET /api/front/decision?account=paper|live&mode=preclose|review`
    *   仅返回裁剪后的 `FrontDecisionDTO`（目标载荷 20–50 KB，硬上限 < 100 KB，不下发 1,808 只全量明细）：含 `release_id`、`version_tag`、`content_hash`、`has_newer_release`、`generated_at`、`age_seconds`、`is_intraday_preview`、`account_summary`、`market_regime`、`dd_guard`、`pending_corporate_actions`、`actionable_orders`（含 `suggested_shares`/`confirmed_shares`/`remaining_shares`/`status`）、`holdings`（含 `protected_holding` 标识）、`top_candidates`（前 15 只观察）、`review_delta`、`daily_pnl_breakdown`、`conditional_orders`。
*   `GET /api/front/decision/symbol/{code}?account=paper|live&mode=preclose|review`
    *   按需展开单只标的详情：硬止损价、移动止盈价、临界买入/止损触发价、4 维因子贡献分与可执行/阻断理由。
*   `POST /api/front/decision/refresh`
    *   入参 `{account, mode: "preclose"}`；基于版本绑定单飞键 `preclose:<trade_date>:<active_release_id>` 提交 `preclose_refresh` 作业（同版本已有运行中任务直接复用返回 `{job_id, reused: true}`，30 秒冷却键同样绑定 `active_release_id`，版本切换后自动解冻）。
*   `GET /api/front/jobs/{job_id}` & `GET /api/front/jobs/{job_id}/events`（SSE）
    *   推送 28 秒重算阶段进度（加载日线 → 拉取实时盘口 → 截面打分 → 组合分配 → 落盘完成），支持 `Last-Event-ID` 断线重连与普通 GET 轮询降级。
*   `POST /api/front/trades/confirm`
    *   入参 `{account, trade_date, expected_active_release_id, submission_batch_uuid, entries: [{code, side, shares, price, note}]}`。
    *   校验：`is_intraday_preview=true`、版本不匹配、受保护标的 `BUY`、非 100 股整数倍买入（零股全卖除外）或超额成交一律返回 `409 Conflict`；按 `<submission_batch_uuid>:<code>:<side>` 幂等并在单个 `BEGIN IMMEDIATE` 事务内执行“先卖后买”全批原子记账，更新 `order_confirmations.remaining_shares` 并主动失效当日决策缓存。
*   `POST /api/front/orders/skip`
    *   入参 `{account, trade_date, expected_active_release_id, idempotency_key, code, side, reason}`；将指定建议单在 `order_confirmations` 中幂等标记为 `skipped` 并失效当日决策缓存。

#### 5.2 后台全量接口（`/api/admin/*`）
*   **配置与发布中心**：
    *   `GET /api/admin/config/schema`：导出 Pydantic `StrategyConfig`、`RiskProfile`、`UniverseConfig` 的 JSON Schema + 中文分组/控件元信息（`ui_schema`）。
    *   `GET /api/admin/draft` / `PUT /api/admin/draft`（强制校验 `expected_revision`，冲突返 `409`）/ `POST /api/admin/draft/reset`。
    *   `GET /api/admin/draft/diff`：返回草稿相对当前生效发布版本的结构化字段级 + 标的池增删 Diff。
    *   `POST /api/admin/releases/publish`（入参 `{note, expected_revision, expected_active_release_id}`）/ `GET /api/admin/releases` / `GET /api/admin/releases/{release_id}` / `POST /api/admin/releases/{release_id}/rollback`（入参 `{note, expected_active_release_id}`）。
    *   `POST /api/admin/draft/universe/add|remove|toggle-regime|decouple-etfs`：编辑草稿逻辑标的池（不直接改生产）。
*   **异步作业与数据运维**：
    *   `POST /api/admin/jobs`（提交同步/预设扩容/排雷/回填/回测/四变体对比/敏感性/因子研究/Walk-Forward/热备/清理/压缩/排他恢复）/ `GET /api/admin/jobs` / `GET /api/admin/jobs/{job_id}` / `GET /api/admin/jobs/{job_id}/events` / `POST /api/admin/jobs/{job_id}/cancel`。
    *   `GET /api/admin/data/health` / `GET /api/admin/data/audit` / `GET /api/admin/data/backups` / `POST /api/admin/data/backup` / `POST /api/admin/data/restore`。
*   **双账本、诊断与研究实验台**：
    *   `GET /api/admin/accounts/{account}/summary|trades|nav|cashflows|pending-ca`。
    *   `POST /api/admin/accounts/{account}/import-pos|adjust-cash|cashflow|trade|apply-ca|corporate-action|fees|reset`。
    *   `GET /api/admin/alpha-models`：返回已注册 Alpha 引擎列表及其对 Factor Lab 的支持标记。
    *   `GET /api/admin/diagnostics/{code}?range=120d|250d|all&source=release|draft`：返回 OHLCV、MA/BOLL/MACD/RSI 指标序列、因子得分拆解与参考止损线。
    *   `GET /api/admin/experiments`（按 `dataset_hash` 分组展示历史实验与缩减夏普比率 Deflated Sharpe Ratio，DSR）/ `DELETE /api/admin/experiments/{exp_id}`。

### 6. React 前端工程架构与双图表/Schema 表单方案

*   **单一工程按路由隔离**：新建 `frontend/`（React 19 + TypeScript + Vite + React Router v7 + TanStack Query + Tailwind CSS）。构建产物输出至 `frontend/dist/`，由 FastAPI 同源静态托管（未构建时通过容错守卫优雅降级而非启动崩溃）：
    *   `/` 重定向至 `/front`；
    *   `/front` 与 `/front/review`：独立极简布局，**无任何后台菜单、无配置开关**；`live` 实盘顶栏使用红橙高对比警示条 + 固定 `LIVE 实盘` 标识与确认弹窗二次账本锁定，`paper` 使用蓝灰顶栏；存在待处理 CA 时顶部置顶阻断横幅并提供跳转 `/admin/ledger` 的单向链接；
    *   `/admin/*`：桌面研究与运维工作台，顶部常驻「当前生产 `vN` + 草稿未发布变更计数」状态条，含 6 个子模块：发布中心（草稿/Diff/历史回滚）、任务与数据运维、标的池与排雷、双账本管理、个股诊断、研究实验室（回测/因子/Walk-Forward/实验台）。
*   **双图表库分工与统一主题**：
    *   **K 线主图（`lightweight-charts`）**：仅用于「个股/ETF 诊断」主图，渲染日 K 蜡烛图、MA/BOLL 均线与布林带、水平止损/移动止盈/临界触发价线与成交量柱图，提供类行情软件的流畅拖拽缩放。
    *   **统计与多维图表（`echarts`）**：承接其余全部图表——净值与基准对比曲线、回撤面积图、相关性矩阵热力图、4 维因子柱图、因子三分位分层与 IC 时序图、Walk-Forward 分窗口对比图，以及与 K 线通过共享时间区间状态联动的 MACD/RSI 指标副图。
    *   通过单一共享主题文件 `frontend/src/theme/chartTokens.ts` 统一两套图表库的红涨绿跌配色（买/涨 `#dc2626`、卖/跌 `#16a34a`）、网格色与字体栈。
*   **Pydantic JSON Schema 驱动配置表单**：
    *   策略模型、三档风控参数、因子权重与标的池过滤参数由后端 `GET /api/admin/config/schema` 输出 JSON Schema 与 UI 分组声明，前端通过轻量声明式表单渲染器按分组生成带类型/范围校验的输入控件；变更实时写回草稿（携带 `expected_revision`），发布前在专用 Diff 视图逐项核对「旧值 → 新值」。

## Alternatives Considered

### Alternative A: 手机优先前台 + 公网域名接入（Cloudflare Tunnel + Access 或 Tailscale）

*   **Pros**: 交易日 14:30 不在电脑前时也可在手机浏览器查看持仓建议并确认成交。
*   **Cons**: 需要维护公网穿透链路、边缘零信任认证、MacBook 休眠唤醒与外部 14:35 死信心跳监控；前台可写账本与触发 28 秒全池拉行情的接口暴露在公网增加了安全与限流防护成本。
*   **Reason for Rejection**: Rejected by author: 当前仅在本地 MacBook 电脑端使用，暂不做手机端与公网接入，优先消除公网安全暴露与穿透运维复杂度（架构上保留 `/api/front/*` 窄接口边界以便未来按需扩展）。

### Alternative B: 一次性全量重写前后台并立即删除 Streamlit

*   **Pros**: 无新旧前端共存过渡期，一步到位统一技术栈。
*   **Cons**: `dashboard.py` 含 3,114 行与 5 个复杂页面，且有 4 个既有回归测试强耦合旧看板；一次性重写周期长、回归风险集中，在全部研究图表完工前无法先验收发布治理与极简前台。
*   **Reason for Rejection**: Rejected by author: 风险与周期不可控，确定采用 P0–P3 分期推进，每期具备独立可验证门槛。

### Alternative C: 仅做极简 React 前台 + 永久保留 Streamlit/CLI 作为后台

*   **Pros**: 开发与维护工作量最低，可省去大部分桌面研究图表重写成本，将精力集中在策略研究与 D2 数据补全。
*   **Cons**: 需长期并行维护 Streamlit 与 React 两套前端技术栈；后台依然受限于 Streamlit 同步重跑交互模型，无法在统一工作台内完成草稿 Diff 发布与异步任务监控。
*   **Reason for Rejection**: Rejected by author: 不符合彻底废弃 Streamlit、前后台统一迁至 React 体系的目标。

### Alternative D: 使用 Git / 多份 YAML 文件管理发布历史与回滚

*   **Pros**: 人类可直接用 `git diff` 查阅纯文本配置历史，无需新增数据库表。
*   **Cons**: 与 `data/quant.db` 的在线热备和恢复割裂（恢复数据库时磁盘 YAML 不会同步回退导致版本脑裂）；Web 后端进程调用 Git 易与本地未提交工作树产生冲突。
*   **Reason for Rejection**: Rejected by author: 采用 SQLite `config_releases` 与账本/信号同处一个事务与热备边界，确保发布、回滚与备份恢复原子一致。

### Alternative E: API 与 Worker 拆分为常驻 macOS `launchd` `KeepAlive` 双守护进程（已决 OQ1）

*   **Pros**: 电脑开机即常驻后台，无需手动执行启动命令。
*   **Cons**: 增加额外的系统级 plist 安装、日志排错与进程启停复杂度，对按需在本机打开浏览器使用的场景过重。
*   **Reason for Rejection**: Rejected by author: 采用单条 `astock ui` 命令父进程同时拉起并优雅回收 FastAPI 与 Worker 子进程，日常运维更直接。

### Alternative F: 前后台拆分为两个独立 React 前端工程（已决 OQ2）

*   **Pros**: 前后台构建产物与依赖完全解耦。
*   **Cons**: 单人本地项目拆成两个前端包会导致 TypeScript DTO 类型、API 请求客户端、红买绿卖主题 token 与构建脚本重复维护。
*   **Reason for Rejection**: Rejected by author: 放入单一 React + Vite 工程，通过 `/front` 与 `/admin` 路由及独立布局实现视觉与功能隔离，并由 FastAPI 同源托管构建产物。

### Alternative G: 单一图表库（仅 ECharts 或仅 Plotly.js）与手写静态配置表单（已决 OQ3）

*   **Pros**: 单一 ECharts 依赖最少；Plotly.js 与旧看板数据结构最接近；手写表单定制自由度最高。
*   **Cons**: 单一统计库在 K 线拖拽看盘交互上不如专业金融图表库流畅；Plotly.js 包体大且默认视觉偏科研工具；手写 80+ 项策略/风控/因子字段表单容易与 `config.py` 模型持续漂移。
*   **Reason for Rejection**: Rejected by author: K 线主图选用 `lightweight-charts`，其余统计/热力/净值及联动副图选用 `echarts`（通过共享 `chartTokens.ts` 统一主题）；策略与风控配置页由 Pydantic JSON Schema 自动生成表单。

## Non-Functional Requirements

*   **Local Security & Interface Isolation**:
    *   FastAPI 仅默认绑定 `127.0.0.1`（拒绝非显式配置下的 `0.0.0.0` 暴露），关闭宽松跨域（同源静态托管，开发期 Vite Proxy 仅限 `localhost`）。
    *   敏感基础设施配置（如 Webhook URL）仅留存 `config/local.yaml` 或基础设施环境变量，不写入发布快照或前端静态产物。
*   **SQLite Concurrency & Trading-Window Protection**:
    *   所有写路径统一经 `BEGIN IMMEDIATE` + 指数退避重试，读路径使用只读连接（活跃写事务内复用线程写连接），禁止跨 `async def` 协程复用线程局部事务状态。
    *   全池同步每批 ≤ 100 只短事务提交；`14:25–15:05` 写保护窗口自动延后非紧急写任务并在批边界让步重排在途任务，确保 `14:30–14:55` 实时盘口刷新与成交确认零 `database is locked` 失败。
    *   `GET /api/front/decision` 响应体控制在 20–50 KB（硬上限 < 100 KB），严禁下发全池 1,808 只完整数组；`/front` 静态入口首屏 JS（gzip）控制在 350 KB 以内。
*   **Migration, Rollout & Rollback Safety**:
    *   Schema v8 升级前强制自动创建 SQLite 在线热备；首次迁移自动将现有 `default.yaml` + `user.yaml` + `watchlist` 无损导入为 `v1`，不删除用户本地 `config/user.yaml`，不删除任何现有策略算法代码；提供 v8 → v7 停服回退 Runbook。
    *   发布回滚为 $O(1)$ 指针切换，绝不修改历史日线、PIT 快照与双账本流水；脱池持仓自动转入保护态。
    *   自 P0 起为旧 Streamlit 看板加装只读护栏，禁用直写 `config/user.yaml` 与破坏性恢复按钮，防止绕过发布治理。
*   **Observability & Crash Recovery**:
    *   后端与 Worker 统一输出轮转日志至 `data/logs/astock.log`，每条异步作业在 `data/ops.db` 记录 `worker_pid`、`stage`、`progress_pct`、`heartbeat_at` 与 `error_message`，并保留最近 30 天历史记录。
    *   Worker 启动时自动回收遗留僵尸 `running` 任务并释放单飞锁；排他维护操作经 `supervisor.py` 编排冷替换并重启进程，确保跨进程连接与 Schema 缓存 100% 同步。

## Additional Resources

*   架构整改清单与质量门禁基线：[../todo.md](../todo.md)
*   项目说明与现有 CLI 索引：[../../README.md](../../README.md)
*   默认策略与风控参数基线：[../../config/default.yaml](../../config/default.yaml)

## Future Improvements

*   **按需恢复远程/移动端前台访问**：得益于本设计已将 `/api/front/*` 与 `/api/admin/*` 严格解耦，未来若需要手机在 14:30 远程看单，只需为 `/api/front/*` 叠加响应式移动端样式并接入 Tailscale 或 Cloudflare Tunnel + Access（后台接口仍锁定本机 `127.0.0.1`），无需改动发布治理与 Worker 底座。
*   **结合 D2 数据纵深项扩展后台视图**：待 [../todo.md](../todo.md) 中 `[D2-3]` ETF 官方公司行为与 `[D2-1]` 基本面 PIT 落地后，可直接在后台数据治理与研究实验台中增加 ETF 复权来源覆盖率与 PIT 报表健康面板。

## Detailed Implementation Plan

### 统一分期实施顺序（P0 → P3）

1.  **P0｜底座、Schema v8、独立运维库与旧看板只读护栏**：落地 `migrations.py` v8（热备 + `bootstrap_initial_release` 无损导入 `v1`）、`data/ops.db` 作业与维护库、`storage/releases.py`、`jobs/` 队列与 Worker、基础设施与业务配置分离、`QuantService` 无状态上下文工厂、`MarketDataService` 与 `universe.py` 6 函数去 `watchlist` 写耦合、脱池持仓 Exit-Only Overlay、`daily_runner.py` 与 CLI 统一消费 `active_release_id`，**并同步在 P0 为旧 `web/dashboard.py` 加装只读护栏（禁写 `user.yaml` 与破坏性恢复）**。
2.  **P1｜FastAPI 后端、OpenAPI 契约与 React 极简前台上线**：新增 `web_server/`（FastAPI 应用、`/api/front/*`、`/api/admin/*` 基础路由、`astock ui` 双子进程托管器）与 `frontend/` 工程基础、OpenAPI → `types.ts` 契约生成、`/front` 两页（14:30 建议 + 盘后复盘）+ SSE 异步重算进度 + 幂等确认成交/跳过；保留只读 `astock ui --legacy` 供 P1–P2 期间过渡查看研究与运维页。
3.  **P2｜React 桌面后台（发布中心 + 运维 + 双账本）**：实现 Schema 驱动草稿编辑、标的池草稿管理、结构化发布 Diff、版本历史与一键回滚、异步作业监控台、安全排他数据库冷恢复/清理/压缩/体检及完整双账本管理页面。
4.  **P3｜React 桌面后台（研究工作台）+ 下线 Streamlit**：补全 P3 研究类后端路由（诊断/实验台/研究作业），实现个股/ETF `lightweight-charts` K 线诊断 + `echarts` MACD/RSI 联动副图、回测/四变体执行差距/敏感性、因子研究实验室、Walk-Forward 与实验台；重写 4 个耦合 `dashboard.py` 的旧测试并新增 P3 研究契约测试与前端 Vitest 烟测，删除 `src/astock_quant/web/dashboard.py`、`src/astock_quant/web/__init__.py`、`astock ui --legacy` 与 `streamlit` 依赖。

### Schema v8 与 `data/ops.db` 精确 DDL 规格

#### 1. `data/quant.db` Schema v8 新增与改造 DDL

```sql
-- 1) 不可变发布快照表（纯指针回滚模型，无 rollback_from_id）
CREATE TABLE config_releases (
    release_id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_tag TEXT NOT NULL UNIQUE,          -- 统一格式: v1, v2, ...
    parent_release_id INTEGER,
    content_hash TEXT NOT NULL,                -- 规范化 JSON 的 SHA256
    strategy_json TEXT NOT NULL,
    profiles_json TEXT NOT NULL,
    universe_spec_json TEXT NOT NULL,
    resolved_universe_json TEXT NOT NULL,      -- 发布时刻冻结的生效标的清单
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 2) 发布/回滚不可变审计日志表
CREATE TABLE release_audit_log (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,                      -- 'publish' | 'rollback'
    from_release_id INTEGER,
    to_release_id INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 3) 研究草稿表（乐观锁）
CREATE TABLE config_drafts (
    draft_id TEXT PRIMARY KEY,                 -- 默认 'default'
    base_release_id INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    strategy_json TEXT NOT NULL,
    profiles_json TEXT NOT NULL,
    universe_spec_json TEXT NOT NULL,
    resolved_universe_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 4) 建议单确认与部分成交追踪表
CREATE TABLE order_confirmations (
    account TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    release_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    side TEXT NOT NULL,
    suggested_shares INTEGER NOT NULL,
    confirmed_shares INTEGER NOT NULL DEFAULT 0,
    remaining_shares INTEGER NOT NULL,
    status TEXT NOT NULL,                      -- 'pending' | 'partial' | 'filled' | 'skipped' | 'superseded'
    trade_ids_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account, trade_date, release_id, code, side)
);

-- 5) trades 增量列与幂等唯一局部索引
ALTER TABLE trades ADD COLUMN idempotency_key TEXT;
ALTER TABLE trades ADD COLUMN release_id INTEGER;
CREATE UNIQUE INDEX idx_trades_account_idemp
    ON trades (account, idempotency_key) WHERE idempotency_key IS NOT NULL;

-- 6) daily_signals 重建（历史行赋哨兵 release_id = 0）
CREATE TABLE daily_signals_v8 (
    account TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    mode TEXT NOT NULL,
    profile_name TEXT NOT NULL,
    release_id INTEGER NOT NULL DEFAULT 0,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (account, trade_date, mode, profile_name, release_id)
);
INSERT INTO daily_signals_v8 (account, trade_date, mode, profile_name, release_id, report_json, created_at)
SELECT account, trade_date, mode, profile_name, 0, report_json, created_at FROM daily_signals;
DROP TABLE daily_signals;
ALTER TABLE daily_signals_v8 RENAME TO daily_signals;
CREATE INDEX idx_daily_signals_lookup
    ON daily_signals (account, mode, profile_name, trade_date DESC, release_id DESC, created_at DESC);
```

#### 2. `data/ops.db` 独立运维与作业控制库 DDL

```sql
CREATE TABLE async_jobs (
    job_id TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    lock_class TEXT NOT NULL,                  -- 'CPU_READONLY' | 'DATA_WRITE' | 'MAINTENANCE_EXCLUSIVE'
    dedupe_key TEXT,                           -- 如 preclose:2026-12-09:1
    status TEXT NOT NULL,                      -- 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled'
    payload_json TEXT NOT NULL,
    progress_pct INTEGER NOT NULL DEFAULT 0,
    stage TEXT NOT NULL DEFAULT '',
    result_ref_json TEXT,
    error_message TEXT NOT NULL DEFAULT '',
    worker_pid INTEGER,
    heartbeat_at TEXT,
    not_before TEXT,                           -- 写保护窗口让步重排时间戳（如 15:05）
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX idx_async_jobs_status_created ON async_jobs (status, not_before, created_at);
CREATE UNIQUE INDEX idx_async_jobs_active_dedupe
    ON async_jobs (dedupe_key) WHERE status IN ('queued', 'running') AND dedupe_key IS NOT NULL;

CREATE TABLE maintenance_state (
    key TEXT PRIMARY KEY,                      -- 'active'
    in_maintenance INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
```

#### 3. Schema v8 → v7 停服回退 Runbook
1. 停止 `astock ui`（确认 Uvicorn 与 Worker 进程组已完全退出）及 `launchd` 定时任务；
2. 定位迁移前由 `_backup_before_migration` 自动生成的 `data/backups/pre_migration_v7_*.db`；
3. 使用 `sqlite3` 在线备份或冷替换还原 `data/quant.db`（同步清理对应 `-wal`/`-shm`），切回 v7 分支代码并执行 `.venv/bin/pytest --basetemp=.pytest_tmp -q` 验证账本与信号表可读。

### Target Files to Create/Modify

#### A. 后端基础设施、持久化与领域改造（P0）

##### 1. `pyproject.toml` — Modify (P0, P3)
*   **Type / Scope**: 构建与依赖配置
*   **Proposed Changes**:
    *   P0 精确新增核心依赖：`fastapi>=0.115.0`、`uvicorn[standard]>=0.32.0`、`python-multipart>=0.0.12`、`sse-starlette>=2.1.0`；dev 依赖新增 `pytest-asyncio>=0.24.0`；统一使用 `python -m astock_quant.jobs.worker` 启动 Worker（不新增冗余 `astock-worker` 脚本入口）。
    *   P3 下线旧看板后移除 `streamlit>=1.38.0` 并核查 `plotly>=5.22.0` 是否仍被 CLI/非 Web 模块引用（若零引用则一并移除），随后更新 `uv.lock`。

##### 2. `src/astock_quant/models.py` — Modify (P0)
*   **Type / Scope**: Pydantic 领域模型
*   **Proposed Changes**:
    *   `WatchlistItem` 新增 `protected_holding: bool = False`；
    *   `TradeRecord` 新增 `idempotency_key: str | None = None` 与 `release_id: int | None = None`；
    *   `DecisionReport` 新增 `release_id: int | None = None`、`version_tag: str = ""`、`content_hash: str = ""`；
    *   新增 `ReleaseMeta`、`ConfigRelease`、`ReleaseAuditEntry`、`ConfigDraft`、`DraftDiffItem`、`AsyncJobRecord`（含 `JobStatus` / `JobLockClass` 枚举）、`OrderConfirmationRecord`、`SyncRunReport` 模型；
    *   定义 `FrontDecisionDTO`、`FrontSymbolDetailDTO`、`ConfirmOrderEntry`、`ConfirmTradesRequest`、`ConfirmTradesResponse`、`SkipOrderRequest`。

##### 3. `src/astock_quant/storage/migrations.py` — Modify (P0)
*   **Type / Scope**: SQLite Schema 迁移（v7 → v8）
*   **Proposed Changes**:
    *   将 `LATEST_SCHEMA_VERSION` 升至 `8`（保留既有迁移前自动在线热备钩子与 `BEGIN IMMEDIATE` 事务保障）；
    *   新增 `_migrate_to_v8(conn)`：仅执行纯 SQL DDL（创建 `config_releases`、`release_audit_log`、`config_drafts`、`order_confirmations`，扩展 `trades` 与索引，重建 `daily_signals` 并将历史行赋哨兵 `release_id = 0`），不直接依赖外部文件路径；
    *   新增显式幂等引导函数 `bootstrap_initial_release(db, config_dir)`（在 `QuantDB` 初始化或迁移入口显式传入 `config_dir` 调用）：当 `config_releases` 为空时，读取 `config/default.yaml`、`config/user.yaml`（若存在且不删除）与只读 `watchlist` 表，将标的元数据同步写入 `instruments`，创建初始版本 `v1`（`release_id = 1`），设置 `app_meta.active_release_id = '1'`，并初始化 `config_drafts('default')`。

##### 4. `src/astock_quant/storage/db.py` — Modify (P0)
*   **Type / Scope**: SQLite 持久层
*   **Proposed Changes**:
    *   将 `LEDGER_BACKUP_TABLES` 明确追加 `config_releases`、`release_audit_log`、`config_drafts`、`order_confirmations` 四个控制面与确认表；
    *   拆分为只读连接 `_read_conn()`（非事务态开启 `PRAGMA query_only=ON;`，**当 `self._tx_local.conn` 活跃时直接复用该写连接以保证读己之写且避免自锁**）与写事务 `transaction()`（`BEGIN IMMEDIATE` + 退避重试），全库所有写操作统一经 `transaction()`；
    *   为 `save_signal_report` / `get_signal_report_for_date`（注意修正真实方法名）、`insert_trade` / `get_trade_by_idempotency_key`、`order_confirmations` 增补按 `release_id` 与幂等键的读写方法；
    *   新增 `clear_verified_schema_cache(db_path: Path | None = None)`（支持按路径或全量清理 `_VERIFIED_SCHEMAS`）。

##### 5. `src/astock_quant/storage/releases.py` — Create (P0)
*   **Type / Scope**: 发布版本、审计日志与草稿仓储层
*   **Proposed Changes**:
    *   封装 `ReleaseRepository(db)`：提供 `get_active_release()`（缺失时抛 `MissingActiveReleaseError`，Fail-Closed）、`get_release(release_id)`、`list_releases(limit)`、`list_audit_log(limit)`、`get_draft(draft_id="default")`、`save_draft(draft, expected_revision)`（乐观锁校验，冲突抛 `RevisionConflictError`）、`compute_draft_diff(draft, active_release)`、`publish_draft(note, expected_revision, expected_active_release_id)`、`rollback_to_release(target_release_id, note, expected_active_release_id)`（纯指针 $O(1)$ 更新 `app_meta.active_release_id` 并写 `release_audit_log`）；
    *   提供统一校验器：禁止发布空标的池或无效因子权重，返回结构化校验错误列表。

##### 6. `src/astock_quant/storage/maintenance.py` — Modify (P0)
*   **Type / Scope**: 数据库运维、全局锁序与安全热备恢复
*   **Proposed Changes**:
    *   实现跨进程文件锁 `acquire_maintenance_lock(db_path, exclusive: bool, ttl_sec: int = 600)`（`data/.maintenance.lock`，记录 `{pid, acquired_at, ttl_sec}`，支持死 PID / 超时陈旧锁自动清理），并在全系统强制锁序为 `.maintenance.lock` → `.daily_runner.lock`；
    *   改造 `restore_database_from_backup` 与 `vacuum_sqlite_database`：恢复前先校验备份文件 `PRAGMA integrity_check` 与 Schema 版本；`pre_restore_*.db` 改用 `sqlite3.Connection.backup` 替代 `shutil.copy2` 防止 WAL 数据丢失；通过 `sqlite3.Connection.backup` 完成原子替换并调用 `clear_verified_schema_cache(db_path)`，再由 `supervisor.py` 重启子进程；
    *   在 `prune_ephemeral_tables` 中增加对 `data/ops.db` `async_jobs` 已终结记录的 30 天保留期清理。

##### 7. `src/astock_quant/config.py` — Modify (P0)
*   **Type / Scope**: 基础设施与策略配置模型拆分
*   **Proposed Changes**:
    *   新增 `load_infra_config()`（仅加载基础设施子模型与基础设施环境变量，严格按第 3 节归属矩阵屏蔽 `ASTOCK_ACTIVE_PROFILE`、`ASTOCK_SCORING_MODE`、`ASTOCK_CFG__*`）与 `export_config_json_schema()`（输出 Pydantic JSON Schema 与中文 `ui_schema`）；
    *   保留既有 `load_config()` 供存量 225 项单测兼容使用，禁止在 `for_release` / `for_draft` / `daily_runner` 中调用；
    *   将旧 `save_user_config` 标记为废弃（在生产运行时调用直接抛 `RuntimeError` 防止旁路写 `config/user.yaml`）。

##### 8. `src/astock_quant/data/market_data.py` & `src/astock_quant/data/universe.py` — Modify (P0)
*   **Type / Scope**: 数据同步无状态化与 `watchlist` 6 函数彻底解耦
*   **Proposed Changes**:
    *   `MarketDataService.sync_market_data()` 返回不可变 `SyncRunReport`，移除写入实例共享属性 `self.last_sync_errors` / `self.last_sync_summary` 的副作用；全池写库按每批 ≤ 100 只拆分短事务提交，并在批边界支持 `should_yield()` 回调以响应 `14:25–15:05` 写保护窗口；
    *   `universe.py` 新增 `resolve_draft_universe_items(spec, db)`，并逐一重构全部 6 个原读写 `watchlist` 的函数：
        1. `decouple_etf_pool(codes, ...)`：改为操作传入的草稿/配置标的列表，不再改写 `watchlist`；
        2. `sync_universe_to_db(spec, db, target="draft")`：解析标的池后仅更新 `instruments` 主数据与目标草稿 `resolved_universe_json`，不再覆写 `watchlist`；
        3. `refresh_fundamental_risk_to_db(codes, db)`：显式接收 `codes`（如 `published ∪ draft ∪ held`），风险字段写回 `instruments`；
        4. `enrich_watchlist_metadata(codes, db)`：更名/委托为 `enrich_instruments_metadata(codes, db)`，补齐 `instruments` 元数据；
        5. `backfill_universe_snapshots_to_db(codes, db, ...)`：显式接收目标标的代码列表而非全表读 `watchlist`；
        6. `audit_pit_snapshot_coverage(codes, db, ...)`：显式接收目标标的列表执行覆盖率审计。

##### 9. `src/astock_quant/portfolio/ledger.py` & `src/astock_quant/portfolio/allocator.py` — Modify (P0)
*   **Type / Scope**: 交易幂等落账、整手/超额校验与脱池持仓保护态
*   **Proposed Changes**:
    *   `LedgerManager.record_trade()` 接受 `idempotency_key` 与 `release_id`，命中唯一键直接返回既有 `TradeRecord`；批量确认接口在单个 `BEGIN IMMEDIATE` 事务内按“先卖后买”顺序执行，任一笔校验失败（如买入非 100 股整数倍、资金不足、超额成交）全批回滚；
    *   `allocate_orders()` 识别 `WatchlistItem.protected_holding=True`：将其排除出候选新开仓与加仓分支，仅保留在 Exit-Only Overlay 卖出/硬止损/移动止盈/修剪评估中（理由标注「脱池保护态：仅允许风控或止盈卖出，禁止新开仓/加仓」）。

##### 10. `src/astock_quant/service.py` — Modify (P0)
*   **Type / Scope**: 应用编排门面无状态上下文改造与裁剪 DTO 输出
*   **Proposed Changes**:
    *   新增工厂方法 `QuantService.for_release(db, infra_config, release_id=None)` 与 `QuantService.for_draft(db, infra_config, draft_id="default")`（严格屏蔽策略类环境变量，缺失 `active_release_id` 时 Fail-Closed）；
    *   更新 `_collect_tracked_items` 与内核隔离：仅 `resolved_universe` 进入 `strategy/` 截面打分；脱池持仓走外围 Exit-Only Overlay 调用既有单标的止损函数；同步并集为 `published ∪ draft ∪ held ∪ style_benchmarks`；
    *   更新 `compute_decision_fingerprint` 纳入 `release_id` 与 `content_hash`，并在 `confirm_preclose_orders` / `skip_preclose_order` 落盘后主动失效当日缓存；
    *   改造 `get_unconfirmed_preclose_orders`、`confirm_preclose_orders` 与新增 `skip_preclose_order`：关联 `order_confirmations` 表按 `(account, trade_date, release_id, code, side)` 跟踪部分成交余量，支持超额拦截（`409`）、受保护标的禁买（`409`）及同日跨版本重算按实时 `trades`/`positions` 扣减并将旧版未终结行置为 `superseded`；
    *   新增 `build_front_decision_dto(account, mode)`、`build_front_symbol_detail(account, mode, code)` 与 `get_symbol_diagnostics_dto(code, range, source)`。

##### 11. `src/astock_quant/scheduler/daily_runner.py` & `src/astock_quant/cli/app.py` — Modify (P0, P1, P3)
*   **Type / Scope**: 定时工作流与 CLI 入口
*   **Proposed Changes**:
    *   `daily_runner.py`（P0）：通过 `QuantService.for_release(db, infra_config)` 加载唯一激活版本，并严格按 `.maintenance.lock (LOCK_SH)` → `.daily_runner.lock (LOCK_EX | LOCK_NB)` 锁序运行；
    *   `cli/app.py`（P0–P1 / P3）：全量命令统一消费 `active_release_id`（`backtest` / `walk-forward` / `factor-lab` 增加 `--draft` 参数），统一 CLI 颜色/文案口径为红买绿卖与「尾盘决策 14:30–14:55」；P1 将 `astock ui` 改为启动 `web_server/supervisor.py`，并保留只读 `astock ui --legacy` 过渡入口直至 P3 删除。

#### B. 异步任务队列、FastAPI 服务与进程托管（P0–P3）

##### 12. `src/astock_quant/jobs/__init__.py`、`src/astock_quant/jobs/queue.py`、`src/astock_quant/jobs/worker.py`、`src/astock_quant/jobs/handlers.py` — Create (P0)
*   **Type / Scope**: 基于 `data/ops.db` 的持久化异步作业队列与独立 Worker 子进程
*   **Proposed Changes**:
    *   `queue.py`：封装 `JobQueue(ops_db_path)`，提供 `enqueue`（版本绑定 `dedupe_key` 单飞复用与 30 秒冷却校验）、`update_progress`、`request_cancel`、`requeue_with_not_before`（批边界让步重排）、`reclaim_stale_jobs`（启动回收僵尸 `running` 任务）与 `maintenance_state` 读写；
    *   `worker.py`：统一由 `python -m astock_quant.jobs.worker` 启动，实现 `CPU_READONLY`（`spawn` / `subprocess.Popen(start_new_session=True)`，严禁 `fork`）/ `DATA_WRITE`（单写串行 + 批边界检查 `14:25–15:05` 写保护窗口让步重排至 `15:05`）/ `MAINTENANCE_EXCLUSIVE`（请求 `supervisor.py` 编排冷维护）三档调度与心跳刷新；
    *   `handlers.py`：分派业务处理器（`preclose_refresh`、`sync_market`、`sync_universe`、`screen_fundamentals`、`backfill_snapshots`、`backtest`、`compare_fills`、`sensitivity`、`factor_lab`、`walk_forward`、`data_backup`、`data_restore`、`data_prune`、`data_vacuum`）。

##### 13. `src/astock_quant/web_server/__init__.py`、`src/astock_quant/web_server/app.py`、`src/astock_quant/web_server/supervisor.py` — Create (P1)
*   **Type / Scope**: FastAPI 后端与父进程托管器
*   **Proposed Changes**:
    *   `supervisor.py`：持有单实例锁 `data/.supervisor.lock`，以独立进程组拉起 Uvicorn（仅绑 `127.0.0.1`）与 `python -m astock_quant.jobs.worker`；响应 `SIGINT`/`SIGTERM` 优雅退场并超时 `os.killpg` 整组清理；实现 Worker 指数退避重启（`1s/2s/4s/8s`，上限 5 次）、MacBook 休眠唤醒时钟跳转守卫以及 `MAINTENANCE_EXCLUSIVE` 进程外冷恢复编排（置 `503` → 停 Worker → 替换 `quant.db` → 重启双子进程）；
    *   `app.py`：创建 FastAPI 应用，挂载 `ops.db` 维护模式拦截中间件（返回 `503`），注册 `/api/front/*` 与 `/api/admin/*` 路由，并以 `StaticFiles(directory=..., check_dir=False)` 安全托管 `frontend/dist/`（未构建前端时返回明确提示而非启动崩溃）。

##### 14. `src/astock_quant/web_server/routes_front.py`、`src/astock_quant/web_server/routes_admin.py`、`src/astock_quant/web_server/schemas.py` — Create (P1, P2, P3)
*   **Type / Scope**: REST + SSE API 路由与请求/响应模型
*   **Proposed Changes**:
    *   `routes_front.py`（P1）：实现 `GET /api/front/decision`、`GET /api/front/decision/symbol/{code}`、`POST /api/front/decision/refresh`、`GET /api/front/jobs/{job_id}`、`GET /api/front/jobs/{job_id}/events`（SSE）、`POST /api/front/trades/confirm` 与 `POST /api/front/orders/skip`；全部采用同步 `def` 端点；
    *   `routes_admin.py`（P1 基础作业/健康 → P2 配置 Schema、草稿/Diff、发布/回滚、标的池、数据运维、双账本 → **P3 个股诊断 `GET /api/admin/diagnostics/{code}`、实验台 `GET /api/admin/experiments` 与研究类异步作业结果查询端点**）；
    *   `schemas.py`（P1–P3 同步演进）：定义全量 API 请求/响应校验与 `400`/`409`/`503` 错误码映射，并提供脚本导出 `openapi.json`。

#### C. React + Vite 单一前端工程（P1–P3）

##### 15. `frontend/package.json`、`frontend/tsconfig.json`、`frontend/vite.config.ts`、`frontend/index.html` — Create (P1)
*   **Type / Scope**: React + TypeScript 前端工程脚手架
*   **Proposed Changes**: 初始化 React 19 + TypeScript + Vite + React Router + TanStack Query + Tailwind CSS + `lightweight-charts` + `echarts` + `vitest` + `openapi-typescript`；配置本地开发代理 `/api` 指向 `http://127.0.0.1:8000` 与静态产物输出至 `frontend/dist/`。

##### 16. `frontend/src/api/client.ts`、`frontend/src/api/types.ts`、`frontend/src/theme/chartTokens.ts`、`frontend/src/router.tsx` — Create (P1)
*   **Type / Scope**: 前端基础架构、OpenAPI 生成类型与统一样式主题
*   **Proposed Changes**:
    *   `types.ts` & `client.ts`：由后端 `openapi.json` 自动生成并校验核心 DTO 类型；封装 SSE 断线指数退避重连 + GET 轮询降级订阅器，以及每次确认弹窗生成唯一 `submission_batch_uuid`（重试复用）；
    *   `chartTokens.ts`：统一 A 股红买绿卖配色（`#dc2626` / `#16a34a`）及 `lightweight-charts` / `echarts` 共享调色板；
    *   `router.tsx`：严格隔离 `/front`（极简无菜单布局）与 `/admin`（桌面研究与运维导航布局）。

##### 17. `frontend/src/pages/front/PreclosePage.tsx`、`frontend/src/pages/front/ReviewPage.tsx`、`frontend/src/components/front/OrderConfirmModal.tsx` — Create (P1)
*   **Type / Scope**: 前台核心两页（14:30 持仓建议与盘后复盘）
*   **Proposed Changes**:
    *   实现 `paper`（蓝灰）与 `live`（红橙警示顶栏 + 水印 + 弹窗二次账本锁定）强视觉隔离、顶部待处理 CA 阻断横幅、`generated_at`/距今秒数/`vN` 常驻显示；
    *   支持异步单飞刷新进度条（含行情超时保留旧快照重试提示）、按需展开单标的止损/移动止盈/触发价/推荐理由，以及支持实价实股微调、100 股整手校验、部分成交余量保留、跳过与预览态锁按钮的确认成交弹窗。

##### 18. `frontend/src/pages/admin/ReleaseCenterPage.tsx`、`frontend/src/components/admin/SchemaForm.tsx`、`frontend/src/pages/admin/UniversePage.tsx`、`frontend/src/pages/admin/OpsJobsPage.tsx`、`frontend/src/pages/admin/LedgerPage.tsx` — Create (P2)
*   **Type / Scope**: 后台发布中心、运维与双账本页面
*   **Proposed Changes**:
    *   `SchemaForm.tsx`：消费 `/api/admin/config/schema` 渲染分组参数表单并带本地类型/范围校验；
    *   `ReleaseCenterPage.tsx`：草稿修改（携带 `expected_revision`）、结构化 Diff 对照表（旧值 vs 新值 + 标的池增删）、发布备注输入、版本列表与一键回滚（附脱池持仓保护态提示）；
    *   `UniversePage.tsx`、`OpsJobsPage.tsx`、`LedgerPage.tsx`：标的池预设扩容与基本面排雷、异步作业实时日志/进度/取消与安全冷恢复（含损坏备份报错提示）、双账本全量持仓/止损计算/流水/除权/费率管理。

##### 19. `frontend/src/pages/admin/DiagnosticsPage.tsx`、`frontend/src/pages/admin/ResearchLabPage.tsx`、`frontend/src/components/charts/CandlestickChart.tsx`、`frontend/src/components/charts/StatChart.tsx` — Create (P3)
*   **Type / Scope**: 后台研究工作台与双图表组件
*   **Proposed Changes**:
    *   `CandlestickChart.tsx`（基于 `lightweight-charts`）：渲染日 K 蜡烛、MA/BOLL、参考止损/止盈/触发价线与成交量，并将可见时间窗口回调同步给下方的 ECharts MACD/RSI 副图；
    *   `StatChart.tsx`（基于 `echarts`）：承接净值对比、回撤曲线、相关性矩阵热力图、因子分柱图、因子分层与 IC 序列、Walk-Forward 窗口对照图；
    *   `DiagnosticsPage.tsx` & `ResearchLabPage.tsx`：支持切换 `release` vs `draft` 上下文提交异步回测、四变体执行差距对比、敏感性 DSR、因子实验室与按 `dataset_hash` 隔离的实验台。

#### D. 过渡期护栏、旧看板下线与文档同步（P0 & P3）

##### 20. `src/astock_quant/web/dashboard.py` & `src/astock_quant/web/__init__.py` — Modify (P0) → Delete (P3)
*   **Type / Scope**: 旧 Streamlit 看板过渡期只读保护与最终移除
*   **Proposed Changes**:
    *   **P0 起**即在 `dashboard.py` 顶部显示迁移横幅并禁用保存 `config/user.yaml`、直接修改 `watchlist` 与数据库恢复/重置账本等写按钮，使 P0–P2 过渡期内 `astock ui --legacy` 严格只读，绝不绕过发布治理；
    *   P3 在全部研究视图迁移并通过契约测试后整体删除这两个文件。

##### 21. 自动化测试与项目文档 — Create / Modify (P0–P3)
*   **Type / Scope**: 回归测试、契约测试、前端烟测与说明文档
*   **Proposed Changes**:
    *   **既有回归基线（独立统计）**：保持原有 **225 项**核心测试语义全绿；
    *   **新增后端专项测试（3 + 1 个文件，独立于 225 基线统计）**：
        1. `tests/test_release_governance_and_migrations.py`（P0）：覆盖 v6/v7→v8 自动热备与 `bootstrap_initial_release` 导入 `v1`、`daily_signals` 历史行哨兵 `0`、`watchlist` 只读解耦与 `universe.py` 6 函数改造、纯指针发布/Diff/回滚与 `release_audit_log`、策略类 env 屏蔽与 Fail-Closed、脱池持仓 Exit-Only Overlay 与 `BUY` 拦截、G5 零修改 `strategy/` 校验；
        2. `tests/test_async_jobs_and_front_api.py`（P0/P1）：覆盖 `data/ops.db` 独立队列、僵尸 `running` 任务重启回收、统一锁序与 `14:25–15:05` 在途批次让步重排、`CPU_READONLY` `spawn` 取消、`/api/front/*` 裁剪 DTO、版本绑定单飞与 30s 冷却、`<submission_batch_uuid>:<code>:<side>` 幂等重放、100 股整手与超额 `409`、跨版本同日扣减及 `/api/front/orders/skip`；
        3. `tests/test_admin_api_contracts.py`（P2）：覆盖草稿 `expected_revision` 与发布/回滚 `expected_active_release_id` 乐观锁 `409`、JSON Schema 导出、损坏备份拒收、安全冷恢复与账本接口；
        4. `tests/test_research_api_contracts.py`（P3）：覆盖个股诊断 DTO、回测/四变体/因子/Walk-Forward 异步作业契约与实验台 `dataset_hash`/DSR 接口；
    *   **P3 重写 4 个耦合 `web/dashboard.py` 的旧测试**：重构 [`tests/test_code_review_fixes.py`](../../tests/test_code_review_fixes.py)、[`tests/test_dashboard_and_cache.py`](../../tests/test_dashboard_and_cache.py)、[`tests/test_phase5b_p1_fixes.py`](../../tests/test_phase5b_p1_fixes.py)、[`tests/test_portfolio_risk_upgrade.py`](../../tests/test_portfolio_risk_upgrade.py)，剥离对 `dashboard.py` 的直接引用，改为针对 `QuantService` 与 FastAPI 契约测试（保留全部非 UI 边界校验）；
    *   **前端烟测（P1–P3）**：新增 `frontend/src/__tests__/front.smoke.test.tsx` 与 `admin.smoke.test.tsx`（Vitest），验证前台 `live`/`paper` 视觉隔离、确认弹窗整手与预览态锁定及后台路由渲染；
    *   **文档同步（P3）**：更新 [`README.md`](../../README.md) 与 [`docs/todo.md`](../todo.md)，记录新架构与 `astock ui` 使用方式。

### Verification Plan

每阶段交付必须通过以下硬门槛验证，禁止仅以“页面能打开”作为验收标准：

*   **Compilation / Build & Static Analysis**:
    *   后端语法检查：`.venv/bin/python -m compileall src tests`
    *   前后端 OpenAPI 契约同步检查（P1 起）：导出 `openapi.json` 并运行 `cd frontend && npm run gen:types && git diff --exit-code src/api/types.ts`；
    *   前端类型检查、烟测与生产构建（P1 起）：`cd frontend && npm run typecheck && npm run test && npm run build`（验证 `tsc --noEmit` 零报错、Vitest 烟测全绿且产出 `frontend/dist/`）；
    *   P3 清理检查：仓库检索 `rg "streamlit" src tests pyproject.toml README.md docs/` 必须返回零业务与过时文档引用。
*   **Unit Tests & API Contract Tests**:
    *   既有回归基线（每期必跑）：`.venv/bin/pytest --basetemp=.pytest_tmp -q`（**既有 225 项基线保持全绿，新增专项测试独立计数累加**）；
    *   P0 专项：`pytest tests/test_release_governance_and_migrations.py -q`；
    *   P1 专项：`pytest tests/test_async_jobs_and_front_api.py -q`；
    *   P2 专项：`pytest tests/test_admin_api_contracts.py -q`；
    *   P3 专项：`pytest tests/test_research_api_contracts.py -q` 及重写后的 4 个原 UI 耦合测试全绿。
*   **E2E / Integration Verification**:
    *   **P0 实操验证**：在生产库副本上执行 v7→v8 迁移（核对自动热备与 `v1` 导入）、通过 CLI/Python 触发一次草稿修改与 `v2` 发布并回滚至 `v1`、强杀 `python -m astock_quant.jobs.worker` 验证重启僵尸任务回收、验证旧 `dashboard.py` 只读护栏拦截写操作，以及执行一次 v8→v7 停服回退演练；
    *   **P1 实操验证**：启动 `astock ui`（验证单实例锁与 `SIGINT` 整组清理无孤儿进程），在模拟库副本上模拟 14:30 并发同步 + `/front` 手动刷新 + SSE 断线重连 + 单标的展开 + 逐笔部分确认成交（含重复幂等键重放）与跳过，核对 `GET /api/front/decision` 载荷（20–50 KB，硬上限 < 100 KB）与 `astock account status --account paper` 现金/股数误差 `<= 1e-6`（精确到分）；
    *   **P2 实操验证**：通过 `/admin` 编辑草稿参数并增删标的 → 查看 Diff → 发布为 `v2` → 执行回滚至 `v1` → 运行 `astock daily --slot review --no-notify` 核对报告元数据 `release_id == 1` 且 `release_audit_log` 完整留痕；分别测试损坏备份拒收与在异步任务运行中触发安全冷恢复验证 `503` 维护态与零损库；
    *   **P3 实操验证**：在 `/admin` 验证 `lightweight-charts` K 线与 `echarts` MACD/RSI 联动缩放、回测/Walk-Forward 异步执行（含 `SIGTERM` 取消）与实验台按 `dataset_hash` 展示 DSR。

<!-- Provenance: Indicates initial structural drafting via EGM. -->

*Drafted with EGM*
