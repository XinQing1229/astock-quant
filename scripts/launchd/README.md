# macOS launchd 定时任务配置说明

本目录提供工作日自动执行 **14:30 尾盘交易指南** 与 **15:35 盘后自动复盘** 的 macOS `launchd` plist 模板。

## 安装步骤

### 方式一：一键脚本安装（推荐）

脚本会自动替换项目绝对路径、执行 `plutil -lint` 语法校验并加载至 `~/Library/LaunchAgents/`：

```bash
# 预检模板渲染与语法校验（不写入系统目录）
bash scripts/launchd/install.sh --dry-run

# 安装并加载定时任务
bash scripts/launchd/install.sh

# 卸载任务
bash scripts/launchd/install.sh --uninstall
```

### 方式二：手动安装

1. 创建日志目录（若尚未存在）：

```bash
mkdir -p data/logs
```

2. 复制两个 plist 模板到 `~/Library/LaunchAgents/`，并将文件中的 `/path/to/astock_quant` 替换为本项目实际绝对路径。模板已直接调用项目自带 `.venv/bin/astock`，不依赖全局 `astock` 或登录 shell 的 `uv`：

```bash
mkdir -p ~/Library/LaunchAgents
sed "s|/path/to/astock_quant|$(pwd)|g" scripts/launchd/com.astock_quant.preclose.plist > ~/Library/LaunchAgents/com.astock_quant.preclose.plist
sed "s|/path/to/astock_quant|$(pwd)|g" scripts/launchd/com.astock_quant.review.plist > ~/Library/LaunchAgents/com.astock_quant.review.plist
```

3. 加载并启用定时任务：

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.astock_quant.preclose.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.astock_quant.review.plist
```

4. 校验已加载（应能看到两个 `com.astock_quant.*` 条目）：

```bash
launchctl list | grep astock_quant
launchctl print gui/$(id -u)/com.astock_quant.preclose | grep -E "state|program|arguments"
```

5. 如需立即测试一次或卸载：

```bash
# 立即手动触发一次测试
launchctl kickstart -k gui/$(id -u)/com.astock_quant.preclose

# 卸载任务
launchctl bootout gui/$(id -u)/com.astock_quant.preclose
launchctl bootout gui/$(id -u)/com.astock_quant.review
```

## 说明

- `astock daily` 默认覆盖全部活跃模拟盘账本，并内置在线 `trading_calendar` 交易日门禁与同日幂等锁：法定节假日自动跳过，同日重复触发不重复推送、不污染净值表。
- 执行日志保存在 `data/logs/launchd_preclose.{out,err}.log` 与 `data/logs/launchd_review.{out,err}.log`。
- **性能参考（2026-12-08 实测，1805 只池）**：日线加载 ~2.0s、打分核心 ~3.6s、实时盘口 ~11.8s、完整 preclose 决策 ~27.8s，远低于 14:30–14:55 窗口。
- **已知降级**：在线交易日历偶发返回空列表时，决策会回退为本地基准历史日期反推，日志出现"在线交易日历返回空列表"即属此情况，需关注当日门禁是否可靠。
