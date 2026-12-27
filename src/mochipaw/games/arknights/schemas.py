from __future__ import annotations

from typing import Any

from mochipaw.core.registry import ToolSpec

ARKNIGHTS_SYSTEM_PROMPT = """【明日方舟（MAA + ADB + PRTS + 干员培养）操作指南】
1. 动手前 1 步查全貌：
   - 调用 `emulator_control(action="status")` 一次即可同时拿到 MuMu 12 / ADB / 前台包名 / 桌面版 `MAA.exe` 占用状态，以及宿主机当前时间（若配置了 `arknights.scheduled_task_name` 还会附带对应 Windows 计划任务倒计时）；若临近定时触发（如不足 5 分钟），先避让日常跑完再开活动作业；模拟器未开时调 `emulator_control(action="start")`，结束可按需 `action="stop"`。
2. OCR 优先导航 + 按需看图（避免上下文被旧截图撑爆）：
   - `screen_capture` 与 `screen_act` 默认**只返回紧凑 OCR 文字与 0~1000 中心坐标，不回传图片给 AI**；绝大多数界面跳转与按钮点击直接基于 OCR 文字坐标即可完成；
   - 凡是带有明确文字的按钮（如“开始行动”、“终端”、“确认”、“DS-1”、“跳过”），**优先直接调用 `screen_act(action="tap_text", text=...)`**；无文字点选/滑动/按键分别用 `action="tap" | "swipe" | "key"`；
   - **仅在确实看不清画面时**（例如纯图标无文字按钮 `×`/返回箭头、异常弹窗卡住、或需要核验战斗结算星级）才显式传 `include_image=True`（或按需对 `saved_path` 调 `read_file`）。
3. 抄作业全自动闭环流程（默认直接走抄作业，无需检查代理指挥勾选状态）：
   - 用 `arknights_copilot(action="search", stage=...)` 搜索关卡作业（支持 `DS-1`、`OS-EX-1`、`1-7` 等代号自动映射与同名活动消歧），挑选干员匹配、评分/浏览高的作业。
   - 执行 `arknights_copilot(action="run", copilot_id=...)` 前，通过 OCR 确认已位于目标关卡准备界面（能看到「开始行动」与目标关卡代号）即可直接启动抄作业。
   - QQ 模式下启动后台抄作业或 `arknights_run_daily` 后立刻回复用户，等待系统后台完成回调唤醒，不要调用 `task_manage(action="wait")` 阻塞；仅在无回调的交互式终端中才使用 `wait`。
4. 日常挂机、配置与更新：
   - 查报错用 `arknights_read_logs(only_errors=True)`；看/改 MAA 配置开关与 `Fight` 刷图关卡用 `arknights_maa_config(action="get" | "update")`（直接改 `gui.new.json`，自动备份与原子回读校验；`get` 同时返回「干员养成」`OperProgress` 的有序培养计划，`update` 可用 `oper_progress={upsert|remove|order|sync_from_training_plan}` 增删改干员目标或调优先级）；检查/热更 MAA 本体与资源用 `arknights_maa_update(action="check" | "update")`；
   - 跑日常直接调 `arknights_run_daily`，原生拉起本机 `MAA.exe` 执行日常，退出后自动解析 `gui.log` 新增日志并回调汇报。
5. 发图给用户：工具返回 JSON 中的 `saved_path` / `screenshot_path` 为干净无网格原图路径，可用 `qq_send_image` 或 `screen_capture(send_to_qq=True)` 直接发给 QQ 用户（`send_to_qq=True` 默认不会把图塞进 AI 上下文）。
6. 干员培养规划闭环（纯确定性计算，零幻觉）：
   - 第一段拍板：`arknights_training_recommend`（拉森空岛实时 Box × PRTS 作业站默认萨拉托加 `7661` 边际收益分析），返回优先练谁与未拥有高频干员；支持用 `arknights_plan_manage` 维护长期培养清单、用 `arknights_get_operator_status` 单查练度。
   - 第二段算料刷图：`arknights_farming_plan`（森空岛实时 Box 与 `/api/v1/game/cultivate/player` 实时仓库物资 + 国服解包表 5 段增量算料，原始库存与需求直喂企鹅物流全局求解），输出加工站合成清单、刷图关卡与预计自然回体天数；也支持 `depot_overrides` 口头微调或 `import_depot_json_path` 导入外部仓库 JSON；用户确认后可用 `arknights_maa_config(action="update", fight_stages=[...])` 将优先关卡写入 MAA `Fight` 作战计划，并可用 `oper_progress={"sync_from_training_plan": true}` 把培养清单按优先级同步置顶到 MAA「干员养成」计划（MAA 严格按顺序执行，只支持精英化/技能等级/专精）；若新干员未收录，调 `arknights_update_gamedata` 刷新国服解包缓存。"""


_SHARED_DEVICE_TOOL_NAMES = frozenset({"emulator_control", "screen_capture", "screen_act", "task_manage"})


def build_arknights_tool_specs(plugin: Any, *, include_device_tools: bool = True) -> list[ToolSpec]:
    """Build Arknights MCP ToolSpec definitions bound to `plugin` handlers."""
    specs = [
        # --- Emulator & System Schedule (1 consolidated tool) ---
        ToolSpec(
            name="emulator_control",
            description="统一查询与控制 MuMu 12 模拟器：action='status'（默认只读，一次返回模拟器/ADB/前台应用/MAA.exe 占用状态，并同步返回本机精确时间与可选 Windows 计划任务倒计时）；action='start' 拉起模拟器与游戏并等 ADB 就绪；action='stop' 安全关闭模拟器。",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "start", "stop"],
                        "description": "操作类型：status（默认只读巡检+看表）、start（拉起模拟器/游戏）、stop（关闭模拟器）。",
                    },
                    "launch_game": {
                        "type": "boolean",
                        "description": "action='start' 时是否同时拉起明日方舟客户端（默认 true）。",
                    },
                    "wait_seconds": {
                        "type": "integer",
                        "description": "action='start' 时等待 ADB 就绪的最长秒数（默认 30，最大 120）。",
                    },
                    "scheduled_task_name": {
                        "type": "string",
                        "description": "action='status' 时可选查询的 Windows 计划任务名（默认使用 arknights.scheduled_task_name 配置；未配置或传空字符串则跳过）。",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "action='stop' 时是否忽略活动任务检测强制关闭模拟器（默认 false）。",
                    },
                },
                "required": [],
            },
            handler=plugin._tool_emulator_control,
        ),
        # --- Screen OCR & ADB Interaction (2 consolidated tools) ---
        ToolSpec(
            name="screen_capture",
            description="截取当前模拟器游戏画面。默认只返回紧凑的 Windows 原生 OCR 文字及 0~1000 中心坐标与本地截图路径（不向 AI 上下文塞图片以保持高速响应）；仅在需要看无文字图标、异常弹窗或星级时传 include_image=true。",
            parameters={
                "type": "object",
                "properties": {
                    "include_image": {
                        "type": "boolean",
                        "description": "是否把截图图片回传给 AI 上下文（默认 false，仅返回 OCR 文字与中心坐标；仅在纯图标按钮、异常排障或核验星级时设为 true）。",
                    },
                    "draw_grid": {
                        "type": "boolean",
                        "description": "当 include_image=true 时，是否在给 AI 查看的画面上绘制 0~1000 归一化坐标网格（默认 true）。",
                    },
                    "include_ocr": {
                        "type": "boolean",
                        "description": "是否同时运行 Windows 原生 OCR 并返回画面中所有按钮文字的 0~1000 中心坐标（默认 true）。",
                    },
                    "send_to_qq": {
                        "type": "boolean",
                        "description": "是否把干净无网格的实时截图发送给 QQ 用户（默认 false；不会顺带把图塞进 AI 上下文）。",
                    },
                },
                "required": [],
            },
            handler=plugin._tool_screen_capture,
        ),
        ToolSpec(
            name="screen_act",
            description="通过 ADB 操控模拟器屏幕（支持 4 种动作，可省略 action 按参数自动推断）：tap_text 按 OCR 按钮文字精准点击（优先推荐，如“开始行动”“终端”“DS-1”）；tap 点击 0~1000 归一化坐标；swipe 滑动（x,y → x2,y2）；key 发送系统按键（BACK/HOME/ENTER）。点击后默认返回最新 OCR 文字坐标不塞图。",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["tap_text", "tap", "swipe", "key"],
                        "description": "动作类型：tap_text（按文字点）、tap（按坐标点）、swipe（滑动）、key（系统按键）。省略时按入参自动推断。",
                    },
                    "text": {"type": "string", "description": "tap_text：要点击的目标按钮文字（忽略空格与大小写，支持子串匹配）。"},
                    "exact": {"type": "boolean", "description": "tap_text：是否严格完全匹配文字（默认 false）。"},
                    "occurrence": {"type": "integer", "description": "tap_text：有多个匹配项时点第几个（从 1 开始，默认 1）。"},
                    "offset_x": {"type": "number", "description": "tap_text：识别中心 X 的 0~1000 归一化偏移量（默认 0）。"},
                    "offset_y": {"type": "number", "description": "tap_text：识别中心 Y 的 0~1000 归一化偏移量（默认 0）。"},
                    "x": {"type": "number", "description": "tap 坐标 X 或 swipe 起点 X（normalized=true 时范围 0~1000；swipe 也兼容 x1）。"},
                    "y": {"type": "number", "description": "tap 坐标 Y 或 swipe 起点 Y（normalized=true 时范围 0~1000；swipe 也兼容 y1）。"},
                    "x1": {"type": "number", "description": "swipe 起点 X 别名（等价于 x）。"},
                    "y1": {"type": "number", "description": "swipe 起点 Y 别名（等价于 y）。"},
                    "x2": {"type": "number", "description": "swipe 终点 X。"},
                    "y2": {"type": "number", "description": "swipe 终点 Y。"},
                    "duration_ms": {"type": "integer", "description": "swipe 滑动持续毫秒数（默认 350）。"},
                    "key": {"type": "string", "description": "key：Android 按键名（BACK/HOME/ENTER）或数字 keycode。"},
                    "normalized": {"type": "boolean", "description": "tap/swipe 是否使用 0~1000 归一化坐标（默认 true）。"},
                    "wait_after_ms": {"type": "integer", "description": "tap/tap_text 点击后等待画面响应的毫秒数（默认 900）。"},
                    "capture_after": {"type": "boolean", "description": "tap/tap_text 点击后是否自动回传最新 OCR 文字坐标（默认 true）。"},
                    "include_image": {"type": "boolean", "description": "capture_after=true 时是否一并把截图图片回传给 AI（默认 false）。"},
                },
                "required": [],
            },
            handler=plugin._tool_screen_act,
        ),
        # --- PRTS Copilot & Native Daily (2 tools) ---
        ToolSpec(
            name="arknights_copilot",
            description="PRTS 作业站搜作业、下载详情与后台自动抄作业三合一：action='search' 按关卡代号（含 EX/S/H/突袭与同名活动消歧）搜索作业；action='download' 按 copilot_id 下载缓存并查看干员需求；action='run' 在后台独立进程启动 MaaCore 抄作业并在结束后稳定抓拍结算截图回调汇报。",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["search", "download", "run"],
                        "description": "操作类型：search（搜作业）、download（仅下载查详情）、run（后台抄作业）。省略时传 stage 默认 search，传 copilot_id 默认 run。",
                    },
                    "stage": {"type": "string", "description": "search：关卡代号（如 DS-1、OS-EX-8 突袭、H12-4）、中文关名或 stage_id。"},
                    "activity": {"type": "string", "description": "search/download：活动名过滤，用于同名代号消歧（如 '星星不愿入睡'）。"},
                    "limit": {"type": "integer", "description": "search：最多返回几条作业（默认 8）。"},
                    "order_by": {
                        "type": "string",
                        "enum": ["views", "hot", "id"],
                        "description": "search：排序方式（默认 views）。",
                    },
                    "operator": {"type": "string", "description": "search：可选，按干员名称筛选。"},
                    "copilot_id": {"type": "integer", "description": "download/run：PRTS 作业 ID（例如 73244）。"},
                    "expected_stage": {"type": "string", "description": "download：可选，校验作业对应关卡是否匹配。"},
                    "stage_label": {"type": "string", "description": "run：关卡展示名（如 OS-10），用于通知汇报。"},
                    "formation": {"type": "boolean", "description": "run：是否让 MAA 自动编队（默认 true；教学关常为 false）。"},
                    "formation_index": {"type": "integer", "description": "run：编队槽位 1~4（默认 1）。"},
                    "support_unit_usage": {
                        "type": "integer",
                        "description": "run：助战策略：0 不使用，1 按作业需要，2 强制使用（默认 1）。",
                    },
                    "loop_times": {"type": "integer", "description": "run：循环次数（默认 1）。"},
                    "use_sanity_potion": {"type": "boolean", "description": "run：是否允许吃理智药（默认 false）。"},
                },
                "required": [],
            },
            handler=plugin._tool_arknights_copilot,
        ),
        ToolSpec(
            name="arknights_run_daily",
            description="在后台直接原生拉起本机 MAA.exe 执行日常任务链（完全复用 MAA 桌面版已配置的周计划、备选关卡筛选、干员培养及自动退模拟器/退自身设置），退出后自动解析 debug/gui.log 新增日志并通过回调汇报摘要。如需临时开关某项任务请先调用 arknights_maa_config。",
            parameters={
                "type": "object",
                "properties": {
                    "timeout_minutes": {
                        "type": "number",
                        "description": "超时保护分钟数（默认 45，范围 0.1~180；超时会自动终止 MAA.exe 并汇报异常）。",
                    },
                },
                "required": [],
            },
            handler=plugin._tool_run_daily,
        ),
        # --- MAA Maintenance: Config / Logs / Update (3 tools) ---
        ToolSpec(
            name="arknights_maa_config",
            description="读取、安全修改或一键回滚 MAA 配置文件（gui.new.json）：action='get' 返回任务队列、Fight 关卡、干员养成（OperProgress）及近期 .bak 备份；action='update' 原子修改开关/关卡/养成计划（自动生成 .bak 备份）；action='restore' 回滚到最近一次（或指定文件名）的 .bak 备份（MAA.exe 运行中拒绝写入）。",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["get", "update", "restore"],
                        "description": "操作类型：get（默认只读摘要）、update（修改开关/关卡/养成）、restore（回滚历史 .bak 备份）。",
                    },
                    "backup_name": {
                        "type": "string",
                        "description": "restore：可选指定要回滚的 .bak 备份文件名（从 action='get' 的 recent_backups 获取；留空默认回滚最新一次备份）。",
                    },
                    "profile": {"type": "string", "description": "可选，指定配置方案名（留空用 Current 方案）。"},
                    "by_type": {
                        "type": "object",
                        "description": "update：按 TaskType 批量设置开关，如 {\"Roguelike\": false, \"Fight\": true}。",
                        "additionalProperties": {"type": "boolean"},
                    },
                    "by_index": {
                        "type": "object",
                        "description": "update：按 TaskQueue 索引精确设置开关，如 {\"3\": true}。",
                        "additionalProperties": {"type": "boolean"},
                    },
                    "fight_stages": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "update：将优先刷取的关卡列表写入 MAA Fight 任务的 StagePlan（如 [\"DS-8\", \"1-7\", \"CE-6\"]）。",
                    },
                    "fight_index": {
                        "type": "integer",
                        "description": "update：配合 fight_stages 指定要修改的 Fight 任务在 TaskQueue 中的索引（留空默认取首个启用或首个 Fight）。",
                    },
                    "oper_progress": {
                        "type": "object",
                        "description": (
                            "update：修改 MAA「干员养成」（OperProgress）的有序培养计划。MAA 严格按列表顺序执行：精英化/技能升级按序消耗材料，"
                            "且第一个未达成的专精目标会占用训练室，故调序即调优先级。语义：elite/skill_level 为 0 表示不设目标；"
                            "elite 可选 1~2，skill_level 可选 2~7，skill_mastery 为技能 1/2/3 的专精目标 [0~3, 0~3, 0~3]。"
                            "执行顺序：remove → upsert → sync_from_training_plan → order → enable。"
                        ),
                        "properties": {
                            "upsert": {
                                "type": "array",
                                "description": "新增或修改干员目标；已存在的干员只改传入的字段。如 [{\"name\": \"电弧\", \"elite\": 2, \"skill_level\": 7, \"skill_mastery\": [0, 3, 0], \"position\": 1}]。name 支持别名（如「近卫阿米娅」），role 留空自动识别。",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "role": {"type": "string", "description": "可选：Pioneer/Warrior/Tank/Sniper/Caster/Medic/Support/Special。"},
                                        "elite": {"type": "integer"},
                                        "skill_level": {"type": "integer"},
                                        "skill_mastery": {"type": "array", "items": {"type": "integer"}},
                                        "position": {"type": "integer", "description": "可选：放到第几位（1 为最前）。"},
                                        "merge": {"type": "boolean", "description": "可选：true 时各字段取新旧较高值而非覆盖。"},
                                    },
                                    "required": ["name"],
                                },
                            },
                            "remove": {"type": "array", "items": {"type": "string"}, "description": "从养成计划中删除的干员名。"},
                            "order": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "按给定顺序把这些干员移到最前面，其余保持原相对顺序（传完整列表即完整重排）。",
                            },
                            "sync_from_training_plan": {
                                "type": "boolean",
                                "description": "将 MochiPaw 培养清单（arknights_plan_manage）按优先级合并进 MAA 养成计划并置顶（已有目标取较高值，等级/模组目标 MAA 不支持会被忽略）。",
                            },
                            "enable": {"type": "boolean", "description": "可选：同时开启/关闭干员养成任务。"},
                            "task_index": {"type": "integer", "description": "可选：有多个 OperProgress 任务时指定 TaskQueue 索引。"},
                        },
                    },
                },
                "required": [],
            },
            handler=plugin._tool_maa_config,
        ),
        ToolSpec(
            name="arknights_read_logs",
            description="读取并诊断 MAA 的 debug/gui.log 和 debug/asst.log，支持只看报错或按关键词过滤。",
            parameters={
                "type": "object",
                "properties": {
                    "log_name": {
                        "type": "string",
                        "enum": ["both", "gui.log", "asst.log"],
                        "description": "读取哪个日志文件（默认 both）。",
                    },
                    "tail_lines": {"type": "integer", "description": "返回最后多少行（默认 60，最大 300）。"},
                    "only_errors": {"type": "boolean", "description": "是否只筛选错误和异常行（默认 false）。"},
                    "keyword": {"type": "string", "description": "可选，按关键词筛选日志行（如 Roguelike、2026-12-01）。"},
                },
                "required": [],
            },
            handler=plugin._tool_read_logs,
        ),
        ToolSpec(
            name="arknights_maa_update",
            description="检查或在线更新本机 MAA 本体与游戏资源：action='check' 只读比对当前与远程最新活动及版本；action='update' 自动热更游戏资源或完整更新 MAA 本体并重载缓存。",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["check", "update"],
                        "description": "操作类型：check（默认只读检查）、update（执行更新）。",
                    },
                    "target": {
                        "type": "string",
                        "enum": ["auto", "resource", "full", "binary"],
                        "description": "update：更新范围（默认 auto，本体有新版则更本体+资源，否则仅热更资源）。",
                    },
                    "channel": {
                        "type": "string",
                        "enum": ["stable", "beta", "alpha"],
                        "description": "MAA 发布渠道（默认 stable）。",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "update：是否无视版本比对强制重装（默认 false）。",
                    },
                },
                "required": [],
            },
            handler=plugin._tool_maa_update,
        ),
        # --- Background Task Management (1 consolidated tool) ---
        ToolSpec(
            name="task_manage",
            description="管理后台游戏任务（抄作业 / MAA.exe 日常）：action='status'（默认）查当前与近期任务；action='stop' 立即中止运行中任务；action='wait' 同步等待任务完成并返回最新画面 OCR（QQ 模式下一般依赖反向回调，无需 wait）。",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "stop", "wait"],
                        "description": "操作类型：status（默认查询）、stop（中止任务）、wait（同步等待）。",
                    },
                    "task_id": {"type": "string", "description": "stop/wait：可选，指定任务 ID；留空作用于当前活动任务。"},
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "wait：单次最多等待秒数（默认 45，最大 180；超时不中止任务）。",
                    },
                    "capture_screenshot": {
                        "type": "boolean",
                        "description": "wait：返回时是否自动截屏并跑 OCR（默认 true）。",
                    },
                    "include_image": {
                        "type": "boolean",
                        "description": "wait：capture_screenshot=true 时是否把截图图片回传给 AI（默认 false）。",
                    },
                },
                "required": [],
            },
            handler=plugin._tool_task_manage,
        ),
        # --- Operator Training Planner (Issue #3) ---
        ToolSpec(
            name="arknights_training_recommend",
            description="【干员培养规划·第一段】拉取森空岛实时全 Box 练度，结合 PRTS 作业站（默认萨拉托加 uploaderId=7661，支持任意作者）按边际收益算法推荐「练满后能立刻解锁最多原本不可抄作业」的干员优先级、目标练度与养成材料预览，并单列高频未拥有干员。",
            parameters={
                "type": "object",
                "properties": {
                    "uploader_id": {
                        "type": "string",
                        "description": "可选，PRTS 作业作者 ID（默认 7661 萨拉托加）。",
                    },
                    "recent_months": {
                        "type": "integer",
                        "description": "仅分析最近 N 个月的作业（默认 6；传 0 分析全部历史作业）。",
                    },
                    "require_module": {
                        "type": "boolean",
                        "description": "是否将模组计入作业达标硬判定与材料预览（默认 false）。",
                    },
                    "standard_mode": {
                        "type": "boolean",
                        "description": "是否按各星级满练标准（如 6★精二90专三3级模组）判定而非作业最低要求（默认 false）。",
                    },
                    "top_n": {
                        "type": "integer",
                        "description": "返回前多少名推荐干员（默认 12，最大 50）。",
                    },
                    "save_top_n_to_plan": {
                        "type": "integer",
                        "description": "可选，自动将前 N 名已拥有推荐干员写入本地培养清单（默认 data/services/arknights/arknights_plans.json，默认 0 不写入）。",
                    },
                    "force_refresh_box": {
                        "type": "boolean",
                        "description": "是否强制忽略短期缓存重新拉取森空岛 Box（默认 false）。",
                    },
                    "force_refresh_assignments": {
                        "type": "boolean",
                        "description": "是否强制拉取 PRTS 最新增量作业（默认 false）。",
                    },
                },
                "required": [],
            },
            handler=plugin._tool_training_recommend,
        ),
        ToolSpec(
            name="arknights_farming_plan",
            description="【干员培养规划·第二段】直连森空岛实时拉取干员练度与官方仓库物资（/api/v1/game/cultivate/player）+ 国服解包表 5 段增量算料，将原始库存与总需求直接提交企鹅物流全局求解最优加工站合成清单、刷图关卡与次数、预计总理智与自然回体天数，并给出可直接写入 MAA Fight 的关卡建议。",
            parameters={
                "type": "object",
                "properties": {
                    "targets": {
                        "type": "array",
                        "description": "可选，显式指定目标干员列表；留空则自动读取已保存的培养清单（默认 data/services/arknights/arknights_plans.json），或搭配 auto_top_n 一键串联全流程。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "operator": {"type": "string", "description": "干员名称或 char_id（如 凯尔希、维什戴尔）。"},
                                "elite": {"type": "integer", "description": "目标精英化阶段（0/1/2）。"},
                                "level": {"type": "integer", "description": "目标等级。"},
                                "main_skill_lvl": {"type": "integer", "description": "通用技能目标等级（1~7）。"},
                                "skill1": {"type": "integer", "description": "1 技能目标等级（1~10，8/9/10=专一/二/三）。"},
                                "skill2": {"type": "integer", "description": "2 技能目标等级（1~10）。"},
                                "skill3": {"type": "integer", "description": "3 技能目标等级（1~10）。"},
                                "modules": {
                                    "type": "object",
                                    "description": "目标模组等级字典，如 {\"X\": 3, \"Y\": 1}。",
                                    "additionalProperties": {"type": "integer"},
                                },
                            },
                            "required": ["operator"],
                        },
                    },
                    "auto_top_n": {
                        "type": "integer",
                        "description": "当未传 targets 且需要一键串联时，自动取作业推荐榜前 N 名已拥有干员进行刷图规划（默认 0）。",
                    },
                    "uploader_id": {"type": "string", "description": "配合 auto_top_n 使用的作业作者 ID（默认 7661）。"},
                    "recent_months": {"type": "integer", "description": "配合 auto_top_n 使用的近 N 个月作业窗口（默认 6）。"},
                    "require_module": {"type": "boolean", "description": "是否将模组材料纳入计算（默认 true）。"},
                    "depot_overrides": {
                        "type": "object",
                        "description": "可选，本次规划临时覆盖部分仓库库存（支持物品 ID 或中文名，如 {\"龙门币\": 1800000, \"固源岩\": 100}）。",
                        "additionalProperties": {"type": "integer"},
                    },
                    "import_depot_json_path": {
                        "type": "string",
                        "description": "可选，规划前先从指定本地路径导入外部仓库 JSON（如用户通过 QQ 发来的仓库导出文件）。",
                    },
                    "exp_demand": {"type": "boolean", "description": "企鹅物流求解时是否计入经验价值（默认 true）。"},
                    "gold_demand": {"type": "boolean", "description": "企鹅物流求解时是否计入龙门币价值（默认 true）。"},
                    "exclude_stages": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选，排除不想刷的关卡 stageId 列表。",
                    },
                    "force_refresh_box": {"type": "boolean", "description": "是否强制刷新森空岛练度（默认 false）。"},
                },
                "required": [],
            },
            handler=plugin._tool_farming_plan,
        ),
        ToolSpec(
            name="arknights_get_operator_status",
            description="从森空岛实时查询单个或多个干员的当前练度（精英化/等级/1~3技能与专精/模组解锁等级），或留空查看账号 Box 总览。",
            parameters={
                "type": "object",
                "properties": {
                    "operator": {"type": "string", "description": "可选，单个干员中文名或 char_id。"},
                    "operators": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选，批量查询多个干员中文名或 char_id。",
                    },
                    "force_refresh": {"type": "boolean", "description": "是否强制绕过缓存重新拉取森空岛数据（默认 false）。"},
                },
                "required": [],
            },
            handler=plugin._tool_get_operator_status,
        ),
        ToolSpec(
            name="arknights_plan_manage",
            description="管理本地干员培养队列（默认 data/services/arknights/arknights_plans.json）：查看、新增/修改目标练度、删除、调整优先级顺序或清空。",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "update", "remove", "reorder", "clear"],
                        "description": "操作类型。",
                    },
                    "operator": {"type": "string", "description": "add/update/remove 时的干员名称或 char_id。"},
                    "target": {
                        "type": "object",
                        "description": "add/update 时的目标练度对象（elite/level/main_skill_lvl/skill1/skill2/skill3/modules）。",
                    },
                    "priority": {"type": "integer", "description": "可选，插入或移动到的优先级序号（从 1 开始）。"},
                    "note": {"type": "string", "description": "可选，培养备注。"},
                    "order": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "reorder 时按优先级从高到低排列的干员列表。",
                    },
                },
                "required": ["action"],
            },
            handler=plugin._tool_plan_manage,
        ),
        ToolSpec(
            name="arknights_update_gamedata",
            description="一键刷新本地国服官方解包精简缓存（Kengxxiao/ArknightsGameData，多镜像源自动兜底），可选同时刷新 PRTS 作业快照与企鹅物流掉落矩阵缓存。",
            parameters={
                "type": "object",
                "properties": {
                    "refresh_assignments": {
                        "type": "boolean",
                        "description": "是否同时增量刷新 PRTS 作业站快照（默认 false）。",
                    },
                    "refresh_penguin": {
                        "type": "boolean",
                        "description": "是否同时刷新企鹅物流国服掉落矩阵与关卡表缓存（默认 false）。",
                    },
                    "uploader_id": {
                        "type": "string",
                        "description": "可选，配合 refresh_assignments 使用的作者 ID（默认 7661）。",
                    },
                },
                "required": [],
            },
            handler=plugin._tool_update_gamedata,
        ),
    ]
    if include_device_tools:
        return specs
    return [s for s in specs if s.name not in _SHARED_DEVICE_TOOL_NAMES]
