<div align="center">

<img src="assets/banner.png" alt="MochiPaw Banner" width="100%" />

<br />

**官方 QQ Bot（私聊 + 群聊）× 通用 Agent CLI 桥接（`agy` / `dsh` / `codex`）× 宿主机多 Bot 共享群聊（`mochipaw room`）× 可插拔 MCP 底座（内置《明日方舟》插件）**

把本机已登录的官方 Agent CLI 变成常驻 QQ 助手与多智能体群聊协作成员；默认零新增依赖，支持纯通用模式或一键开启《明日方舟》全流程自动化。

<p>
  <img alt="Version" src="https://img.shields.io/badge/version-v0.2.0-6366f1?style=flat-square" />
  <img alt="Python" src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white" />
  <img alt="Platform" src="https://img.shields.io/badge/platform-Windows-0078d4?style=flat-square" />
  <img alt="Protocol" src="https://img.shields.io/badge/protocol-MCP%20%7C%20ACP%20v1%20%7C%20App%20Server-0ea5e9?style=flat-square" />
  <img alt="Backends" src="https://img.shields.io/badge/backends-AGY%20%7C%20DSH%20%7C%20Codex-8b5cf6?style=flat-square" />
  <img alt="Tests" src="https://img.shields.io/badge/tests-119%20passed-10b981?style=flat-square" />
</p>

<p>
  <a href="#-功能介绍">功能介绍</a> ·
  <a href="#-在-qq-里怎么玩">使用场景</a> ·
  <a href="#%EF%B8%8F-系统架构">系统架构</a> ·
  <a href="#%EF%B8%8F-内置-mcp-工具">MCP 工具</a> ·
  <a href="#%EF%B8%8F-qq-快捷指令">QQ 快捷指令</a> ·
  <a href="#-快速部署">快速部署</a> ·
  <a href="#%EF%B8%8F-安全机制与开发测试">安全与测试</a>
</p>

</div>

---

## ✨ 功能介绍

MochiPaw 采用清晰的四层解耦架构：**`MessageChannel（QQ 交互入口）` ↔ `RoomHub（可选多 Bot 群聊调度）` ↔ `AgentProvider（推理引擎桥接）` ↔ `MochiPlugin / MCP（工具与外部能力）`**，仅依赖 `httpx`、`PyYAML`、`Pillow`、`websockets` 四个运行时包，每一层均可独立开关与扩展：

### 1. 💬 QQ Bot 交互层（私聊 C2C + 官方群聊）

- **`MessageChannel` 协议解耦与断线守护**：通过 [channel.py](src/mochipaw/bot/channel.py) 解耦通道实现与桥接服务，内置 QQ 官方 WebSocket 心跳与看门狗自动重连。
- **私聊原生流式 & 自适应渲染**：C2C 支持原生打字机流式 Markdown（`/stream`）；未开放原生 Markdown 权限时自动无感降级为高清 Markdown 卡片图或去星号美化纯文本（`/md`）。
- **QQ 官方群聊双事件与精准 `@` 识别**：
  - 同时支持 `GROUP_MESSAGE_CREATE`（全量免 `@` 群消息，需在 QQ 开放平台开启对应权限）与 `GROUP_AT_MESSAGE_CREATE`（仅 `@`），通过 `group_require_mention` 切换。
  - 兼容 QQ 群事件按 `app_id` 隔离的哈希 `member_openid` 机制：优先读取 `mentions` 中的 `is_you` 字段，并支持按 `username` / `member_nickname` 匹配成员别名（跳过显式 `bot: false` 的人类群友，避免误劫持 `@真人`），在网关 `READY` 后自动幂等回写 `bot_user_id` 与 QQ 昵称别名。
  - 群白名单与管理员命名空间独立（`allowed_group_openids`、`allowed_group_member_openids`、`allowed_group_admin_openids`），默认关闭群主动消息回退（`group_allow_active_fallback: false`），只使用被动回复 `msg_id` 票据，不消耗平台主动消息限额。
- **双向多模态与受限文件收发**：支持自动推送本机截图、接收用户发图排障，以及受扩展名 + MIME 双重白名单与三层大小上限保护的非图片文件附件（`.json` / `.txt` / `.md` / `.yaml` / `.csv` / `.log` / `.pdf` / `.zip` 等）；反向可通过 `qq_send_file` 发送 PDF / Markdown / 压缩包等文件卡片（>5MB 自动分片上传，受目录白名单与敏感文件拦截保护）。
- **命令上下文隔离与白名单热更新**：群内 `/status`、`/model`、未处理 `/...`（显式 `@` 本体的 `/compact` 除外）、旁观者看到的 `@其他Bot 中文别名`、`system` 横幅与选举过程记录均不会回传进 CLI 会话上下文；管理员可发 `/restart` 或 `/update` 触发外层守护进程安全 `git pull --ff-only`、按需同步插件、优雅重启并在就绪后主动推送 QQ 回执。

### 2. 🤖 通用 Agent CLI 桥接层（`AgentProvider`：AGY / DSH / Codex）

- **多后端常驻热引擎**：直接调用本机已安装的**官方版本** Agent CLI（仓库不打包任何第三方 Agent 本体）。除在配置中指定默认 `acp_bridge.backend` 外，也可随时发 `/backend agy`、`/backend dsh` 或 `/backend codex` **原地热切换**（不重启 QQ Bot 与 MCP Server，各方会话、模型与推理深度独立保留）：
  - **Antigravity CLI（`agy acp`）**：启动即预热、常驻保活，支持对话中途**实时插话引导（Mid-turn Steering）**、自动同步插件（含外部 MCP 声明）与受限 CLI 权限、`/usage` 配额查询。
  - **DeepSeek Harness（`dsh --profile acp`）**：自动通过标准 `mcpServers` 挂载本地与外部 MCP 并自动审批工具权限、未设 `DEEPSEEK_API_KEY` 时自动优先切换已登录的 `deepseek-account` 模型、通过 `--patch` 注入人设（并支持 `dsh_patch` 附加自定义 Cordis 补丁）、`/usage` 查看上下文占用。
  - **OpenAI Codex CLI（`codex app-server --listen stdio://`）**：自动探测桌面端 / Microsoft Store / npm / PATH 原生安装并复用本机登录与订阅额度；保留 `~/.codex/config.toml` 原有配置，仅通过 `-c mcp_servers.*` 动态挂载 MCP；原生支持 `turn/steer` 插话、`turn/interrupt` 中断、`thread/compact/start` 压缩、`/usage` 查看订阅主/次窗口余量与 `developerInstructions` 注入。
- **人设隔离与共享公共提示词**：支持 `/model` 秒切模型、`/effort` 调整推理深度，按模型家族自动切换人设提示词（[personas/gemini.md](personas/gemini.md)、[personas/claude.md](personas/claude.md)、[personas/codex.md](personas/codex.md)、[personas/deepseek.md](personas/deepseek.md)）并跨后端、跨人设隔离会话；新增可选 **`acp_bridge.persona_common`**（如 [personas/common.md](personas/common.md)），作为所有激活人设共用的公共对话规则，仅在会话初始化/恢复或 DSH 启动 `--patch` 时一次性注入，不每轮重复拼接。
- **稳定性与自维护**：支持趁热缓存自动上下文压缩（`/autocompact`）、进度感知超时取消与强杀清理、无黑框后台启动与 `mochipaw_worker_stderr.log` 捕获、Windows Job Object 子进程树追踪与宿主环境变量清理；支持 `/version`（`/update check`）检查 MochiPaw 与三端 CLI 更新，管理员可发 `/update agy|dsh|codex|cli` 无重启升级外部 CLI。

### 3. 🏠 宿主机共享群聊协作（`mochipaw room`）

当你想把 AGY、Codex、DSH 多个独立 QQ 机器人拉进同一个 QQ 群协作或聊天时，可启用宿主机共享房间（默认关闭，保持 `1 config = 1 进程`）：

- **宿主机唯一真相源**：由 `mochipaw room` 启动本地 HTTP Hub（默认 `127.0.0.1:8770`，支持 Bearer Token 鉴权，客户端固定 `trust_env=False` 绕过系统代理），以 `data/rooms/<room_id>.jsonl` 追加落盘；不同 `app_id` 的隔离 `group_openid` 通过 `room.group_bindings` 映射到同一逻辑 `room_id`，QQ 群仅作为多位 Bot 用各自真头像呈现的展示界面。
- **跨 Bot 软去重与增量上下文**：4 秒内同一条群消息（含附件文件名与大小指纹）自动合并并收齐各 Bot 的被动 `msg_id` 票据；每位成员按自身 `last_seen_seq` 仅拉取增量公开动态（默认 `12 KiB` UTF-8 公平截断）。
- **两段式随机调度与主控优先**：
  - 显式 `@` 仅定向路由给被点名的在线成员。
  - 公开群聊消息采用两段式抽签：现任 `lead` 始终参战且经主控优先释放门最先上墙；其余成员按 `member_reply_probability`（默认 `0.5`）独立抽签决定是否唤醒，中签成员再经随机排队算法拆分为并行直发与依次接力，非 `lead` 保留 `[[SKIP]]` 静默跳过权。
- **控制阀与票据投影**：仅 `lead` 可在正文使用 `@「名字」` 触发协作分派（默认 3 轮暂停，发 `/continue` 每次 +2 轮，硬上限 12 轮；代码与链接中的 `@` 不生效）；遇需拍板的取舍可输出 `[[NEED_USER_DECISION]]` 暂停。持有有效 `msg_id` 的成员直发 QQ 群；缺票成员按 `relay_mode` 走 `summary`（主控汇总，默认）/ `relay`（持票主控带前缀代发）/ `off`（仅归档）。
- **`lead` 主控选举（静默定时 + 现场直播）**：
  - **定时静默选举**（`election_enabled` / `election_interval_hours` / `election_allow_self_vote`）：到期在宿主机闭门串行拉票 → 并行投票（支持平票抽签），零 QQ 主动消息；当选/连任 `lead` 在你下次发言时自动发表就职感言（状态持久化），随时可发 `/room tail` 围观完整记录。
  - **手动现场直播（`/room elect`）**：各 Bot 自动存入该条指令的被动 `msg_id` 票据，用各自真头像现场发 `🎤【竞选发言】`、`🗳️【投票】`、`👑【选举结果】`，并在计票回执后由当选者立刻补发 `🎉【就职感言】` / `🎉【连任感言】`（若当选者仅剩 1 次额度则自动由余票同伴代宣读结果；失败或被插话打断自动兜底到下一条消息）。也支持 `/room elect silent` 静默开选与 `/room lead <名字>` 管理员任命。

### 4. 🛠️ 通用插件与独立游戏执行器（`mochipaw game` / 内置《明日方舟》插件）

- **单实例共享游戏执行器（`mochipaw game` / `game_hub`）**：可将所有游戏插件、模拟器/PC 通用设备层（`HostDevicePlugin`）与资源锁 `TaskManager` 独立成单实例本地 MCP 服务（默认 `127.0.0.1:8780/mcp`），供多只 Bot（AGY / Codex / DSH）统一挂载共享；通过 `X-MochiPaw-Caller` 身份头与 `/v1/events/poll` 长轮询精准路由后台任务完成后的反向唤醒，支持按资源锁（`device:mumu:0`、`desktop:foreground`、`global`）隔离模拟器与 PC 原生游戏并发，并提供 `ExternalProcessRunner` 统一托管外部 CLI/EXE（实时日志进度追踪 + 无进展卡死检测 + 进程树急停），重启/热更 Bot 不打断运行中的挂机任务。
- **通用插件契约与外挂 MCP**：底层通过 `MochiPlugin`（[plugin.py](src/mochipaw/core/plugin.py)）+ `ToolRegistry` + 资源锁 `TaskManager` 解耦，支持在 `plugins.modules` 加载自定义插件，或通过 `plugins.disabled: ["arknights"]` / `arknights.enabled: false` 与 `acp_bridge.mcp_enabled: false` 切换为纯通用 Agent 底座；同时支持通过 **`acp_bridge.external_mcp_servers`**（别名 `mcp_servers`）挂载任意外部 HTTP / stdio MCP Server。
- **标准 MCP 传输**：内置 Server 同时提供 `stdio` 与 `Streamable HTTP`（`http://127.0.0.1:8765/mcp` / `http://127.0.0.1:8780/mcp`），也可直接接入 Claude Code、Codex、Cursor 等任意 MCP 客户端。
- **通用模拟器与 OCR-first 轻量化视觉操控**：
  - `emulator_control` 一步巡检并启停 MuMu 12 / ADB / 前台应用 / `MAA.exe` 占用与 Windows 计划任务倒计时。
  - `screen_capture` 与 `screen_act` 默认**只返回紧凑的 Windows 原生 WinRT OCR 文字与 `0~1000` 中心坐标**，仅在需要核验图标/弹窗/星级时显式 `include_image=True`。
- **《明日方舟》自动化插件（当前内置，可选）**：
  - **日常与抄作业双轨解耦**：`arknights_run_daily` 原生异步拉起本机 `MAA.exe` 复用完整周计划、备选关卡、`OperProgress` 养成与 `ExitEmulator, ExitSelf` 设置，退出后增量解析 `debug/gui.log` 汇报；`arknights_copilot` 在独立隔离 Worker 子进程中运行 `MaaCore.dll` 抄 PRTS 作业（自动补载 `cache/resource`、帧间稳定抓拍结算图），跑完即刻释放句柄，支持**不停服在线更新 MAA**（`arknights_maa_update`）。
  - **干员培养规划闭环**：`arknights_training_recommend` 结合森空岛实时 Box（支持 `cred,token` 与 `skland_hg_token` OAuth 自动续期）与 PRTS 作业站（默认萨拉托加 `7661`）计算边际解锁收益；`arknights_farming_plan` 结合国服解包表（`Kengxxiao/ArknightsGameData`）5 段算料、森空岛 `/api/v1/game/cultivate/player` 实时仓库（自动识别双芯片合成）与企鹅物流全局 LP 求解（含离线兜底），并支持通过 `arknights_maa_config` 原子写回 MAA `Fight` 与 `OperProgress`（自动 `.bak` 备份 + 回读校验）。

---

## 💬 在 QQ 里怎么玩

| 你在手机 QQ 发什么 | MochiPaw 会做什么 |
|---|---|
| *在群里直接聊天或 `@Gemini` 单独点名* | 免 `@` 消息走两段式随机调度（现任 `lead` 先回、其余成员 50% 抽签并行/依次接力、可静默 `[[SKIP]]`）；`@` 某位则仅定向唤醒对应机器人并用各自真头像回复 |
| *在群里发 `/room elect`* | 三个机器人用各自被动 `msg_id` 票据现场直播拉票发言、互相投票、公布计票结果，并由当选者立刻发表就职/连任感言（零主动消息消耗） |
| *「看看模拟器开了没，帮我打通 DS-1 到 DS-8」* | 一步巡检 MuMu 12 / ADB / `MAA.exe` / 定时任务倒计时 → OCR-first 选关 → 检索 PRTS 作业并拉起独立 `MaaCore.dll` 抄作业，结算画面稳定后抓拍并自动反向唤醒汇报 |
| *「把今天 MAA 日常跑完」* | 原生拉起本机 `MAA.exe` 复用周计划、备选关卡、`OperProgress` 与退模拟器设置，退出后增量解析 `debug/gui.log` 推送完成摘要 |
| *「下一位优先练谁？算算刷哪些图并写进 MAA」* | 直连森空岛实时 Box + 实时仓库 → PRTS 边际收益排行 → 国服解包 5 段算料直喂企鹅物流全局求解 → 经确认后写回 `Fight` 与 MAA「干员养成」 |
| *「刚推了新代码 / 切换模型」* | `/model` 秒切模型与人设并独立保留记忆；白名单管理员发送 `/update` 自动 `git pull --ff-only`、按需同步插件、优雅重启并在就绪后主动发 QQ 回执 |

---

## 🗺️ 系统架构

```mermaid
flowchart LR
    QQ["QQ 客户端（私聊 C2C / 多 Bot 群聊）"] <--> QQBot["QQ 官方 Bot 网关\nMessageChannel · WebSocket · 流式 / 卡片图"]
    QQBot <--> Bridge["MochiPaw Bridge (mochipaw acp-qq × 1..N)\n守护重启 · 快捷指令 · 反向唤醒 · 人设/公共提示词"]
    Bridge <== "可选 HTTP 长轮询\n127.0.0.1:8770" ==> Room["RoomHub (mochipaw room)\nJSONL 真相源 · 去重 · 抽签调度 · 主控选举"]
    Bridge <== "ACP v1 / App Server\nAgentProvider" ==> ACP["官方 Agent CLI\nagy acp | dsh --profile acp | codex app-server"]
    ACP <== "Streamable HTTP MCP\n(mcp_enabled 可关)" ==> MCP["MochiPaw MCP Server\nMochiPlugin · ToolRegistry · TaskManager"]
    ACP <== "HTTP / stdio MCP" ==> ExtMCP["external_mcp_servers\n任意外部 MCP / 原生 MCP"]
    MCP --> Screen["ADB + WinRT OCR\nOCR-first 导航 · 稳定帧抓拍"]
    MCP --> Arknights["明日方舟内置插件（可选）\nMAA.exe · MaaCore.dll · 培养规划闭环"]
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
> 除主力 `acp-qq` 桥接外，MochiPaw 同时提供标准 MCP Server（`mochipaw mcp --transport stdio|http`），可直接接入 Claude Code、Codex、Cursor 等任意 MCP 客户端。

---

## 🛠️ 内置 MCP 工具

> [!TIP]
> 启用内置《明日方舟》插件独立运行 `mochipaw mcp` 时暴露 **14 个工具**；通过 `mochipaw acp-qq` 且 `mcp_enabled: true` 启动时会额外自动注册 `qq_send_image` 与 `qq_send_file`，共 **16 个工具**。

| 分类 | 工具名 | 核心能力 |
|---|---|---|
| **模拟器与系统调度** | `emulator_control` | `status`（一步获取 MuMu 12 / ADB / 前台应用 / `MAA.exe` 占用 + 本机时间与定时任务倒计时）、`start`（幂等拉起）、`stop` |
| **OCR-first 操控** | `screen_capture` | 默认返回紧凑 WinRT OCR `{text, x, y}` 与 `saved_path`；支持 `include_image=True` 按需看图、`send_to_qq=True` 直推 QQ |
| **OCR-first 操控** | `screen_act` | 统一操控屏幕：`tap_text`（按 OCR 按钮文字点击，优先）、`tap`（`0~1000` 坐标）、`swipe`、`key`（`BACK`/`HOME`/`ENTER`） |
| **PRTS 抄作业** | `arknights_copilot` | 三合一 `search`（同名活动消歧 / 突袭筛选）/ `download` / `run`（独立 `MaaCore.dll` 子进程 + 稳定结算帧抓拍） |
| **原生 MAA 日常** | `arknights_run_daily` | 原生拉起本机 `MAA.exe` 执行日常任务链，退出后增量解析 `debug/gui.log` 回调汇报，带 45 分钟超时与进程树清理 |
| **MAA 配置运维** | `arknights_maa_config` | `get` 读取队列、`Fight` 关卡与 `OperProgress` 有序培养计划；`update` 原子改开关、写 `Fight`、增删改/调序 `OperProgress` 或一键同步培养清单 |
| **MAA 诊断与更新** | `arknights_read_logs` | 读取并诊断 `debug/gui.log` 与 `debug/asst.log`，支持只看报错、关键词过滤与自动过滤无害 Toast 警告 |
| **MAA 诊断与更新** | `arknights_maa_update` | `check` 比对远程活动与版本；`update` 自动在线热更资源或本体并重载 PRTS 缓存 |
| **后台任务管理** | `task_manage` | 统一管理后台异步任务：`status`、`stop`（含终止 `MAA.exe` 进程树）、`wait`（交互式同步等待与结算 OCR） |
| **培养推荐** | `arknights_training_recommend` | 拉取森空岛实时 Box × PRTS 作业站计算边际解锁收益，输出已有干员培养优先级与未拥有高频榜 |
| **算料与刷图规划** | `arknights_farming_plan` | 实时仓库（`/api/v1/game/cultivate/player`）+ 5 段精确算料 + 企鹅物流全局求解（含离线兜底与双芯片合成识别） |
| **实时练度查询** | `arknights_get_operator_status` | 单查或批量查询森空岛实时干员练度（含三形态阿米娅与模组等级），留空返回账号 Box 总览 |
| **培养队列管理** | `arknights_plan_manage` | 持久化维护本地培养清单 `data/arknights_plans.json`（`list` / `add` / `update` / `remove` / `reorder` / `clear`） |
| **解包缓存维护** | `arknights_update_gamedata` | 刷新 `Kengxxiao/ArknightsGameData` 国服精简缓存，可选同步刷新 PRTS 快照与企鹅物流掉落矩阵 |
| **QQ 推图专属** | `qq_send_image` | 仅 `acp-qq` 模式自动注册，将本机截图直接发送给当前对话的 QQ 用户或群聊 |
| **QQ 发文件专属** | `qq_send_file` | 仅 `acp-qq` 模式自动注册，将 PDF / Markdown / ZIP 等文件以 QQ 文件卡片发出（大文件分片上传、目录白名单与敏感文件拦截） |

---

## ⌨️ QQ 快捷指令

以下指令在桥接层秒级响应，**不消耗 AI 模型配额**且不会写入 CLI 群聊增量上下文。

> [!NOTE]
> 在多 Bot **共享群聊**中，只有 **`/room`、`/stop`、`/continue`（`/继续`）** 为免 `@` 共享指令；其余单机指令（如 `/status`、`/model`、`/new`）在群内需要 **`@对应机器人`** 才会执行，避免一条指令误触全员。管理员权限在私聊校验 `allowed_openids`，在群聊校验 `allowed_group_admin_openids`（两个命名空间独立）。

| 指令 | 说明 |
|---|---|
| `/room status` | 查看共享房间当前 `lead`、在线成员、`last_seen_seq`、活跃轮次、分派轮数与选举状态 |
| `/room tail [条数]` | 查看房间最近记录（默认 15 条，上限 50 条；含 `🎤` 拉票、`🗳️` 投票、`🎉` 感言、`👑` 主控变更） |
| `/room elect [silent\|force]` | 管理员手动发起主控选举；群内默认现场直播并立即发表感言，加 `silent` 改为后台静默，加 `force` 可中断当前轮次 |
| `/room lead <名字或ID>` | 管理员直接任命现任主控 `lead`（支持别名与 ID） |
| `/continue`（`/继续`） | 达到自动分派轮数上限暂停后，为当前轮次续增 2 轮（受硬上限 12 轮保护） |
| `/backend [agy\|dsh\|codex\|default]` | 查看或热切换 Agent 后端（`AGY` ↔ `DSH` ↔ `Codex`，不重启 QQ/MCP，各方会话与模型独立保留） |
| `/model [序号\|关键词\|default]` | 查看后端可用模型列表，或热切换模型（跨模型家族自动切换人设与独立会话） |
| `/effort [选项\|default]` | 调整推理深度（AGY：`low / medium / high / xhigh / max`；DSH：`off / low / high / max`；Codex：按模型支持如 `low / medium / high / xhigh`） |
| `/stream [on\|off]` | 开关 QQ 官方 C2C 原生打字机流式回复 |
| `/md [auto\|native\|image\|text]` | 切换 Markdown 渲染策略 |
| `/usage` | 查询 AGY 模型配额、Codex ChatGPT 订阅主/次窗口余量，或 DSH 当前会话上下文占用 |
| `/status` | 查看当前后端、热进程状态、模型/人设与后台挂机任务 |
| `/stop` | 立即中止当前后台 MAA 任务、正在进行的推理轮次，并清空共享房间待派发任务/进行中的选举 |
| `/compact` | 压缩当前对话上下文（完成后自动发送 QQ 回执；共享群内需显式 `@`） |
| `/autocompact [on\|off\|now]` | 查看、开关或立即执行「趁热缓存自动上下文压缩」（默认后台静默执行，可在配置中设 `acp_bridge.auto_compact_notify: true` 开启完成提示） |
| `/new`（`/reset` / `新对话`） | 开启全新对话（仅清除当前会话与人设下的上下文记忆） |
| `/restart [force]` | 优雅自重启 MochiPaw 服务（**仅管理员**，运行中任务默认受保护） |
| `/version [agy\|dsh\|codex\|cli]` | 检查 MochiPaw 与 AGY / DSH / Codex 当前版本及上游可用更新（同 `/update check`） |
| `/update [check\|agy\|dsh\|codex\|cli\|force]` | 无参数拉取 MochiPaw 更新并自重启；`check` 检查更新；`agy` / `dsh` / `codex` / `cli` 安全升级对应外部 CLI（**仅管理员**） |
| `/help` | 查看完整帮助说明 |

---

## 🚀 快速部署

### 1. 环境准备（Windows · Python 3.11+）

确保宿主机已安装以下运行环境之一：
- **Antigravity CLI (`agy`)**：安装官方 `agy` 并完成登录（[scripts/agy_login.bat](scripts/agy_login.bat) 可带系统代理拉起）；或
- **DeepSeek Harness (`dsh`)**：安装官方 `npm i -g @deepseek-ai/dsh` 并完成登录配置；或
- **OpenAI Codex CLI (`codex`)**：安装 Codex 桌面端 / Microsoft Store (`OpenAI.Codex`) / `npm i -g @openai/codex` 并完成登录（`codex login`）。

克隆仓库并创建标准虚拟环境（推荐使用标准 `python -m venv`，避免 Windows OpenSSH S4U 令牌下的 junction 兼容性问题）：

```powershell
git clone https://github.com/ReElaine/MochiPaw.git D:\MochiPaw
cd D:\MochiPaw
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

### 2. 配置 `config.yaml`

```powershell
Copy-Item config.example.yaml config.yaml
Copy-Item .env.example .env
```

按本机实际路径编辑 `config.yaml`（参考 [config.example.yaml](config.example.yaml)，支持 `${ENV_NAME}` 从 `.env` 注入密钥）：
- **QQ 官方 Bot**：填写 `qq_official.app_id`、`client_secret` 与管理员 `allowed_openids`。
- **Agent 后端与人设**：在 `acp_bridge` 选择 `"agy"`、`"dsh"` 或 `"codex"`，按需配置 `persona_common` 与 `personas`。
- **可选：纯通用模式或《明日方舟》插件**：需要方舟自动化时填写 `emulator` 与 `arknights.maa_dir` / `skland_hg_token`；只需纯通用助手时设置 `arknights.enabled: false`（或 `plugins.disabled: ["arknights"]`），并可在 `acp_bridge.external_mcp_servers` 挂载任意外部 MCP Server。

```yaml
acp_bridge:
  backend: "agy"            # "agy" | "dsh" | "codex"
  workdir: "D:\\MochiPaw\\data\\agy\\workspace"
  persona_common: "D:\\MochiPaw\\personas\\common.md"

arknights:
  enabled: true
  skland_hg_token: "${SKLAND_HG_TOKEN:-}"  # 推荐：鹰角通行证登录凭证（可自动续期）
  skland_channel: "auto"                   # 自动匹配 emulator.arknights_package 的官服 / B 服
```

### 3. 自检与启动

```powershell
# 环境与内置工具自检（无模拟器环境可加 --mock）
.\.venv\Scripts\python.exe -m mochipaw check -c config.yaml

# 若使用 agy 后端，同步安装 AGY 插件与 CLI 权限（非 agy 后端自动跳过）
.\.venv\Scripts\python.exe -m mochipaw install-agy-plugin -c config.yaml --only-when-agy

# 启动常驻服务（无黑框后台运行推荐；需要终端调试可运行 scripts\start_mochipaw_qq.bat）
wscript.exe //nologo scripts\start_mochipaw_qq_bg.vbs
```

<details>
<summary>🏠 多 Bot 同群共享房间部署（<code>mochipaw room</code>）</summary>

保持 `1 config = 1 进程`，建议把额外配置文件统一放在 `data\configs\`（自动被 `.gitignore` 忽略），先起一个 `mochipaw room` Hub，再分别启动各个 Bot：

```powershell
# 1. 启动共享房间 HTTP Hub（默认监听 127.0.0.1:8770，持久化至 data\rooms\main.jsonl）
.\.venv\Scripts\pythonw.exe -m mochipaw room -c data\configs\config_room.yaml

# 2. 分别无窗启动各机器人（支持向脚本传入自定义配置路径）
wscript.exe //nologo scripts\start_mochipaw_qq_bg.vbs "config.yaml"
wscript.exe //nologo scripts\start_mochipaw_qq_bg.vbs "data\configs\config_codex.yaml"
wscript.exe //nologo scripts\start_mochipaw_qq_bg.vbs "data\configs\config_dsh.yaml"
```

**多实例隔离要点（重要）**：
1. **`runtime.data_dir` 必须各自独立**（如 `data\agy`、`data\codex`、`data\dsh`），避免共享 `managed_pids.json` 导致重启时误杀其他机器人的子进程。
2. **`acp_bridge.workdir` 强烈建议独立于仓库根目录**（如 `data\agy\workspace`、`data\codex\workspace`、`data\dsh\workspace`，同时 `persona_common` 与 `personas.*` 使用绝对路径），防止 Codex / DSH 的 Windows 沙盒在 `D:\MochiPaw` 根目录写入持久化 `Low Mandatory Level` 标签，导致 `.venv\Scripts\pythonw.exe` 重启后被 Windows 降级为低完整性进程。
3. **关闭重复内置 MCP 与游戏插件**：非主控/纯聊天实例可设 `acp_bridge.mcp_enabled: false` 与 `arknights.enabled: false`，避免争抢 `8765` 端口或模拟器。
4. **分别绑定 `group_openid`**：QQ 官方群的 `group_openid` 与 `member_openid` 按 `app_id` 隔离，将每个 Bot 各自看到的 `group_openid` 都映射到同一个 `room.group_bindings.<openid>: "main"` 即可同房协作。

</details>

<details>
<summary>🪟 配置 Windows 登录自动静默启动（管理员 Session 1 无黑框后台任务计划）</summary>

为了确保 Keyring 凭据、MuMu 12 与原生 `MAA.exe` 权限正常，同时避免桌面弹出终端黑框及 Windows 快速编辑模式误触卡死，推荐在管理员 PowerShell 中注册无窗口交互式任务计划（运行日志自动轮转写入 `<data_dir>\logs\mochipaw.log`）：

```powershell
$action    = New-ScheduledTaskAction -Execute "wscript.exe" -Argument '//nologo "D:\MochiPaw\scripts\start_mochipaw_qq_bg.vbs"' -WorkingDirectory "D:\MochiPaw"
$trigger   = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\$env:USERNAME"
$trigger.Delay = "PT15S"
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Highest
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable
Register-ScheduledTask -TaskName "MochiPaw_AGY_QQ" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
```

多 Bot 部署时可按同样方式为 `MochiPaw_Room`（延迟 `PT12S`）及各个 Bot（分别传 `"data\configs\config_codex.yaml"`、`"data\configs\config_dsh.yaml"`）注册独立任务。

</details>

<details>
<summary>🔧 独立 MCP Server 运行模式</summary>

```powershell
# 标准 stdio MCP（适用于任意本地 IDE / CLI 客户端）
.\.venv\Scripts\python.exe -m mochipaw mcp -c config.yaml --transport stdio

# Streamable HTTP MCP（跨机或容器接入，也可直接运行 scripts\start_mcp_http.bat）
.\.venv\Scripts\python.exe -m mochipaw mcp -c config.yaml --transport http --host 127.0.0.1 --port 8765 --token YOUR_TOKEN
```

</details>

<details>
<summary>📁 项目结构一览</summary>

```text
MochiPaw/
├── assets/
│   ├── banner.png                          # 仓库展示头图
│   └── avatar.png                          # 仓库头像
├── config.example.yaml                     # 完整配置模板（支持 .env 变量注入）
├── .env.example                            # 环境变量模板
├── personas/                               # 角色与公共提示词（common.md / gemini.md / claude.md / codex.md / deepseek.md）
├── integrations/agy-plugin/mochipaw/       # AGY CLI 插件清单与明日方舟规则/Skill
├── scripts/                                # Windows 启动、后台无窗托管与登录脚本
├── src/mochipaw/
│   ├── bot/                                # MessageChannel 协议 · QQ 官方 WS / 流式 / Markdown 卡片 / 媒体校验
│   ├── bridge/                             # 通用 Agent Runner · JSON-RPC/进程基座 · QQ 指令与服务 · 自重启/CLI 更新
│   │   └── providers/                      # AgentProvider 适配器（agy.py / dsh.py / codex.py / base.py / registry.py）
│   ├── core/                               # MochiPlugin 契约与加载器 · ToolRegistry · 互斥 TaskManager
│   ├── room/                               # 宿主机共享群聊 Hub / JSONL 存储 / 长轮询客户端 / 抽签调度 / 控制阀 / 选举
│   ├── games/
│   │   ├── emulator/                       # MuMu 12 · ADB 稳定帧抓拍 · WinRT OCR · Windows 计划任务查询
│   │   └── arknights/                      # PRTS 抄作业 · MaaCore 隔离 Worker · MAA 配置/日志/更新 · 培养规划闭环
│   └── mcp/                                # 标准 stdio & Streamable HTTP MCP Server
└── tests/                                  # 21 个测试模块、119 项单元测试（Mock 全链路覆盖）
```

</details>

---

## 🛡️ 安全机制与开发测试

- **配置防冲突保护**：[maa_config.py](src/mochipaw/games/arknights/maa_config.py) 写入 `gui.new.json` 前强制检测 `MAA.exe` 是否运行，修改前生成时间戳 `.bak` 备份、保留 BOM 并原子替换后回读校验。
- **零凭证泄露**：`config.yaml`、`*.bak`、`.env` 与 `data/` 均已 `.gitignore`；敏感凭证经脱敏处理，绝不出现在日志与工具报错中。
- **权限命名空间与额度隔离**：私聊管理员校验 `allowed_openids`，群聊管理员校验 `allowed_group_admin_openids`；群聊默认关闭主动消息回退（`group_allow_active_fallback: false`）；热更新存在活跃任务或 `MAA.exe` 运行中时默认拦截防撞车。
- **进程与工作目录隔离**：Windows Job Object 统一追踪受管子进程树并剥离宿主运行时干扰变量；多 Bot 通过独立 `runtime.data_dir` 与独立 `acp_bridge.workdir` 隔离 PID 追踪与 Windows 沙盒 ACL。
- **双向附件安全**：QQ 入站附件执行扩展名与 MIME 双重白名单、文件名穿越与保留字清洗，以及元数据 / `Content-Length` / 流式分块三层大小上限拦截；出站文件受目录白名单与 `.env` / `config.yaml` / 私钥拦截保护。

运行全量单元测试（共 119 项，Mock 全链路覆盖 QQ 私聊/群聊、RoomHub 调度与选举、AGY/DSH/Codex 三后端、插件与外部 MCP、OCR、PRTS 与企鹅物流求解）：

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
