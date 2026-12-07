<div align="center">

<img src="assets/banner.svg" alt="MochiPaw Banner" width="100%" />

<br />

**面向多游戏插件化扩展的 AI 自动化 MCP Server × 通用 ACP Agent（`agy` / `dsh`）× 官方 QQ Bot 桥接助手**

在手机 QQ 里用自然语言远程推图抄作业、跑 MAA 日常、规划全流程干员培养与一键热更新服务（原 `AutoArkKnights` 全面升级版）。

<p>
  <img alt="Version" src="https://img.shields.io/badge/version-v0.2.0-6366f1?style=flat-square" />
  <img alt="Python" src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white" />
  <img alt="Platform" src="https://img.shields.io/badge/platform-Windows-0078d4?style=flat-square" />
  <img alt="Protocol" src="https://img.shields.io/badge/protocol-MCP%20%7C%20ACP%20v1-0ea5e9?style=flat-square" />
  <img alt="Backends" src="https://img.shields.io/badge/ACP%20backends-AGY%20%7C%20DSH-8b5cf6?style=flat-square" />
  <img alt="Tests" src="https://img.shields.io/badge/tests-65%20passed-10b981?style=flat-square" />
</p>

<p>
  <a href="#-在-qq-里怎么玩">使用场景</a> ·
  <a href="#-核心特性">核心特性</a> ·
  <a href="#%EF%B8%8F-系统架构">系统架构</a> ·
  <a href="#%EF%B8%8F-内置-mcp-工具">MCP 工具</a> ·
  <a href="#%EF%B8%8F-qq-快捷指令">QQ 快捷指令</a> ·
  <a href="#-快速部署">快速部署</a> ·
  <a href="#%EF%B8%8F-安全机制与开发测试">安全与测试</a>
</p>

</div>

---

## 💬 在 QQ 里怎么玩

| 你在手机 QQ 发什么 | MochiPaw 会做什么 |
|---|---|
| *「看看模拟器开了没，帮我打通 DS-1 到 DS-8」* | 一步巡检 MuMu 12 / ADB / `MAA.exe` / Windows 定时任务倒计时 → OCR-first 选关进入准备界面 → 检索 PRTS 作业并拉起独立 `MaaCore.dll` 进程抄作业，每关结束后**帧间稳定抓拍结算图并自动反向唤醒汇报** |
| *「现在有空，帮我把今天 MAA 日常跑完」* | 原生拉起本机 `MAA.exe` 完整复用周计划、备选关卡、`OperProgress` 养成与退模拟器设置，退出后自动增量解析 `debug/gui.log` 推送日常完成摘要 |
| *「我下一位优先练谁？算算要刷哪些图，顺便写进 MAA」* | 直连森空岛实时 Box + `/api/v1/game/cultivate/player` 实时仓库 → 结合 PRTS 萨拉托加作业计算边际收益 → 国服解包 5 段算料直喂企鹅物流全局求解 → 经你确认后直接把推荐关卡写入 `Fight` 并把培养计划同步置顶到 MAA「干员养成」 |
| *「刚推了新代码 / 切换模型试试」* | 发送 `/model` 秒切模型与人设并独立保留记忆；白名单管理员发送 `/update` 自动 `git pull --ff-only`、按需同步插件、重启并在就绪后主动发 QQ 回执 |

---

## ✨ 核心特性

- **🔌 通用 ACP v1 常驻热引擎（官方 `agy` & `@deepseek-ai/dsh`）**
  - 直接调用挂机机上已安装的**官方版本** `agy acp` 或 `dsh --profile acp`（仓库不打包任何第三方 Agent 本体），在 `config.yaml` 的 `acp_bridge.backend` 配置 `"agy"` 或 `"dsh"` 即可复用全套 QQ 流式、反向回调与任务互斥锁。
  - 启动即预热、常驻保活，零冷启动；AGY 后端支持对话中途**实时插话引导（Mid-turn Steering）**，DSH 后端自动通过标准 `mcpServers` 挂载本地 HTTP MCP 并自动批准权限请求。
  - 支持 `/model` 热切模型、`/effort` 调推理深度，以及**按模型家族自动切换人设提示词**（如 [personas/gemini.md](personas/gemini.md)、[personas/claude.md](personas/claude.md)）并跨后端、跨人设隔离会话不串戏。
  - 完整保留 `agy-qq` CLI 别名、`agy_bridge:` 配置节兼容与旧版 `data/agy_sessions.json` 自动迁移，现有环境可直接无缝热更新。

- **💬 QQ 官方 Bot 原生流式 & 多模态体验**
  - 支持 QQ C2C 原生打字机流式 Markdown（`/stream`），在未开放原生 Markdown 权限的环境下自动无感降级为高清 Markdown 卡片图或去星号美化纯文本（`/md`）。
  - 支持自动截屏推送到 QQ、用户发送截图看图排障，以及受限白名单保护的非图片文件附件接收（`.json` / `.txt` / `.md` / `.yaml` / `.csv` / `.log` / `.pdf` / `.zip` 等）。

- **👁️ OCR-first 轻量化视觉操控**
  - `screen_capture` 与 `screen_act` 默认**只返回紧凑的 Windows 原生 WinRT OCR 文字与 `0~1000` 中心坐标**，绝不向 AI 上下文塞历史截图导致越聊越慢；仅在无文字图标、异常弹窗或需要核验星级时显式 `include_image=True`。
  - 抄作业结算抓拍内置等待与**帧间稳定检测**，确保三星评价与掉落动画完全展开后再落盘推送。

- **⚙️ 日常与抄作业双轨解耦**
  - **原生日常（`arknights_run_daily`）**：直接异步拉起本机 `MAA.exe`，完整复用桌面版周计划、备选关卡、干员养成与 `ExitEmulator, ExitSelf` 后置动作，退出后增量解析 `debug/gui.log` 汇报结果。
  - **PRTS 抄作业（`arknights_copilot`）**：在独立隔离 Worker 子进程中加载 `MaaCore.dll`（自动补载 `cache/resource` 热更资源），跑完即刻释放句柄，支持**不停服直接在线更新 MAA 本体与资源**（`arknights_maa_update`）。

- **📊 零幻觉全流程干员培养规划闭环**
  - **作业边际收益推荐（`arknights_training_recommend`）**：实时拉取森空岛全 Box（支持 `cred,token` 与 `skland_hg_token` 鹰角通行证 OAuth 自动续期，兼容官服/B 服与多形态阿米娅），叠加 PRTS 作业站（默认萨拉托加 `7661`）计算边际解锁作业收益。
  - **精确算料 × 实时仓库 × 企鹅物流求解（`arknights_farming_plan`）**：国服一手解包表（`Kengxxiao/ArknightsGameData` 多镜像）累加 5 段养成消耗，直连森空岛 `/api/v1/game/cultivate/player` 实时拉取 100+ 种仓库物资（无需模拟器扫仓，自动识别芯片组 `32x2` 合成双芯片并提示红票换助剂），直喂企鹅物流全局 LP（含离线掉落矩阵与加工站配方兜底），并支持写回 MAA `Fight` 与 `OperProgress`（[maa_config.py](src/mochipaw/games/arknights/maa_config.py) 原子编辑 + `.bak` 备份 + 回读校验）。

---

## 🗺️ 系统架构

```mermaid
flowchart LR
    QQ["QQ 客户端（手机 / PC）"] <--> QQBot["QQ 官方 Bot 网关\nWebSocket C2C · 原生流式 / 卡片图"]
    QQBot <--> Bridge["MochiPaw Bridge (mochipaw acp-qq)\n自重启守护 · 快捷指令 · 反向唤醒 · 人设隔离"]
    Bridge <== "ACP v1 JSON-RPC" ==> ACP["官方 ACP Agent 后端\nagy acp 或 dsh --profile acp"]
    ACP <== "Streamable HTTP MCP\nhttp://127.0.0.1:8765/mcp" ==> MCP["MochiPaw MCP Server\nToolRegistry + TaskManager"]
    MCP --> Screen["ADB + WinRT OCR\nOCR-first 导航 · 稳定帧抓拍"]
    MCP --> Daily["原生 MAA.exe 日常\ngui.new.json 编辑 · gui.log 解析"]
    MCP --> Copilot["独立 Worker MaaCore.dll\nPRTS 作业执行 · 不停服热更"]
    MCP --> Planner["干员培养规划闭环\n森空岛 · PRTS · 国服解包 · 企鹅物流"]
```

<details>
<summary>📈 展开查看「干员培养规划闭环」数据流图</summary>

```mermaid
flowchart LR
    Skland["森空岛官方 API\n实时 Box + cultivate/player 仓库"] --> Rec["arknights_training_recommend\nPRTS 边际收益排行"]
    PRTS["PRTS 作业站\n快照 + 增量同步"] --> Rec
    Rec --> Queue["arknights_plan_manage\n持久化培养队列"]
    Queue --> Cost["国服解包 5 段算料\n精英 / 等级 / 技能 / 专精 / 模组"]
    Skland --> Cost
    Cost --> Penguin["企鹅物流全局 LP\n合成步骤 + 刷图关卡 + 回体天数"]
    Penguin --> MAA["arknights_maa_config\n写回 Fight StagePlan + OperProgress Plans"]
```

</details>

> [!NOTE]
> 除主力 `acp-qq` 桥接外，MochiPaw 同时保留标准 MCP Server（`mochipaw mcp --transport stdio|http`），可直接接入 Claude Code、Codex、Cursor 等任意 MCP 客户端；以及独立的 OneBot v11 / 本地 CLI 调试模式（`mochipaw serve` / `mochipaw cli`）。

---

## 🛠️ 内置 MCP 工具

> [!TIP]
> 独立运行 `mochipaw mcp` 时暴露全部 **14 个核心工具**；通过 `mochipaw acp-qq` 启动（无论选 `agy` 还是 `dsh` 后端）时会额外自动注册 QQ 桥接专属的 `qq_send_image`，共 **15 个工具**。

| 分类 | 工具名 | 核心能力 |
|---|---|---|
| **模拟器与系统调度** | `emulator_control` | `status`（一步获取 MuMu 12 / ADB / 前台应用 / `MAA.exe` 占用 + 本机时间与 `定时启动MAA` 倒计时）、`start`（幂等拉起）、`stop` |
| **OCR-first 操控** | `screen_capture` | 默认返回紧凑 WinRT OCR `{text, x, y}` 与 `saved_path`；支持 `include_image=True` 按需看图、`send_to_qq=True` 直推 QQ |
| **OCR-first 操控** | `screen_act` | 统一操控屏幕：`tap_text`（按 OCR 按钮文字点击，优先）、`tap`（`0~1000` 坐标）、`swipe`、`key`（`BACK`/`HOME`/`ENTER`） |
| **PRTS 抄作业** | `arknights_copilot` | 三合一 `search`（同名活动消歧 / 突袭筛选）/ `download` / `run`（独立 `MaaCore.dll` 子进程 + 稳定结算帧抓拍） |
| **原生 MAA 日常** | `arknights_run_daily` | 原生拉起本机 `MAA.exe` 执行日常任务链，退出后增量解析 `debug/gui.log` 回调汇报，带 45 分钟超时与强杀树保护 |
| **MAA 配置运维** | `arknights_maa_config` | `get` 读取队列、`Fight` 关卡与 `OperProgress` 有序培养计划；`update` 原子改开关、写 `Fight`、增删改/调序 `OperProgress` 或一键同步培养清单 |
| **MAA 诊断与更新** | `arknights_read_logs` | 读取并诊断 `debug/gui.log` 与 `debug/asst.log`，支持只看报错、关键词过滤与自动过滤无害 Toast 警告 |
| **MAA 诊断与更新** | `arknights_maa_update` | `check` 比对远程活动与版本；`update` 自动在线热更资源或本体并重载 PRTS 缓存 |
| **后台任务管理** | `task_manage` | 统一管理后台异步任务：`status`、`stop`（含终止 `MAA.exe` 进程树）、`wait`（交互式同步等待与结算 OCR） |
| **培养推荐** | `arknights_training_recommend` | 拉取森空岛实时 Box × PRTS 作业站计算边际解锁收益，输出已有干员培养优先级与未拥有高频榜 |
| **算料与刷图规划** | `arknights_farming_plan` | 实时仓库（`/api/v1/game/cultivate/player`）+ 5 段精确算料 + 企鹅物流全局求解（含离线兜底与双芯片合成识别） |
| **实时练度查询** | `arknights_get_operator_status` | 单查或批量查询森空岛实时干员练度（含三形态阿米娅与模组等级），留空返回账号 Box 总览 |
| **培养队列管理** | `arknights_plan_manage` | 持久化维护本地培养清单 `data/arknights_plans.json`（`list` / `add` / `update` / `remove` / `reorder` / `clear`） |
| **解包缓存维护** | `arknights_update_gamedata` | 刷新 `Kengxxiao/ArknightsGameData` 国服精简缓存，可选同步刷新 PRTS 快照与企鹅物流掉落矩阵 |
| **QQ 推图专属** | `qq_send_image` | 仅 `acp-qq` 模式自动注册，将本机截图直接发送给当前对话的 QQ 用户 |

---

## ⌨️ QQ 快捷指令

以下指令在桥接层秒级响应，**不消耗 AI 模型配额**：

| 指令 | 说明 |
|---|---|
| `/model [序号\|关键词\|default]` | 查看后端可用模型列表，或热切换模型（跨模型家族自动切换人设与独立会话） |
| `/effort [选项\|default]` | 调整推理深度（AGY：`low / medium / high / xhigh / max`；DSH：`off / low / high / max`） |
| `/stream [on\|off]` | 开关 QQ 官方 C2C 原生打字机流式回复 |
| `/md [auto\|native\|image\|text]` | 切换 Markdown 渲染策略 |
| `/usage` | 查询当前 AGY 模型配额，或查看 DSH 当前会话上下文 Token 占用 |
| `/status` | 查看当前后端（`AGY` / `DSH`）、热进程状态、模型/人设与后台挂机任务 |
| `/stop` | 立即中止当前后台 MAA 任务及正在进行的 AI 推理轮次 |
| `/compact` | 压缩当前对话上下文（完成后自动发送 QQ 回执） |
| `/new` | 开启全新对话（仅清除当前人设下的上下文记忆） |
| `/restart [force]` | 优雅自重启 MochiPaw 服务（**仅白名单管理员**，运行中任务默认受保护） |
| `/update [force]` | 一键 `git pull --ff-only` + 按需同步插件与依赖 + 自重启并推送就绪通知（**仅白名单管理员**） |
| `/help` | 查看完整帮助说明 |

---

## 🚀 快速部署

### 1. 环境准备（Windows · Python 3.11+）

确保挂机机已安装以下运行环境之一：
- **Antigravity CLI (`agy`)**：安装官方 `agy` 并完成登录（[scripts/agy_login.bat](scripts/agy_login.bat) 可带系统代理拉起）；或
- **DeepSeek Harness (`dsh`)**：安装官方 `npm i -g @deepseek-ai/dsh` 并完成登录配置。

克隆仓库并创建标准虚拟环境（推荐直接用标准 `python -m venv`，避免 Windows OpenSSH 环境下的链接兼容性问题）：

```powershell
git clone https://github.com/ReElaine/MochiPaw.git D:\MochiPaw
cd D:\MochiPaw
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

### 2. 配置 `config.yaml`

```powershell
Copy-Item config.example.yaml config.yaml
```

按本机实际路径编辑 `config.yaml`（基于 [config.example.yaml](config.example.yaml)，支持 `${ENV_NAME}` 从 `.env` 注入敏感密钥）：
- **模拟器与 MAA**：填写 `emulator`（`mumu_manager_path`、`adb_path`、`arknights_package`）与 `arknights.maa_dir`。
- **QQ 官方 Bot**：填写 `qq_official.app_id`、`client_secret` 与管理员 `allowed_openids`。
- **ACP 后端 & 森空岛凭证**：在 `acp_bridge` 选择 `"agy"` 或 `"dsh"`；在 `arknights` 下推荐配置长期有效的鹰角通行证凭证 `skland_hg_token`（自动换取与过期续期 `cred`），或网页 `skland_cred: "cred,token"`：

```yaml
acp_bridge:
  backend: "agy"            # "agy"（官方 agy acp）或 "dsh"（官方 dsh --profile acp）

arknights:
  skland_hg_token: "${SKLAND_HG_TOKEN:-}"  # 推荐：鹰角通行证登录凭证（可自动续期）
  skland_channel: "auto"                   # 自动匹配 emulator.arknights_package 的官服 / B 服
```

### 3. 自检与启动

```powershell
# 环境与 14 工具自检（无模拟器环境可加 --mock）
.\.venv\Scripts\python.exe -m mochipaw check -c config.yaml

# 若使用 agy 后端，同步安装 AGY 插件与 CLI 权限（dsh 后端会自动跳过）
.\.venv\Scripts\python.exe -m mochipaw install-agy-plugin -c config.yaml --only-when-agy

# 启动常驻服务（QQ Bot + 本地 HTTP MCP + 通用 ACP 桥接 + 外层自重启守护）
scripts\start_mochipaw_qq.bat
```

<details>
<summary>🪟 配置 Windows 登录自动静默启动（管理员 Session 1 任务计划）</summary>

为了确保 Keyring 凭据、MuMu 12 与原生 `MAA.exe` 权限正常，推荐在管理员 PowerShell 中注册交互式任务计划：

```powershell
$action    = New-ScheduledTaskAction -Execute "cmd.exe" -Argument '/c "D:\MochiPaw\scripts\start_mochipaw_qq.bat"' -WorkingDirectory "D:\MochiPaw"
$trigger   = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\$env:USERNAME"
$trigger.Delay = "PT15S"
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Highest
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
Register-ScheduledTask -TaskName "MochiPaw_AGY_QQ" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
```

</details>

<details>
<summary>🔧 其他运行模式（独立 MCP Server / OneBot v11 / 本地 CLI 调试）</summary>

```powershell
# 标准 stdio MCP（适用于任意本地 IDE / CLI 客户端）
.\.venv\Scripts\python.exe -m mochipaw mcp -c config.yaml --transport stdio

# Streamable HTTP MCP（跨机或容器接入，也可直接运行 scripts\start_mcp_http.bat）
.\.venv\Scripts\python.exe -m mochipaw mcp -c config.yaml --transport http --host 127.0.0.1 --port 8765 --token YOUR_TOKEN

# 独立 OneBot v11 / 本地终端调试（无模拟器可加 --mock）
.\.venv\Scripts\python.exe -m mochipaw serve -c config.yaml
.\.venv\Scripts\python.exe -m mochipaw cli -c config.yaml --mock
```

</details>

<details>
<summary>📁 项目结构一览</summary>

```text
MochiPaw/
├── assets/banner.svg                       # 仓库展示头图
├── config.example.yaml                     # 完整配置模板（支持 .env 变量注入）
├── personas/                               # 按模型家族切换的角色提示词（gemini.md / claude.md）
├── integrations/agy-plugin/mochipaw/       # AGY CLI 插件清单与明日方舟规则/Skill
├── scripts/                                # Windows 启动与登录脚本
├── src/mochipaw/
│   ├── bot/                                # QQ 官方 WebSocket / 流式 Markdown 卡片 / 附件安全处理 / OneBot
│   ├── bridge/                             # 通用 ACP Runner (AGY/DSH) · QQ 桥接服务 · 守护重启生命周期 · 插件安装
│   ├── core/                               # ToolRegistry · TaskManager 互斥与状态管理 · 内置调试 Agent
│   ├── games/
│   │   ├── emulator/                       # MuMu 12 · ADB 稳定帧抓拍 · WinRT OCR · Windows 计划任务查询
│   │   └── arknights/                      # PRTS 抄作业 · MaaCore 隔离 Worker · MAA 配置/日志/更新 · 森空岛/解包/企鹅物流规划
│   └── mcp/                                # 标准 stdio & Streamable HTTP MCP Server
└── tests/                                  # 覆盖桥接、MCP、OCR、PRTS、森空岛与规划求解的 65 项单元测试
```

</details>

---

## 🛡️ 安全机制与开发测试

- **配置防冲突保护**：[maa_config.py](src/mochipaw/games/arknights/maa_config.py) 写入 `gui.new.json` 前强制检测 `MAA.exe` 是否运行，修改前生成时间戳 `.bak` 备份、保留 BOM 并原子替换后回读校验。
- **零凭证泄露**：`config.yaml`、`*.bak`、`.env` 与 `data/` 均已 `.gitignore`；森空岛 `cred` / `token` 经由 `redact_secret()` 脱敏处理，绝不出现在日志与工具报错中。
- **热更新防撞车**：`/restart` 与 `/update` 仅限 `qq_official.allowed_openids` 白名单管理员触发；存在活跃任务或 `MAA.exe` 运行中时默认拦截，防止误杀挂机。
- **入站附件安全**：QQ 文件附件接收执行扩展名与 MIME 双重白名单、文件名穿越与保留字清洗，以及元数据 / `Content-Length` / 流式分块三层大小上限拦截。

运行全量单元测试（共 65 项，Mock 全链路覆盖 QQ、ACP 双后端、MCP、OCR、PRTS 与企鹅物流求解）：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## 🙏 致谢

MochiPaw 站在多个优秀的《明日方舟》开源社区项目肩膀上构建而成：

- [MaaAssistantArknights (MAA)](https://github.com/MaaAssistantArknights/MaaAssistantArknights) & [PRTS 作业站](https://prts.maa.plus/)
- [AnnAngela/maa-job-training-list](https://github.com/AnnAngela/maa-job-training-list)（干员边际收益分析算法参考）
- [Penguin Statistics 企鹅物流](https://penguin-stats.cn/)（全局线性规划求解与国服掉落矩阵）
- [Kengxxiao/ArknightsGameData](https://github.com/Kengxxiao/ArknightsGameData)（国服一手游戏解包数据）
