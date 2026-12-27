<div align="center">

<img src="assets/banner.png" alt="MochiPaw Banner" width="100%" />

<br />

**官方 QQ Bot（私聊 + 多 Bot 群聊）× 通用 Agent CLI 桥接（`agy` / `codex` / `dsh`）× 独立共享游戏执行器（`mochipaw game`）**

把本机已登录的官方 Agent CLI 变成常驻 QQ 助手与多智能体群聊协作成员；内置高可读 Markdown 卡片渲染、一键初始化向导、跨进程热更新与可插拔游戏自动化底座（内置《明日方舟》插件）。

<p>
  <img alt="Version" src="https://img.shields.io/badge/version-v0.2.0-6366f1?style=flat-square" />
  <img alt="Python" src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white" />
  <img alt="Platform" src="https://img.shields.io/badge/platform-Windows-0078d4?style=flat-square" />
  <img alt="Protocol" src="https://img.shields.io/badge/protocol-MCP%20%7C%20ACP%20v1%20%7C%20App%20Server-0ea5e9?style=flat-square" />
  <img alt="Backends" src="https://img.shields.io/badge/backends-AGY%20%7C%20Codex%20%7C%20DSH-8b5cf6?style=flat-square" />
</p>

<p>
  <a href="#-3-分钟快速上手">快速上手</a> ·
  <a href="#-核心能力">核心能力</a> ·
  <a href="#%EF%B8%8F-qq-快捷指令">QQ 指令</a> ·
  <a href="#%EF%B8%8F-系统架构">系统架构</a> ·
  <a href="#%EF%B8%8F-内置-mcp-工具">MCP 工具</a> ·
  <a href="#%EF%B8%8F-安全机制与测试">安全与测试</a>
</p>

</div>

---

## 🚀 3 分钟快速上手

### 1. 环境准备（Windows · Python 3.11+）

确保本机已安装并登录任意一个官方 Agent CLI（本仓库不打包第三方 Agent 本体）：
- **Antigravity CLI (`agy`)**：安装官方 `agy` 并完成登录（[scripts/agy_login.bat](scripts/agy_login.bat) 可带系统代理拉起）；或
- **OpenAI Codex CLI (`codex`)**：安装 Codex 桌面端 / Microsoft Store / `npm i -g @openai/codex` 并运行 `codex login`；或
- **DeepSeek Harness (`dsh`)**：运行 `npm i -g @deepseek-ai/dsh` 并完成登录配置。

克隆仓库并创建标准虚拟环境（推荐 `python -m venv`，避免 Windows OpenSSH S4U 令牌下的 junction 兼容性问题）：

```powershell
git clone https://github.com/ReElaine/MochiPaw.git D:\MochiPaw
cd D:\MochiPaw
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

### 2. 一键初始化与诊断

```powershell
# 1) 4 步交互式向导：自动探测 CLI / MuMu / MAA，生成精简 config.yaml、.env 与随机本地 MCP 令牌
.\.venv\Scripts\python.exe -m mochipaw init

# 2) 分级环境自检（别名 doctor；无模拟器开发调试可加 --mock）
.\.venv\Scripts\python.exe -m mochipaw doctor

# 3) 若使用 agy 后端，同步安装 AGY 插件与受限 CLI 权限（非 agy 自动跳过）
.\.venv\Scripts\python.exe -m mochipaw install-agy-plugin --only-when-agy
```

### 3. 启动服务与绑定主人

```powershell
# 前台调试启动（或双击 scripts\start_mochipaw_qq.bat）
.\.venv\Scripts\python.exe -m mochipaw acp-qq -c config.yaml

# 正式日常使用推荐无黑框后台托管（自动启用崩溃/热更新外层守护）
wscript.exe //nologo scripts\start_mochipaw_qq_bg.vbs
```

> [!IMPORTANT]
> **默认安全拦截（Fail-Closed）**：新建配置中 `qq_official.allowed_openids` 默认为空 `[]`，不会放行陌生人。启动后用自己的 QQ 给机器人发一条消息，机器人会一次性回复你的 `openid`；将其写入 `config.yaml` 的 `allowed_openids` 后重启即可正常对话。

---

## ✨ 核心能力

| 场景 | 体验与能力亮点 |
|---|---|
| **💬 官方 QQ 私聊与群聊** | 私聊支持原生流式打字机（`/stream`）；无原生 Markdown 权限时自动渲染**高清暗色 PNG 卡片图**（等宽/中文混排无乱码、彩色 Emoji、自适应表格与截断提示）；支持图片与受限文件附件双向收发。 |
| **🤖 三后端热切 & 人设隔离** | 原生接入 `agy` / `codex` / `dsh`，支持对话中途插话（Steering）、`/model` 与 `/backend` 原地热切换、按模型家族自动隔离人设与会话，以及 `/new` 历史栈撤销（`/undo`）。 |
| **🏠 多 Bot 同群协作（`mochipaw room`）** | 宿主机单点 HTTP Hub（`127.0.0.1:8770`），不同 `app_id` 机器人以各自真头像同群聊天、定向 `@`、两段式随机调度、主控协作分派与静默/直播选举。 |
| **🎮 独立共享游戏执行器（`mochipaw game`）** | 单实例本地 MCP 服务（`127.0.0.1:8780/mcp`），通过资源锁（`device:mumu:0` / `desktop:foreground` / `global`）隔离模拟器与 PC 游戏任务，多 Bot 共享挂载、任务历史 JSONL 持久化、重启 Bot 不打断挂机。 |
| **⚔️ 《明日方舟》内置插件（可选）** | OCR-first 低耗导航、`MAA.exe` 原生日常、独立子进程 `MaaCore.dll` 抄 PRTS 作业 + 稳定结算抓拍、森空岛实时练度/仓库 + 企鹅物流 LP 算料、MAA 配置原子写回与 `.bak` 一键回滚。 |
| **🔄 真·跨进程热更新** | `acp-qq` / `room` / `game` 全部内置外层守护；管理员发 `/update` 自动 `git pull --ff-only`、校验运行中 commit 防止多 Bot 假成功，并联动重启 `GameHub` 与 `RoomHub`。 |

---

## ⌨️ QQ 快捷指令

桥接层本地秒回，不消耗模型额度且不会污染 CLI 群聊上下文。

> [!NOTE]
> 在多 Bot **共享群聊**中，`/room`、`/stop`、`/continue` 为免 `@` 共享指令；其余单机指令在群内需 `@对应机器人` 触发。管理员权限私聊校验 `allowed_openids`，群聊校验 `allowed_group_admin_openids`（两套命名空间独立）。

### 常用指令（`/help` 默认展示）

| 指令 | 说明 |
|---|---|
| `/model [序号\|关键词\|default]` | 查看或热切换当前模型（跨模型家族自动切换人设与独立会话） |
| `/status [detail]` | 默认展示 4~5 行精简运行状态；加 `detail` 查看会话 ID、协议模式、回调计数与插件详情 |
| `/stop` | 立即中止后台任务、推理轮次与群聊队列；若 `GameHub` / `RoomHub` 断联会显式告警不静默吞错 |
| `/compact` | 手动压缩当前对话上下文 |
| `/new`（`/reset` / `新对话`） | 开启全新对话（自动归档原会话 ID，误操作可立即发 `/undo` 撤回） |
| `/usage` | 查看 AGY 模型配额、Codex 订阅窗口余量或 DSH 上下文占用 |
| `/room [status [detail]\|tail N\|elect\|lead 名字]` | 查看共享房间状态、历史记录、发起主控选举或任命主控 |
| `/continue`（`/继续`） | 为暂停的群聊自动分派 / 公开讨论 / 互 `@` 接龙续杯 |

### 高级与运维指令（`/help admin` 展示）

| 指令 | 说明 |
|---|---|
| `/undo`（`/restore` / `撤销新对话`） | 撤回最近一次 `/new`，恢复上一条对话上下文（最多保留最近 3 条） |
| `/backend [agy\|dsh\|codex\|default]` | 查看或原地热切换 Agent 后端 |
| `/effort [选项\|default]` | 调整推理深度 |
| `/stream [on\|off]` / `/md [auto\|native\|image\|text]` | 开关私聊流式输出 / 切换 Markdown 卡片图或纯文本渲染模式 |
| `/autocompact [on\|off\|now]` | 查看、开关或立即执行空闲自动压缩上下文 |
| `/version [agy\|dsh\|codex\|cli]` | 检查 MochiPaw 与三端 CLI 版本及上游更新（同 `/update check`） |
| `/update [check\|agy\|dsh\|codex\|cli\|force]` | 管理员拉取代码更新并联动重启本服务及 `GameHub` / `RoomHub`，或无重启升级外部 CLI |
| `/restart [force]` | 管理员优雅重启服务（存在本地或 `GameHub` 运行中任务时默认拦截） |

---

## 🗺️ 系统架构

```mermaid
flowchart LR
    QQ["QQ 客户端（私聊 C2C / 多 Bot 群聊）"] <--> QQBot["QQ 官方 Bot 网关\nMessageChannel · WebSocket · 流式 / 卡片图"]
    QQBot <--> Bridge["MochiPaw Bridge (mochipaw acp-qq × 1..N)\n守护重启 · 快捷指令 · 反向唤醒 · 人设隔离"]
    Bridge <== "可选 HTTP 长轮询\n127.0.0.1:8770" ==> Room["RoomHub (mochipaw room)\nJSONL 真相源 · 去重调度 · 守护重启"]
    Bridge <== "ACP v1 / App Server\nAgentProvider" ==> ACP["官方 Agent CLI\nagy acp | codex app-server | dsh --profile acp"]
    ACP <== "Streamable HTTP MCP\n127.0.0.1:8765" ==> BotMCP["Bot 内置 MCP\nqq_send_image · qq_send_file · 共享交接"]
    ACP <== "Streamable HTTP MCP\n127.0.0.1:8780" ==> GameHub["GameHub (mochipaw game)\n单实例资源锁 · 任务历史落盘 · 守护重启"]
    GameHub --> Device["HostDevicePlugin\nMuMu 12 / ADB · PC 窗口截屏 · WinRT OCR"]
    GameHub --> Arknights["明日方舟插件（可选）\nMAA.exe · MaaCore.dll · 培养规划闭环"]
```

---

## 🛠️ 内置 MCP 工具

| 分类 | 工具名 | 核心能力 |
|---|---|---|
| **设备与窗口操控** | `emulator_control` | 一步巡检与启停 MuMu 12 / ADB / 前台应用 / `MAA.exe` 占用（配置 `arknights.scheduled_task_name` 时同步返回 Windows 计划任务倒计时） |
| **OCR-first 导航** | `screen_capture` / `screen_act` | 支持模拟器与 Windows PC 桌面/指定窗口截屏；默认返回紧凑 WinRT OCR `{text, x, y}`，`include_image=True` 按需看图；支持 `tap_text` / `tap` / `swipe` / `key` |
| **后台任务管理** | `task_manage` | 统一查询（含重启后回载的历史记录）、停止或同步等待后台游戏任务 |
| **方舟日常与抄作业** | `arknights_run_daily` / `arknights_copilot` | 原生拉起 `MAA.exe` 跑日常并解析 `gui.log`；独立 `MaaCore.dll` 子进程抄 PRTS 作业并稳定抓拍结算图 |
| **MAA 配置与维护** | `arknights_maa_config` / `arknights_read_logs` / `arknights_maa_update` | 读取、原子修改或 **`action="restore"` 一键回滚 `.bak` 备份**；诊断 `gui.log` / `asst.log`；不停服热更 MAA 本体与资源 |
| **培养规划闭环** | `arknights_training_recommend` / `arknights_farming_plan` / `arknights_get_operator_status` / `arknights_plan_manage` / `arknights_update_gamedata` | 森空岛实时 Box 与仓库 × PRTS 边际收益 × 国服解包 5 段算料 × 企鹅物流 LP 全局求解，持久化队列存放在 `data/services/arknights/arknights_plans.json` |
| **QQ 推图与发文件** | `qq_send_image` / `qq_send_file` | 仅 `acp-qq` 自动注册，将截图或受白名单保护的 PDF / Markdown / ZIP 等文件发至 QQ |

---

## 📚 进阶部署与运维指南

<details>
<summary>🏠 多 Bot 同群 + 独立游戏执行器部署（<code>mochipaw room</code> + <code>mochipaw game</code>）</summary>

保持 `1 config = 1 进程`，建议将多实例配置集中存放在 `data\configs\`（已 `.gitignore`）：

```powershell
# 1. 启动多 Bot 共享房间 Hub（默认 127.0.0.1:8770，内置守护与 /v1/admin/restart）
wscript.exe //nologo scripts\start_mochipaw_room_bg.vbs "data\configs\config_room.yaml"

# 2. 启动单实例共享游戏执行器 GameHub（默认 127.0.0.1:8780/mcp，内置守护与任务历史持久化）
wscript.exe //nologo scripts\start_mochipaw_game_bg.vbs "data\configs\config_game.yaml"

# 3. 分别启动各机器人实例（AGY / Codex / DSH 均可通过 game_hub 配置共享挂载 :8780/mcp）
wscript.exe //nologo scripts\start_mochipaw_qq_bg.vbs "config.yaml"
wscript.exe //nologo scripts\start_mochipaw_qq_bg.vbs "data\configs\config_codex.yaml"
wscript.exe //nologo scripts\start_mochipaw_qq_bg.vbs "data\configs\config_dsh.yaml"
```

**多实例隔离要点**：
1. **`runtime.data_dir` 各自独立**（如 `data\agy`、`data\codex`、`data\dsh`），避免 PID 追踪与重启通知互相覆盖。
2. **`acp_bridge.workdir` 独立于仓库根目录**（如 `data\codex\workspace`），避免 Windows 沙盒 ACL 污染 `.venv`。
3. 启用 `game_hub.enabled: true` 后，可在 Bot 侧设 `arknights.enabled: false`，由单实例 `GameHub` 统一托管所有游戏插件与设备资源锁。
4. 不同 `app_id` 看到的群 `group_openid` 各自独立，在对应 Bot 的 `room.group_bindings` 中均映射到同一逻辑房间名（如 `"main"`）即可同房协作。

</details>

<details>
<summary>🪟 配置 Windows 登录自动静默启动（管理员 Session 1 任务计划）</summary>

为确保 Keyring 凭据、MuMu 12 与原生 `MAA.exe` 权限正常且无控制台黑框弹出，推荐在管理员 PowerShell 中注册交互式登录任务计划：

```powershell
$action    = New-ScheduledTaskAction -Execute "wscript.exe" -Argument '//nologo "D:\MochiPaw\scripts\start_mochipaw_qq_bg.vbs"' -WorkingDirectory "D:\MochiPaw"
$trigger   = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\$env:USERNAME"
$trigger.Delay = "PT15S"
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Highest
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
Register-ScheduledTask -TaskName "MochiPaw_AGY_QQ" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
```

多服务部署时可按同样方式为 `MochiPaw_Room`（`start_mochipaw_room_bg.vbs`，延迟 `PT10S`）、`MochiPaw_Game`（`start_mochipaw_game_bg.vbs`，延迟 `PT12S`）及各个 Bot 注册独立任务。

</details>

<details>
<summary>🔧 独立 MCP Server 模式（接入 Claude Code / Cursor / Codex）</summary>

```powershell
# 标准 stdio MCP
.\.venv\Scripts\python.exe -m mochipaw mcp -c config.yaml --transport stdio

# Streamable HTTP MCP（强烈建议配置 --token 或 MCP_AUTH_TOKEN）
.\.venv\Scripts\python.exe -m mochipaw mcp -c config.yaml --transport http --host 127.0.0.1 --port 8765 --token YOUR_TOKEN
```

</details>

<details>
<summary>📁 项目结构一览</summary>

```text
MochiPaw/
├── assets/                                 # 头图与头像素材
├── config.example.yaml                     # 完整配置参考模板（支持 .env 变量注入）
├── .env.example                            # 环境变量模板（QQ / Room / GameHub / MCP / 森空岛）
├── personas/                               # 角色与公共提示词（common.md / gemini.md / claude.md / codex.md / deepseek.md）
├── integrations/agy-plugin/mochipaw/       # AGY CLI 插件清单、规则与方舟自动化 Skill
├── scripts/                                # Windows 前台/无窗托管启动脚本（qq / room / game / login）
├── src/mochipaw/
│   ├── main.py                             # 标准 CLI 子命令入口（init / check / doctor / acp-qq / room / game / mcp）
│   ├── cli_wizard.py                       # 交互式快速初始化向导（自动探测环境、生成安全最小配置）
│   ├── bot/                                # MessageChannel · QQ 官方 WS / 流式 / 高清 Markdown 卡片 / 附件校验
│   ├── bridge/                             # 通用 Agent Runner · 快捷指令 · 会话撤销 · 跨进程热更新 · CLI 更新
│   │   └── providers/                      # AgentProvider 适配器（agy.py / codex.py / dsh.py / base.py / registry.py）
│   ├── core/                               # MochiPlugin 契约 · ToolRegistry · 资源锁与历史持久化 TaskManager
│   ├── room/                               # 宿主机共享群聊 Hub / JSONL 存储 / 长轮询客户端 / 调度与选举
│   ├── game_hub/                           # 单实例共享游戏执行器 HTTP MCP Server 与客户端
│   ├── games/
│   │   ├── runtime/                        # HostDevicePlugin · Windows PC 桌面/窗口截屏 · ExternalProcessRunner
│   │   ├── emulator/                       # MuMu 12 · ADB 稳定帧抓拍 · WinRT OCR · 可选计划任务查询
│   │   └── arknights/                      # PRTS · MaaCore 隔离 Worker · MAA 配置/备份回滚/日志/更新 · 培养规划
│   └── mcp/                                # 标准 stdio & Streamable HTTP MCP Server
└── tests/                                  # 覆盖全链路的 Mock 单元测试套件
```

</details>

---

## 🛡️ 安全机制与测试

- **默认安全拦截（Fail-Closed）**：QQ 私聊（`allowed_openids`）与群聊（`allowed_group_openids`）白名单留空时一律拒绝访问；私聊管理员与群管理员命名空间相互隔离。
- **本地 HTTP 防跨域与鉴权**：Bot MCP（`:8765`）、RoomHub（`:8770`）与 GameHub（`:8780`）均不发送 `Access-Control-Allow-Origin`、对携带 `Origin` 头的浏览器跨域请求直接返回 `403 Forbidden`，使用 `hmac.compare_digest` 校验 Bearer Token 并限制 `16 MiB` 请求体上限。
- **配置与会话可逆保护**：`arknights_maa_config` 写入前强制检测 `MAA.exe` 占用、生成时间戳 `.bak` 备份并支持 `action="restore"` 一键回滚；`/new` 自动归档最近 3 条会话 ID 支持 `/undo` 撤回。
- **附件与凭证隔离**：入站附件实施扩展名 + MIME 白名单与三层大小上限；出站文件受目录白名单及 `.env` / `config.yaml` / 私钥拦截保护；日志自动脱敏所有 Token 与密钥。

运行全量单元测试（Mock 全链路覆盖 QQ 私聊/群聊、安全防线、卡片渲染、CLI 向导、跨进程热更新、RoomHub、GameHub、OCR、PRTS 与企鹅物流求解）：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## 🙏 致谢

MochiPaw 站在多个优秀开源社区项目的肩膀上构建而成：

- [MaaAssistantArknights (MAA)](https://github.com/MaaAssistantArknights/MaaAssistantArknights) & [PRTS 作业站](https://prts.maa.plus/)
- [AnnAngela/maa-job-training-list](https://github.com/AnnAngela/maa-job-training-list)（干员边际收益分析算法参考）
- [Penguin Statistics 企鹅物流](https://penguin-stats.cn/)（全局线性规划求解与国服掉落矩阵）
- [Kengxxiao/ArknightsGameData](https://github.com/Kengxxiao/ArknightsGameData)（国服一手游戏解包数据）
