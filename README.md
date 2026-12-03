# MochiPaw 🐾

面向多游戏插件化扩展的 **AI 自动化 MCP Server × Antigravity CLI (`agy`) × 官方 QQ Bot 桥接助手**（原 `AutoArkKnights` 全面升级版）。

目前内置完整的《明日方舟》自动化插件（MuMu 12 / ADB + WinRT OCR + PRTS 作业站 + 原生 `MAA.exe` 日常 + 独立进程 `MaaCore.dll` 抄作业 + MAA 自动更新），只需在手机 QQ 里用自然语言聊天即可远程挂机、推图、排障与热更新。

---

## 核心特性

- **QQ 官方 Bot 原生流式体验**：支持 C2C 原生打字机流式 Markdown（`/stream`）、自动降级高清 Markdown 卡片图或美化纯文本（`/md`），支持发图与收图。
- **Antigravity CLI (`agy acp`) 常驻热引擎**：
  - 启动即预热、常驻保活，零冷启动；
  - 对话中途随时发消息**实时插话引导（Mid-turn Steering）**与 `/stop` 瞬间打断；
  - 支持 `/model` 热切模型、`/effort` 调推理深度，以及**按模型家族自动切换人设提示词**（如 `personas/gemini.md`、`personas/claude.md`）并自动隔离会话不串戏。
- **OCR-first 轻量化 MCP 设计**：
  - 屏幕与点击类工具默认只返回紧凑的 Windows 原生 WinRT OCR 文字与 `0~1000` 中心坐标（不向 AI 上下文塞旧截图，彻底避免长会话被图片撑爆变慢），仅在需要看图标或排障时按需传 `include_image=True`；
  - 抄作业结算截图内置前置缓冲 + **帧间稳定检测**，确保三星与掉落栏动画完全展开后再落盘推送。
- **日常与抄作业各司其职**：
  - **日常任务（`arknights_run_daily`）**：直接原生拉起本机 `MAA.exe`，完整复用 MAA 6.x 周计划、备选关卡筛选、干员培养及完成后自动退模拟器/退自身，退出后自动增量解析 `debug/gui.log` 回调汇报；
  - **PRTS 抄作业（`arknights_run_copilot`）**：在独立隔离的子进程中运行 `MaaCore.dll`（自动补载 `cache/resource` 热更资源），跑完立刻释放 DLL 句柄，支持**不重启服务直接在线更新 MAA 本体与资源**。
- **内置外层守护与 QQ 一键热更新**：
  - `mochipaw agy-qq` 自带外层重启守护循环，支持白名单管理员在 QQ 内发送 `/restart` 与 `/update`（自动 `git pull --ff-only` + 同步 AGY 插件 + 依赖变更检查 + 优雅自重启 + 就绪主动通知）。

---

## 架构总览

```mermaid
flowchart LR
    QQ["QQ 客户端（手机 / PC）"] <--> QQBot["QQ 官方 Bot 网关\n(WebSocket C2C 流式 Markdown / 卡片图)"]
    QQBot <--> Bridge["MochiPaw Bridge (mochipaw agy-qq)\n外层自重启守护 · 快捷指令 · 反向回调 · 人设切换"]
    Bridge <== "ACP JSON-RPC\n(常驻热启动 · 实时插话 · 热切模型)" ==> AGY["Antigravity CLI (agy acp)\nGemini / Claude 多人设大脑"]
    AGY <== "Streamable HTTP MCP\n(http://127.0.0.1:8765/mcp)" ==> MCP["MochiPaw MCP Server\nToolRegistry + TaskManager"]
    MCP --> Screen["ADBController + WinRT OCR\nOCR-first 坐标导航 · 稳定帧截屏"]
    MCP --> Daily["原生 MAA.exe 日常监控\n生命周期管理 · gui.log 增量摘要"]
    MCP --> Copilot["独立 Worker MaaCore.dll\nPRTS 全量关卡库 · 自动抄作业 · 热更新"]
```

> 同时保留通用 MCP Server 模式（`mochipaw mcp --transport stdio|http`），可直接接入 DSH、Claude Code、Codex、Cursor 等任意 MCP 客户端；以及独立的 OneBot v11 / 本地 CLI 模式（`mochipaw serve` / `mochipaw cli`）。

---

## QQ 快捷指令一览（秒回，不消耗模型）

| 指令 | 说明 |
|---|---|
| `/model [序号\|关键词\|default]` | 查看可用模型或热切换模型（跨模型家族自动切换对应人设与独立会话） |
| `/effort [low\|medium\|high\|xhigh\|default]` | 调整推理深度 |
| `/stream [on\|off]` | 开关 QQ 官方 C2C 原生打字机流式回复 |
| `/md [auto\|native\|image\|text]` | 切换 Markdown 渲染策略 |
| `/usage` | 查询当前 AGY 账号模型配额 |
| `/status` | 查看 AGY 热进程、当前模型/人设与后台挂机任务状态 |
| `/stop` | 立即中止当前后台 MAA 任务及正在进行的 AI 推理轮次 |
| `/compact` | 压缩当前对话上下文（完成后自动发送 QQ 回执） |
| `/new` | 开启全新对话（清除当前人设下的上下文记忆） |
| `/restart [force]` | 优雅自重启 MochiPaw 服务（**仅白名单管理员**，运行中任务默认受保护） |
| `/update [force]` | 一键 `git pull --ff-only` + 同步插件 + 自动重启（**仅白名单管理员**） |
| `/help` | 查看完整帮助 |

---

## 内置 MCP 工具一览

| 分类 | 工具名 | 核心能力 |
|---|---|---|
| **模拟器与画面** | `emulator_status` / `emulator_start` | 检查与拉起 MuMu 12、ADB 状态、前台包名与 `MAA.exe` 占用 |
| **OCR-first 操控** | `screen_capture` / `screen_tap` / `screen_tap_text` / `screen_swipe` / `screen_keyevent` | 默认纯紧凑 WinRT OCR 坐标返回（`include_image=True` 按需看图）、支持 `send_to_qq=True` 直推 QQ |
| **MAA 配置与日志** | `arknights_get_config` / `arknights_update_tasks` / `arknights_read_logs` | 只读摘要与原子开关 `gui.new.json`（自动 `.bak` 备份）、诊断 `gui.log`/`asst.log` |
| **MAA 自动更新** | `arknights_check_maa_update` / `arknights_update_maa` | 检查并一键更新 MAA 本体与热更游戏资源，自动刷新 PRTS 关卡库 |
| **PRTS 作业站** | `arknights_search_copilot` / `arknights_download_copilot` | 全量 PRTS 关卡库映射（支持 EX/S/H/突袭与同名活动消歧）、UTF-8 无 BOM 校验缓存 |
| **日常与抄作业** | `arknights_run_daily` / `arknights_run_copilot` | 原生 `MAA.exe` 日常监控 + 独立进程 `MaaCore.dll` 后台抄作业（均支持后台完成回调） |
| **任务与系统** | `task_status` / `task_wait` / `task_stop` / `system_time_and_schedule` / `qq_send_image` | 后台任务控制、Windows 计划任务避让检查、定向推送本机截图到 QQ |

---

## 快速部署（Windows 挂机物理机）

### 1. 安装依赖（要求 Python 3.11+）

```powershell
git clone https://github.com/ReElaine/MochiPaw.git D:\MochiPaw
cd D:\MochiPaw
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

### 2. 准备 `config.yaml`

```powershell
Copy-Item config.example.yaml config.yaml
```

按本机环境填写 `emulator`、`arknights.maa_dir`、`qq_official`（`app_id`、`client_secret`、`allowed_openids`）与 `agy_bridge`，然后运行自检与插件安装：

```powershell
.\.venv\Scripts\python.exe -m mochipaw check -c config.yaml
.\.venv\Scripts\python.exe -m mochipaw install-agy-plugin -c config.yaml
```

### 3. 启动常驻服务

双击（推荐以管理员身份运行）或直接执行：

```powershell
scripts\start_mochipaw_qq.bat
```

如需开机/登录自动以管理员权限在桌面 Session 1 静默拉起（无 UAC 弹窗），可在管理员 PowerShell 中注册任务计划：

```powershell
$action    = New-ScheduledTaskAction -Execute "cmd.exe" -Argument '/c "D:\MochiPaw\scripts\start_mochipaw_qq.bat"' -WorkingDirectory "D:\MochiPaw"
$trigger   = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\$env:USERNAME"
$trigger.Delay = "PT15S"
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Highest
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
Register-ScheduledTask -TaskName "MochiPaw_AGY_QQ" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
```

---

## 独立 MCP Server / 其他模式

```powershell
# 标准 stdio MCP（适用于本地 IDE / CLI 客户端）
python -m mochipaw mcp -c config.yaml --transport stdio

# Streamable HTTP MCP（适用于跨机接入）
python -m mochipaw mcp -c config.yaml --transport http --host 127.0.0.1 --port 8765 --token YOUR_TOKEN

# 独立 OneBot v11 / 本地终端调试（无模拟器可加 --mock）
python -m mochipaw serve -c config.yaml
python -m mochipaw cli -c config.yaml --mock
```

## 运行单元测试

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```
