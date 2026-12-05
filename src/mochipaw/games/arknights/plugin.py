from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from mochipaw.config import AppConfig
from mochipaw.core.registry import ToolRegistry, ToolSpec
from mochipaw.core.task_manager import TaskManager, TaskRecord
from mochipaw.core.types import ImageAttachment, SessionContext, ToolResult
from mochipaw.games.arknights.depot import DepotCacheStore
from mochipaw.games.arknights.gamedata import ArknightsGameData
from mochipaw.games.arknights.maa_config import MaaConfigManager, normalize_oper_role
from mochipaw.games.arknights.maa_logs import MaaLogReader
from mochipaw.games.arknights.maa_updater import MaaUpdater
from mochipaw.games.arknights.maacore import MaaCoreEngine, MaaEvent
from mochipaw.games.arknights.planner import (
    PRTSAssignmentRepository,
    PenguinPlannerClient,
    TrainingPlanStore,
    analyze_training_priority,
)
from mochipaw.games.arknights.prts import PRTSCopilotClient
from mochipaw.games.arknights.skland import SklandClient
from mochipaw.games.base import GamePlugin
from mochipaw.games.emulator.adb import ADBController
from mochipaw.games.emulator.mumu import MuMuController, is_windows_process_running
from mochipaw.games.emulator.ocr import compact_ocr_payload, find_ocr_matches, run_windows_ocr
from mochipaw.games.emulator.system_info import get_system_time_and_schedule

logger = logging.getLogger(__name__)

ARKNIGHTS_SYSTEM_PROMPT = """【明日方舟（MAA + ADB + PRTS + 干员培养）操作指南】
1. 动手前 1 步查全貌：
   - 调用 `emulator_control(action="status")` 一次即可同时拿到 MuMu 12 / ADB / 前台包名 / 桌面版 `MAA.exe` 占用状态，以及挂机机当前时间与 Windows 计划任务「定时启动MAA」倒计时；若临近定时触发（如不足 5 分钟），先避让日常跑完再开活动作业；模拟器未开时调 `emulator_control(action="start")`，结束可按需 `action="stop"`。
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


class ArknightsPlugin(GamePlugin):
    """Full Arknights + MAA + PRTS + MuMu/ADB automation plugin."""

    def __init__(
        self,
        config: AppConfig,
        task_manager: TaskManager,
        adb: ADBController | None = None,
        mumu: MuMuController | None = None,
        maacore: MaaCoreEngine | None = None,
        maa_config: MaaConfigManager | None = None,
        maa_logs: MaaLogReader | None = None,
        maa_updater: MaaUpdater | None = None,
        prts: PRTSCopilotClient | None = None,
        skland: SklandClient | None = None,
        gamedata: ArknightsGameData | None = None,
        assignments: PRTSAssignmentRepository | None = None,
        plan_store: TrainingPlanStore | None = None,
        depot: DepotCacheStore | None = None,
        penguin: PenguinPlannerClient | None = None,
        maa_exe_command_override: list[str] | None = None,
    ) -> None:
        self.config = config
        self.tasks = task_manager
        self._maa_exe_command_override = list(maa_exe_command_override) if maa_exe_command_override else None
        mock = config.arknights.mock_mode

        self.adb = adb or ADBController(
            adb_path=config.emulator.adb_path,
            address=config.emulator.adb_address,
            screenshot_dir=config.runtime.screenshot_dir,
            mock_mode=mock,
        )
        self.mumu = mumu or MuMuController(
            manager_path=config.emulator.mumu_manager_path,
            main_path=config.emulator.mumu_main_path,
            index=config.emulator.mumu_index,
            mock_mode=mock,
        )
        self.maacore = maacore or MaaCoreEngine(
            maa_dir=config.arknights.maa_dir,
            adb_path=config.emulator.adb_path,
            adb_address=config.emulator.adb_address,
            connect_config=config.arknights.connect_config,
            touch_mode=config.arknights.touch_mode,
            guard_maa_gui_process=config.arknights.guard_maa_gui_process,
            mock_mode=mock,
        )
        self.maa_config = maa_config or MaaConfigManager(
            maa_dir=config.arknights.maa_dir,
            guard_maa_gui_process=config.arknights.guard_maa_gui_process and not mock,
        )
        self.maa_logs = maa_logs or MaaLogReader(maa_dir=config.arknights.maa_dir)
        self.maa_updater = maa_updater or MaaUpdater(
            maa_dir=config.arknights.maa_dir,
            update_cache_dir=Path(config.runtime.data_dir) / "maa_updates",
            mock_mode=mock,
        )
        self.prts = prts or PRTSCopilotClient(
            base_url=config.arknights.prts_base_url,
            cache_dir=config.arknights.copilot_cache_dir,
            maa_dir=config.arknights.maa_dir,
        )
        self.skland = skland or SklandClient(
            cred=config.arknights.skland_cred,
            sign_token=config.arknights.skland_sign_token,
            hg_token=config.arknights.skland_hg_token,
            uid=config.arknights.skland_uid,
            channel=config.arknights.skland_channel,
            arknights_package=config.emulator.arknights_package,
            mock_mode=mock,
        )
        self.gamedata = gamedata or ArknightsGameData(
            cache_dir=config.arknights.gamedata_dir,
            mock_mode=mock,
        )
        self.assignments = assignments or PRTSAssignmentRepository(
            cache_dir=config.arknights.gamedata_dir,
            prts_base_url=config.arknights.prts_base_url,
            default_uploader_id=config.arknights.default_uploader_id,
            mock_mode=mock,
        )
        self.plan_store = plan_store or TrainingPlanStore(
            plans_file=config.arknights.plans_file,
            gamedata=self.gamedata,
        )
        self.depot = depot or DepotCacheStore(cache_file=config.arknights.depot_cache_file)
        self.penguin = penguin or PenguinPlannerClient(
            cache_dir=config.arknights.gamedata_dir,
            planner_url=config.arknights.penguin_planner_url,
            api_base=config.arknights.penguin_api_base,
            mock_mode=mock,
        )

    @property
    def name(self) -> str:
        return "arknights"

    @property
    def description(self) -> str:
        return "明日方舟全自动操控与干员培养规划（MuMu 12 / ADB 视觉点击 / MaaCore.dll 抄作业 / 原生 MAA 日常 / 森空岛实时练度与仓库 / PRTS 边际收益 / 企鹅物流刷图规划）"

    @property
    def system_prompt_addon(self) -> str:
        return ARKNIGHTS_SYSTEM_PROMPT

    async def startup(self) -> None:
        # Apply any staged MAA binary update BEFORE MaaCore.dll is ever loaded into this process
        try:
            pending = self.maa_updater.apply_pending_full_update()
            if pending and pending.get("applied"):
                self.prts.invalidate_cache(reset_prts_levels=True)
        except Exception as exc:
            logger.warning("Applying pending MAA full update on startup failed: %s", exc)

        if self.config.arknights.auto_update_resource_on_startup and not self.config.arknights.mock_mode:
            try:
                res = await self.maa_updater.update(target="resource")
                if res.get("updated"):
                    self.prts.invalidate_cache(reset_prts_levels=True)
                    logger.info("Auto-updated MAA resource on startup: %s", res.get("after"))
            except Exception as exc:
                logger.warning("Startup MAA resource auto-update failed: %s", exc)

    async def shutdown(self) -> None:
        self.maacore.destroy()

    def register_tools(self, registry: ToolRegistry) -> None:
        specs = [
            # --- Emulator & System Schedule (1 consolidated tool) ---
            ToolSpec(
                name="emulator_control",
                description="统一查询与控制 MuMu 12 模拟器：action='status'（默认只读，一次返回模拟器/ADB/前台应用/MAA.exe 占用状态，并同步返回本机精确时间与 Windows 计划任务「定时启动MAA」倒计时）；action='start' 拉起模拟器与游戏并等 ADB 就绪；action='stop' 安全关闭模拟器。",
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
                            "description": "action='status' 时一并查询的 Windows 计划任务名（默认 '定时启动MAA'；传空字符串跳过计划任务查询）。",
                        },
                        "force": {
                            "type": "boolean",
                            "description": "action='stop' 时是否忽略活动任务检测强制关闭模拟器（默认 false）。",
                        },
                    },
                    "required": [],
                },
                handler=self._tool_emulator_control,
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
                handler=self._tool_screen_capture,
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
                handler=self._tool_screen_act,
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
                handler=self._tool_arknights_copilot,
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
                handler=self._tool_run_daily,
            ),
            # --- MAA Maintenance: Config / Logs / Update (3 tools) ---
            ToolSpec(
                name="arknights_maa_config",
                description="读取或安全修改 MAA 配置文件（gui.new.json）：action='get' 返回当前任务队列勾选状态、Fight 关卡计划、干员养成（OperProgress）有序培养计划、连接预设与定时器摘要；action='update' 原子修改任务启用开关、将推荐关卡写入 Fight StagePlan，或增删改/调序干员养成计划并可一键同步 MochiPaw 培养清单（自动 .bak 备份 + 回读验证，MAA.exe 运行中拒绝写入）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["get", "update"],
                            "description": "操作类型：get（默认只读摘要）、update（修改开关或 Fight 关卡）。省略时如传入修改参数则自动执行 update。",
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
                handler=self._tool_maa_config,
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
                handler=self._tool_read_logs,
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
                handler=self._tool_maa_update,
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
                handler=self._tool_task_manage,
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
                            "description": "可选，自动将前 N 名已拥有推荐干员写入本地培养清单 data/arknights_plans.json（默认 0 不写入）。",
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
                handler=self._tool_training_recommend,
            ),
            ToolSpec(
                name="arknights_farming_plan",
                description="【干员培养规划·第二段】直连森空岛实时拉取干员练度与官方仓库物资（/api/v1/game/cultivate/player）+ 国服解包表 5 段增量算料，将原始库存与总需求直接提交企鹅物流全局求解最优加工站合成清单、刷图关卡与次数、预计总理智与自然回体天数，并给出可直接写入 MAA Fight 的关卡建议。",
                parameters={
                    "type": "object",
                    "properties": {
                        "targets": {
                            "type": "array",
                            "description": "可选，显式指定目标干员列表；留空则自动读取已保存的培养清单 data/arknights_plans.json，或搭配 auto_top_n 一键串联全流程。",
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
                handler=self._tool_farming_plan,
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
                handler=self._tool_get_operator_status,
            ),
            ToolSpec(
                name="arknights_plan_manage",
                description="管理本地干员培养队列（data/arknights_plans.json）：查看、新增/修改目标练度、删除、调整优先级顺序或清空。",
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
                handler=self._tool_plan_manage,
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
                handler=self._tool_update_gamedata,
            ),
        ]
        for spec in specs:
            registry.register(spec)

    # ---------------- Consolidated Handlers ----------------

    async def _tool_emulator_control(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        action = str(args.get("action") or "status").strip().lower()
        if action == "status":
            return await self._tool_emulator_status(args, ctx)
        if action == "start":
            return await self._tool_emulator_start(args, ctx)
        if action == "stop":
            return await self._tool_emulator_stop(args, ctx)
        return ToolResult(output={"error": f"不支持的 emulator_control action: {action}（可选 status/start/stop）"}, is_error=True)

    async def _tool_emulator_status(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        task_name = args.get("scheduled_task_name", "定时启动MAA")
        mumu_info, sched_info = await asyncio.gather(
            self.mumu.get_info(),
            get_system_time_and_schedule(
                scheduled_task_name=task_name if task_name else None,
                mock_mode=self.config.arknights.mock_mode,
            ),
        )
        adb_connected = await self.adb.is_connected()
        fg = await self.adb.current_foreground_app() if adb_connected else "not_connected"
        resolution = await self.adb.get_resolution() if adb_connected else (0, 0)
        maa_gui_running = False if self.config.arknights.mock_mode else is_windows_process_running("MAA.exe")
        active = self.tasks.active_task()
        return ToolResult(
            output={
                "mock_mode": self.config.arknights.mock_mode,
                "mumu": mumu_info,
                "adb_address": self.adb.address,
                "adb_connected": adb_connected,
                "resolution": f"{resolution[0]}x{resolution[1]}",
                "foreground_app": fg,
                "maa_gui_exe_running": maa_gui_running,
                "active_background_task": active.to_dict() if active else None,
                "system_time": sched_info,
            }
        )

    async def _tool_emulator_start(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        launch_game = bool(args.get("launch_game", True))
        wait_seconds = max(0, min(120, int(args.get("wait_seconds", 30))))
        pkg = self.config.emulator.arknights_package if launch_game else None

        if not self.config.arknights.mock_mode:
            if await self.adb.is_connected():
                fg = await self.adb.current_foreground_app()
                if not launch_game or (pkg and pkg in fg):
                    return ToolResult(
                        output={
                            "already_running": True,
                            "adb_connected": True,
                            "foreground_app": fg,
                            "waited_seconds": 0,
                        }
                    )

        start_res = await self.mumu.start(package=pkg)

        connected = False
        waited = 0
        if self.config.arknights.mock_mode:
            connected = True
        else:
            while waited < wait_seconds:
                ok, _ = await self.adb.connect()
                if ok and await self.adb.is_connected():
                    connected = True
                    break
                await asyncio.sleep(3)
                waited += 3

        return ToolResult(
            output={
                "start_result": start_res,
                "adb_connected": connected,
                "waited_seconds": waited,
            }
        )

    async def _tool_emulator_stop(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        force = bool(args.get("force", False))
        if not force:
            active = self.tasks.active_task()
            if active is not None:
                return ToolResult(
                    output={"error": f"当前有后台任务 [{active.task_id}] {active.name} 正在运行，已拒绝关闭模拟器（如需强制请传 force=true）。"},
                    is_error=True,
                )
            if not self.config.arknights.mock_mode and is_windows_process_running("MAA.exe"):
                return ToolResult(
                    output={"error": "检测到桌面版 MAA.exe 正在运行，已拒绝关闭模拟器（如需强制请传 force=true）。"},
                    is_error=True,
                )
        stop_res = await self.mumu.stop()
        return ToolResult(output=stop_res)

    async def _tool_screen_act(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        raw_action = str(args.get("action") or "").strip().lower()
        if not raw_action:
            if args.get("text"):
                raw_action = "tap_text"
            elif args.get("key"):
                raw_action = "key"
            elif args.get("x2") is not None and args.get("y2") is not None:
                raw_action = "swipe"
            elif args.get("x") is not None and args.get("y") is not None:
                raw_action = "tap"
            else:
                return ToolResult(
                    output={"error": "请提供 action（tap_text / tap / swipe / key）及对应参数。"},
                    is_error=True,
                )

        if raw_action == "tap_text":
            if not args.get("text"):
                return ToolResult(output={"error": "action='tap_text' 必须提供 text 参数。"}, is_error=True)
            return await self._tool_screen_tap_text(args, ctx)
        if raw_action == "tap":
            if args.get("x") is None or args.get("y") is None:
                return ToolResult(output={"error": "action='tap' 必须提供 x 和 y 坐标。"}, is_error=True)
            return await self._tool_screen_tap(args, ctx)
        if raw_action == "swipe":
            sx = args.get("x1") if args.get("x1") is not None else args.get("x")
            sy = args.get("y1") if args.get("y1") is not None else args.get("y")
            if sx is None or sy is None or args.get("x2") is None or args.get("y2") is None:
                return ToolResult(output={"error": "action='swipe' 必须提供起点 (x,y 或 x1,y1) 与终点 (x2,y2)。"}, is_error=True)
            swipe_args = {**args, "x1": sx, "y1": sy}
            return await self._tool_screen_swipe(swipe_args, ctx)
        if raw_action == "key":
            if not args.get("key"):
                return ToolResult(output={"error": "action='key' 必须提供 key 参数（如 BACK/HOME/ENTER）。"}, is_error=True)
            return await self._tool_screen_keyevent(args, ctx)
        return ToolResult(output={"error": f"不支持的 screen_act action: {raw_action}"}, is_error=True)

    async def _tool_maa_config(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        raw_action = str(args.get("action") or "").strip().lower()
        if not raw_action:
            raw_action = "update" if (args.get("by_type") or args.get("by_index") or args.get("fight_stages") or args.get("oper_progress")) else "get"
        if raw_action == "get":
            return await self._tool_get_config(args, ctx)
        if raw_action == "update":
            return await self._tool_update_tasks(args, ctx)
        return ToolResult(output={"error": f"不支持的 arknights_maa_config action: {raw_action}（可选 get/update）"}, is_error=True)

    async def _tool_maa_update(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        action = str(args.get("action") or "check").strip().lower()
        if action == "check":
            return await self._tool_check_maa_update(args, ctx)
        if action == "update":
            return await self._tool_update_maa(args, ctx)
        return ToolResult(output={"error": f"不支持的 arknights_maa_update action: {action}（可选 check/update）"}, is_error=True)

    async def _tool_arknights_copilot(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        raw_action = str(args.get("action") or "").strip().lower()
        if not raw_action:
            if args.get("stage"):
                raw_action = "search"
            elif args.get("copilot_id") is not None:
                raw_action = "run"
            else:
                return ToolResult(output={"error": "请提供 action（search / download / run）及 stage 或 copilot_id。"}, is_error=True)
        if raw_action == "search":
            if not args.get("stage"):
                return ToolResult(output={"error": "action='search' 必须提供 stage 参数。"}, is_error=True)
            return await self._tool_search_copilot(args, ctx)
        if raw_action == "download":
            if args.get("copilot_id") is None:
                return ToolResult(output={"error": "action='download' 必须提供 copilot_id 参数。"}, is_error=True)
            return await self._tool_download_copilot(args, ctx)
        if raw_action == "run":
            if args.get("copilot_id") is None:
                return ToolResult(output={"error": "action='run' 必须提供 copilot_id 参数。"}, is_error=True)
            return await self._tool_run_copilot(args, ctx)
        return ToolResult(output={"error": f"不支持的 arknights_copilot action: {raw_action}"}, is_error=True)

    async def _tool_task_manage(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        action = str(args.get("action") or "status").strip().lower()
        if action == "status":
            return await self._tool_task_status(args, ctx)
        if action == "stop":
            return await self._tool_task_stop(args, ctx)
        if action == "wait":
            return await self._tool_task_wait(args, ctx)
        return ToolResult(output={"error": f"不支持的 task_manage action: {action}（可选 status/stop/wait）"}, is_error=True)

    async def _capture_with_optional_ocr(
        self,
        include_image: bool = False,
        draw_grid: bool = True,
        include_ocr: bool = True,
        send_to_qq: bool = False,
        settle_attempts: int = 4,
    ) -> tuple[dict[str, Any], list[ImageAttachment], list[ImageAttachment]]:
        cap = await self.adb.capture_settled_screen(
            max_width=self.config.llm.vision_max_width,
            jpeg_quality=self.config.llm.vision_jpeg_quality,
            draw_grid=draw_grid if include_image else False,
            save=True,
            max_attempts=settle_attempts,
            interval_s=0.6,
            render_jpeg=include_image,
        )
        llm_imgs: list[ImageAttachment] = (
            [ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="vision_capture")]
            if include_image and cap.vision_jpeg_bytes
            else []
        )
        user_imgs: list[ImageAttachment] = []
        if send_to_qq:
            if include_image and not draw_grid and cap.vision_jpeg_bytes:
                user_imgs.append(ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="qq_capture"))
            else:
                from mochipaw.games.emulator.adb import render_vision_image

                _, _, clean_jpeg = render_vision_image(
                    cap.raw_png_bytes,
                    max_width=self.config.llm.vision_max_width,
                    jpeg_quality=85,
                    draw_grid=False,
                )
                user_imgs.append(ImageAttachment(data=clean_jpeg, mime_type="image/jpeg", label="qq_capture"))

        payload: dict[str, Any] = {
            "resolution": f"{cap.width}x{cap.height}",
            "image_included": include_image,
            "saved_path": str(cap.saved_path.resolve()) if cap.saved_path else None,
        }
        if include_image:
            payload["draw_grid"] = draw_grid
        if send_to_qq:
            payload["sent_to_qq"] = True
        if include_ocr and cap.saved_path is not None:
            raw_ocr = await run_windows_ocr(
                cap.saved_path,
                mock_mode=self.config.arknights.mock_mode,
            )
            payload["ocr"] = compact_ocr_payload(raw_ocr)
        return payload, llm_imgs, user_imgs

    async def _tool_screen_capture(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        include_image = bool(args.get("include_image", False))
        draw_grid = bool(args.get("draw_grid", True))
        include_ocr = bool(args.get("include_ocr", True))
        send_to_qq = bool(args.get("send_to_qq", False))
        payload, llm_imgs, user_imgs = await self._capture_with_optional_ocr(
            include_image=include_image,
            draw_grid=draw_grid,
            include_ocr=include_ocr,
            send_to_qq=send_to_qq,
        )
        return ToolResult(output=payload, images_for_llm=llm_imgs, images_for_user=user_imgs)

    async def _tool_screen_tap(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        x = float(args["x"])
        y = float(args["y"])
        normalized = bool(args.get("normalized", True))
        wait_after_ms = max(0, min(5000, int(args.get("wait_after_ms", 900))))
        capture_after = bool(args.get("capture_after", True))
        include_image = bool(args.get("include_image", False))
        px, py = await self.adb.tap(x, y, normalized=normalized)
        if wait_after_ms > 0 and not self.config.arknights.mock_mode:
            await asyncio.sleep(wait_after_ms / 1000.0)

        w, h = self.adb._cached_resolution
        output: dict[str, Any] = {
            "tapped_pixel": [px, py],
            "resolution": f"{w}x{h}",
            "normalized_input": normalized,
        }
        llm_imgs: list[ImageAttachment] = []
        if capture_after:
            after_payload, llm_imgs, _ = await self._capture_with_optional_ocr(
                include_image=include_image,
                draw_grid=True,
                include_ocr=True,
            )
            output["after_screen"] = after_payload
        return ToolResult(output=output, images_for_llm=llm_imgs)

    async def _tool_screen_tap_text(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        query = str(args["text"]).strip()
        exact = bool(args.get("exact", False))
        occurrence = max(1, int(args.get("occurrence", 1)))
        offset_x = float(args.get("offset_x", 0.0))
        offset_y = float(args.get("offset_y", 0.0))
        wait_after_ms = max(0, min(5000, int(args.get("wait_after_ms", 900))))
        capture_after = bool(args.get("capture_after", True))
        include_image = bool(args.get("include_image", False))

        before_payload, before_imgs, _ = await self._capture_with_optional_ocr(
            include_image=include_image,
            draw_grid=True,
            include_ocr=True,
        )
        ocr_data = before_payload.get("ocr") or {}
        if not ocr_data.get("ok"):
            return ToolResult(
                output={"matched": False, "error": ocr_data.get("error", "OCR failed"), "before_screen": before_payload},
                images_for_llm=before_imgs,
                is_error=True,
            )

        items = ocr_data.get("items") or []
        matches = find_ocr_matches(items, query, exact=exact)
        if not matches:
            return ToolResult(
                output={
                    "matched": False,
                    "query": query,
                    "message": (
                        f"未在当前画面 OCR 中找到文字 '{query}'，请查看返回的 ocr.items 改用已有文字或坐标；"
                        "若目标为无文字图标再调用 screen_capture(include_image=True)。"
                    ),
                    "before_screen": before_payload,
                },
                images_for_llm=before_imgs,
                is_error=True,
            )

        pick_idx = min(len(matches) - 1, occurrence - 1)
        chosen = matches[pick_idx]
        target_x = max(0.0, min(1000.0, float(chosen["x"]) + offset_x))
        target_y = max(0.0, min(1000.0, float(chosen["y"]) + offset_y))
        px, py = await self.adb.tap(target_x, target_y, normalized=True)
        if wait_after_ms > 0 and not self.config.arknights.mock_mode:
            await asyncio.sleep(wait_after_ms / 1000.0)

        w, h = self.adb._cached_resolution
        output: dict[str, Any] = {
            "matched": True,
            "query": query,
            "matched_item": {"text": chosen.get("text", ""), "x": chosen.get("x", 0), "y": chosen.get("y", 0)},
            "match_count": len(matches),
            "tapped_norm": [round(target_x, 1), round(target_y, 1)],
            "tapped_pixel": [px, py],
            "resolution": f"{w}x{h}",
        }
        llm_imgs: list[ImageAttachment] = []
        if capture_after:
            after_payload, llm_imgs, _ = await self._capture_with_optional_ocr(
                include_image=include_image,
                draw_grid=True,
                include_ocr=True,
            )
            output["after_screen"] = after_payload
        return ToolResult(output=output, images_for_llm=llm_imgs)

    async def _tool_screen_swipe(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        p1, p2 = await self.adb.swipe(
            float(args["x1"]),
            float(args["y1"]),
            float(args["x2"]),
            float(args["y2"]),
            duration_ms=int(args.get("duration_ms", 350)),
            normalized=bool(args.get("normalized", True)),
        )
        return ToolResult(output={"from_pixel": list(p1), "to_pixel": list(p2)})

    async def _tool_screen_keyevent(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        code = await self.adb.keyevent(args["key"])
        return ToolResult(output={"keyevent_sent": code})

    async def _tool_get_config(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        summary = self.maa_config.get_summary(profile=args.get("profile"))
        return ToolResult(output=summary)

    async def _tool_update_tasks(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        by_type = args.get("by_type")
        by_index = args.get("by_index")
        fight_stages = args.get("fight_stages")
        fight_index = args.get("fight_index")
        profile = args.get("profile")
        oper_progress = args.get("oper_progress") if isinstance(args.get("oper_progress"), dict) else None

        if not by_type and not by_index and not fight_stages and not oper_progress:
            return ToolResult(
                output={"error": "请至少提供 by_type、by_index、fight_stages 或 oper_progress 中的一项参数。"},
                is_error=True,
            )

        out: dict[str, Any] = {}
        if by_type or by_index:
            sw_res = self.maa_config.set_task_switches(
                by_type=by_type,
                by_index=by_index,
                profile=profile,
            )
            out.update(sw_res)
        if fight_stages:
            st_res = self.maa_config.set_fight_stages(
                stages=[str(s) for s in fight_stages],
                fight_index=int(fight_index) if fight_index is not None else None,
                profile=profile,
            )
            if out:
                out["fight_stage_update"] = st_res
            else:
                out.update(st_res)
        if oper_progress:
            try:
                op_res = await self._apply_oper_progress(oper_progress, profile=profile)
            except (ValueError, KeyError, RuntimeError, FileNotFoundError) as exc:
                if out:
                    out["oper_progress_error"] = str(exc)
                    return ToolResult(output=out, is_error=True)
                return ToolResult(output={"error": str(exc)}, is_error=True)
            if out:
                out["oper_progress_update"] = op_res
            else:
                out.update(op_res)
        return ToolResult(output=out)

    # ---------------- MAA OperProgress (干员养成) helpers (Issue #4) ----------------

    def _resolve_oper_progress_ref(self, raw_name: str, raw_role: Any = None) -> dict[str, Any]:
        """Resolve a user-provided operator name/alias to MAA's (Name, Role, ShowRole) via CN gamedata."""
        name = str(raw_name or "").strip()
        if not name:
            raise ValueError("干员名称不能为空。")
        role = normalize_oper_role(raw_role) if raw_role else None
        op = self.gamedata.get_operator(name) if self.gamedata.operators else None
        if op is None:
            return {"name": name, "role": role, "op": None, "show_role": None}

        def _prof_role(o: dict[str, Any]) -> str | None:
            try:
                return normalize_oper_role(o.get("profession"))
            except ValueError:
                return None

        canonical = str(op.get("name") or name)
        same_name = [o for o in self.gamedata.operators.values() if str(o.get("name") or "") == canonical]
        if role is None:
            role = _prof_role(op)
        else:
            # Explicit role selects the matching form (e.g. 阿米娅 Warrior -> char_1001_amiya2)
            for o in same_name:
                if _prof_role(o) == role:
                    op = o
                    break
        return {"name": canonical, "role": role, "op": op, "show_role": len(same_name) > 1}

    def _check_oper_progress_targets(self, ref: dict[str, Any], elite: int, mastery: list[int]) -> list[str]:
        """Validate targets against gamedata (rarity / skill count). Returns soft warnings; raises on hard errors."""
        op = ref.get("op")
        if op is None:
            return [f"「{ref['name']}」未在国服解包数据中找到，已按原名写入；若 MAA 不认识该名称将导致整个干员养成任务参数校验失败。"]
        rarity = int(op.get("rarity") or 0)
        skill_count = len(op.get("skills") or [])
        if elite >= 1 and rarity <= 2:
            raise ValueError(f"{ref['name']}（{rarity}★）无法精英化。")
        if elite >= 2 and rarity <= 3:
            raise ValueError(f"{ref['name']}（{rarity}★）最高只能精英一。")
        for i, lvl in enumerate(mastery):
            if lvl > 0:
                if rarity <= 3:
                    raise ValueError(f"{ref['name']}（{rarity}★）没有技能专精。")
                if i + 1 > skill_count:
                    raise ValueError(f"{ref['name']} 只有 {skill_count} 个技能，无法设置技能 {i + 1} 的专精目标。")
        return []

    @staticmethod
    def _training_target_to_maa(target: dict[str, Any]) -> tuple[int, int, list[int]]:
        """Map a MochiPaw training target (skillN: 1~7 技能等级 / 8~10 专精) to MAA (Elite, SkillLevel, SkillMastery)."""
        elite = max(0, min(2, int(target.get("elite") or 0)))
        skills = [int(target.get(f"skill{i}") or 0) for i in (1, 2, 3)]
        mastery = [max(0, min(3, s - 7)) for s in skills]
        skill_level = int(target.get("main_skill_lvl") or 0)
        skill_level = max(skill_level, min(7, max(skills)))
        if any(mastery):
            skill_level = 7
        if skill_level < 2:
            skill_level = 0
        return elite, skill_level, mastery

    async def _apply_oper_progress(self, spec: dict[str, Any], *, profile: str | None) -> dict[str, Any]:
        try:
            await self.gamedata.ensure_loaded()
        except Exception as exc:
            logger.warning("GameData unavailable for OperProgress name resolution: %s", exc)

        warnings: list[str] = []
        upserts: list[dict[str, Any]] = []
        order_refs: list[dict[str, Any]] = []

        def _ref_dict(ref: dict[str, Any]) -> dict[str, Any] | str:
            return {"name": ref["name"], "role": ref["role"]} if ref.get("role") else ref["name"]

        for raw in spec.get("upsert") or []:
            if not isinstance(raw, dict):
                raise ValueError("oper_progress.upsert 每一项必须是对象。")
            ref = self._resolve_oper_progress_ref(raw.get("name") or "", raw.get("role"))
            mastery_raw = raw.get("skill_mastery")
            mastery_chk = [int(x or 0) for x in mastery_raw] if isinstance(mastery_raw, (list, tuple)) else [0, 0, 0]
            warnings += self._check_oper_progress_targets(ref, int(raw.get("elite") or 0), mastery_chk[:3])
            item: dict[str, Any] = {"name": ref["name"], "role": ref["role"]}
            for key in ("elite", "skill_level", "skill_mastery", "position", "merge"):
                if raw.get(key) is not None:
                    item[key] = raw[key]
            if ref.get("show_role") is not None:
                item["show_role"] = ref["show_role"]
            upserts.append(item)

        removes = [
            _ref_dict(self._resolve_oper_progress_ref(str(n)))
            for n in (spec.get("remove") or [])
            if str(n or "").strip()
        ]

        synced: list[str] = []
        if bool(spec.get("sync_from_training_plan", False)):
            saved = self.plan_store.list_plans()
            ignored_notes: set[str] = set()
            for row in saved.get("items") or []:
                target = row.get("target") if isinstance(row.get("target"), dict) else {}
                elite, skill_level, mastery = self._training_target_to_maa(target)
                ref = self._resolve_oper_progress_ref(str(row.get("char_id") or row.get("name") or ""))
                if int(target.get("level") or 0) > 0 or target.get("modules"):
                    ignored_notes.add("等级/模组")
                if elite == 0 and skill_level == 0 and not any(mastery):
                    warnings.append(f"「{ref['name']}」在培养清单中没有 MAA 可执行的精英化/技能/专精目标，已跳过。")
                    continue
                try:
                    warnings += self._check_oper_progress_targets(ref, elite, mastery)
                except ValueError as exc:
                    warnings.append(f"跳过：{exc}")
                    continue
                item = {
                    "name": ref["name"],
                    "role": ref["role"],
                    "elite": elite,
                    "skill_level": skill_level,
                    "skill_mastery": mastery,
                    "merge": True,
                }
                if ref.get("show_role") is not None:
                    item["show_role"] = ref["show_role"]
                upserts.append(item)
                order_refs.append(ref)
                synced.append(ref["name"])
            if ignored_notes:
                warnings.append("MAA 干员养成仅支持精英化 / 技能等级 / 技能专精，培养清单中的等级与模组目标已忽略。")

        for n in spec.get("order") or []:
            if str(n or "").strip():
                order_refs.append(self._resolve_oper_progress_ref(str(n)))

        enable = spec.get("enable")
        task_index = spec.get("task_index")
        res = self.maa_config.update_oper_progress(
            upserts=upserts,
            removes=removes,
            order=[_ref_dict(r) for r in order_refs],
            enable=bool(enable) if enable is not None else None,
            task_index=int(task_index) if task_index is not None else None,
            profile=profile,
        )
        if synced:
            res["synced_from_training_plan"] = synced
        if warnings:
            res["warnings"] = list(dict.fromkeys(warnings))
        return res

    async def _tool_read_logs(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        res = self.maa_logs.read_logs(
            log_name=str(args.get("log_name", "both")),
            tail_lines=int(args.get("tail_lines", 60)),
            only_errors=bool(args.get("only_errors", False)),
            keyword=args.get("keyword"),
        )
        return ToolResult(output=res)

    async def _tool_check_maa_update(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        channel = str(args.get("channel") or "stable")
        res = await self.maa_updater.check_updates(channel=channel)
        return ToolResult(output=res)

    async def _tool_update_maa(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        active = self.tasks.active_task()
        if active is not None:
            return ToolResult(
                output={
                    "error": f"当前有后台 MAA 任务正在运行（[{active.task_id}] {active.name}），请先等待结束或停止后再更新 MAA。"
                },
                is_error=True,
            )
        target = str(args.get("target") or "auto")
        channel = str(args.get("channel") or "stable")
        force = bool(args.get("force", False))

        # Release any existing MaaCore instance handle before replacing resource/binary files
        self.maacore.destroy()
        res = await self.maa_updater.update(target=target, channel=channel, force=force)
        if res.get("updated"):
            self.maacore.destroy()
            self.prts.invalidate_cache(reset_prts_levels=True)
            res["reloaded_caches"] = True
        return ToolResult(output=res)

    async def _tool_search_copilot(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        res = await self.prts.search(
            stage=str(args["stage"]),
            limit=int(args.get("limit", 8)),
            order_by=str(args.get("order_by", "views")),
            operator=args.get("operator"),
            activity=args.get("activity"),
        )
        return ToolResult(output=res)

    async def _tool_download_copilot(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        res = await self.prts.download(
            copilot_id=int(args["copilot_id"]),
            expected_stage=args.get("expected_stage"),
            activity=args.get("activity"),
        )
        return ToolResult(output=res)

    async def _tool_run_copilot(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        conflict = self.maacore.check_gui_conflict()
        if conflict:
            return ToolResult(output={"error": conflict}, is_error=True)

        copilot_id = int(args["copilot_id"])
        dl = await self.prts.download(copilot_id=copilot_id)
        stage_label = str(args.get("stage_label") or dl["stage_name"] or f"#{copilot_id}")

        params = {
            "filename": dl["file_path"],
            "formation": bool(args.get("formation", True)),
            "formation_index": int(args.get("formation_index", 1)),
            "support_unit_usage": int(args.get("support_unit_usage", 1)),
            "ignore_requirements": False,
            "use_sanity_potion": bool(args.get("use_sanity_potion", False)),
            "loop_times": max(1, int(args.get("loop_times", 1))),
        }

        async def _runner(record: TaskRecord, cancel_event: asyncio.Event) -> str:
            async def _on_evt(evt: MaaEvent) -> None:
                if evt.msg_id in (10001, 10002, 10000, 20000, 10004, 3):
                    record.add_progress(f"{evt.name}: {evt.raw[:120]}")

            summary = await self.maacore.run_tasks(
                [("Copilot", params)],
                on_event=_on_evt,
                cancel_event=cancel_event,
            )
            images: list[ImageAttachment] = []
            try:
                if summary.ok and not summary.stopped and not self.config.arknights.mock_mode:
                    # Wait past initial settlement star fly-in & drops slide-in animation (Issue #1)
                    await asyncio.sleep(2.5)
                cap = await self.adb.capture_settled_screen(
                    max_width=self.config.llm.vision_max_width,
                    jpeg_quality=80,
                    draw_grid=False,
                    save=True,
                    max_attempts=10,
                    interval_s=0.7,
                    require_stable=(summary.ok and not summary.stopped and not self.config.arknights.mock_mode),
                    stable_threshold=1.8,
                )
                images.append(ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="copilot_end"))
                if cap.saved_path is not None:
                    record.metadata["settlement_screenshot_path"] = str(cap.saved_path.resolve())
                    try:
                        ocr_res = compact_ocr_payload(
                            await run_windows_ocr(cap.saved_path, mock_mode=self.config.arknights.mock_mode)
                        )
                        if ocr_res.get("ok"):
                            record.metadata["settlement_ocr_texts"] = [
                                it["text"] for it in ocr_res.get("items") or [] if it.get("text")
                            ][:30]
                    except Exception:
                        pass
            except Exception as exc:
                logger.warning("Post-copilot screenshot failed: %s", exc)
            record.metadata["copilot_id"] = copilot_id
            record.metadata["stage_label"] = stage_label
            record.metadata["maa_ok"] = summary.ok
            if summary.errors:
                record.metadata["maa_errors"] = list(summary.errors[:3])

            if summary.stopped:
                msg = f"⏹️ 抄作业任务 [{record.task_id}] {stage_label} (#{copilot_id}) 已中止（耗时 {summary.duration_seconds:.1f}s）。"
            elif summary.ok:
                msg = f"✅ 抄作业任务 [{record.task_id}] {stage_label} (#{copilot_id}) 已结束（耗时 {summary.duration_seconds:.1f}s），请查看结算截图确认通关。"
            else:
                err_txt = "; ".join(summary.errors[:3]) or "未知错误"
                msg = f"⚠️ 抄作业任务 [{record.task_id}] {stage_label} (#{copilot_id}) 出现异常（耗时 {summary.duration_seconds:.1f}s）：{err_txt}"

            await ctx.notify(msg, images=images)
            return msg

        rec = self.tasks.start_background_task(
            name=f"抄作业 {stage_label} (#{copilot_id})",
            runner=_runner,
            ctx=ctx,
            exclusive=True,
            on_cancel_hook=self.maacore.stop_now,
        )
        return ToolResult(
            output={
                "started": True,
                "task_id": rec.task_id,
                "copilot_id": copilot_id,
                "stage": stage_label,
                "title": dl["title"],
                "file_path": dl["file_path"],
                "note": "任务已在后台运行，完成后会自动发送结果与结算截图到当前会话。",
            }
        )

    @staticmethod
    async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
        """Gracefully terminate a spawned process (e.g. MAA.exe), escalating to taskkill/kill if needed."""
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        except Exception as exc:
            logger.debug("Process terminate error for pid=%s: %s", proc.pid, exc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
            return
        except asyncio.TimeoutError:
            pass
        if os.name == "nt" and proc.pid:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/F",
                    "/T",
                    "/PID",
                    str(proc.pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=10.0)
            except Exception as exc:
                logger.debug("taskkill fallback failed for pid=%s: %s", proc.pid, exc)
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                return
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    async def _tool_run_daily(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        active = self.tasks.active_task()
        if active is not None:
            return ToolResult(
                output={
                    "error": f"当前已有运行中的后台任务 [{active.task_id}] {active.name}，请等待结束或先调用 task_manage(action='stop')。"
                },
                is_error=True,
            )

        if not self.config.arknights.mock_mode and self._maa_exe_command_override is None:
            if is_windows_process_running("MAA.exe"):
                return ToolResult(
                    output={"error": "检测到桌面版 MAA.exe 已在运行中，为避免重复拉起已拒绝本次启动。"},
                    is_error=True,
                )

        maa_dir = Path(self.config.arknights.maa_dir)
        maa_exe = maa_dir / "MAA.exe"
        if not self.config.arknights.mock_mode and self._maa_exe_command_override is None and not maa_exe.is_file():
            return ToolResult(
                output={"error": f"未找到 MAA 可执行文件: {maa_exe}，请检查 config.yaml 中的 arknights.maa_dir。"},
                is_error=True,
            )

        timeout_minutes = float(args.get("timeout_minutes", 45.0) or 45.0)
        timeout_minutes = max(0.05, min(180.0, timeout_minutes))
        timeout_seconds = timeout_minutes * 60.0

        # Optionally read enabled task names for nicer display (non-fatal if gui.new.json absent)
        enabled_preview: list[str] = []
        try:
            if self.maa_config.config_path.is_file():
                cfg_sum = self.maa_config.get_summary()
                enabled_preview = [t["name"] or t["task_type"] for t in cfg_sum.get("tasks", []) if t.get("enabled")]
        except Exception:
            pass

        proc_holder: dict[str, asyncio.subprocess.Process | None] = {"proc": None}

        def _on_cancel() -> None:
            proc = proc_holder.get("proc")
            if proc is None or proc.returncode is not None:
                return
            try:
                proc.terminate()
            except Exception:
                pass
            if os.name == "nt" and proc.pid:
                try:
                    subprocess.Popen(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    pass

        async def _runner(record: TaskRecord, cancel_event: asyncio.Event) -> str:
            t0 = time.monotonic()
            launch_dt = datetime.now()
            gui_log_path = self.maa_logs.debug_dir / "gui.log"
            start_offset = gui_log_path.stat().st_size if gui_log_path.is_file() else 0

            stopped = False
            timed_out = False
            exit_code: int | None = 0

            if self.config.arknights.mock_mode and self._maa_exe_command_override is None:
                record.add_progress("Mock 启动 MAA.exe 日常任务")
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=0.15)
                    stopped = True
                except asyncio.TimeoutError:
                    pass
                duration = time.monotonic() - t0
                log_summary = (
                    self.maa_logs.summarize_gui_run(since_dt=launch_dt, start_offset=start_offset)
                    if gui_log_path.is_file()
                    else {
                        "completed_tasks": enabled_preview or ["开始唤醒", "自动公招", "基建换班", "领取奖励"],
                        "skipped_tasks": [],
                        "selected_stages": [],
                        "errors": [],
                        "completed_cleanly": True,
                        "summary_text": "已完成: " + "、".join(enabled_preview or ["开始唤醒", "自动公招", "基建换班", "领取奖励"]),
                    }
                )
            else:
                cmd = self._maa_exe_command_override or [str(maa_exe)]
                cwd = str(maa_dir) if maa_dir.is_dir() else None
                record.add_progress(f"已启动 MAA.exe: {cmd[0]}")
                proc = await asyncio.create_subprocess_exec(*cmd, cwd=cwd)
                proc_holder["proc"] = proc
                record.metadata["maa_pid"] = proc.pid

                wait_task = asyncio.create_task(proc.wait())
                cancel_task = asyncio.create_task(cancel_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        {wait_task, cancel_task},
                        timeout=timeout_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        timed_out = True
                        record.add_progress(f"MAA.exe 运行超过 {timeout_minutes:.1f} 分钟，正在超时终止")
                        await self._terminate_process_tree(proc)
                    elif cancel_task in done and cancel_event.is_set():
                        stopped = True
                        record.add_progress("收到中止指令，正在结束 MAA.exe")
                        await self._terminate_process_tree(proc)
                    for p in pending:
                        p.cancel()
                        try:
                            await p
                        except (asyncio.CancelledError, Exception):
                            pass
                finally:
                    proc_holder["proc"] = None

                exit_code = proc.returncode
                duration = time.monotonic() - t0
                # Give MAA.exe a brief moment to flush trailing gui.log lines on exit
                await asyncio.sleep(0.3)
                log_summary = self.maa_logs.summarize_gui_run(since_dt=launch_dt, start_offset=start_offset)

            errors = list(log_summary.get("errors") or [])
            if timed_out:
                errors.insert(0, f"MAA.exe 执行超时（超过 {timeout_minutes:.1f} 分钟已自动终止）")
            elif not stopped and exit_code not in (0, None):
                errors.append(f"MAA.exe 非零退出码: {exit_code}")

            maa_ok = (not stopped) and (not timed_out) and (not errors)

            record.metadata["daily_runner"] = "maa_exe"
            record.metadata["maa_exit_code"] = exit_code
            record.metadata["maa_ok"] = maa_ok
            record.metadata["completed_tasks"] = list(log_summary.get("completed_tasks") or [])
            record.metadata["skipped_tasks"] = list(log_summary.get("skipped_tasks") or [])
            record.metadata["selected_stages"] = list(log_summary.get("selected_stages") or [])
            record.metadata["gui_log_summary"] = str(log_summary.get("summary_text") or "")
            if errors:
                record.metadata["maa_errors"] = errors[:5]

            # Note: MAA.exe typically executes ExitEmulator on completion, so only capture if ADB is still alive
            images: list[ImageAttachment] = []
            try:
                if self.config.arknights.mock_mode or await self.adb.is_connected():
                    cap = await self.adb.capture_settled_screen(
                        max_width=self.config.llm.vision_max_width,
                        jpeg_quality=80,
                        draw_grid=False,
                        save=True,
                        max_attempts=3,
                        interval_s=0.5,
                    )
                    images.append(ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="daily_end"))
                    if cap.saved_path is not None:
                        record.metadata["settlement_screenshot_path"] = str(cap.saved_path.resolve())
            except Exception:
                pass

            summary_txt = str(log_summary.get("summary_text") or "")
            if stopped:
                msg = f"⏹️ MAA.exe 日常任务 [{record.task_id}] 已中止（耗时 {duration:.1f}s）。"
                if summary_txt:
                    msg += f"\n日志摘要：{summary_txt}"
            elif timed_out:
                msg = f"⚠️ MAA.exe 日常任务 [{record.task_id}] 运行超时（>{timeout_minutes:.1f} 分钟已强制终止，耗时 {duration:.1f}s）。"
                if summary_txt:
                    msg += f"\n日志摘要：{summary_txt}"
            elif maa_ok:
                msg = f"✅ MAA.exe 日常任务 [{record.task_id}] 已完成（耗时 {duration:.1f}s）。\n{summary_txt}"
            else:
                err_txt = "; ".join(errors[:3]) or "未知错误"
                msg = f"⚠️ MAA.exe 日常任务 [{record.task_id}] 结束但含异常（耗时 {duration:.1f}s）：{err_txt}"
                if summary_txt:
                    msg += f"\n日志摘要：{summary_txt}"

            await ctx.notify(msg, images=images)
            return msg

        rec = self.tasks.start_background_task(
            name="明日方舟日常 (MAA.exe)",
            runner=_runner,
            ctx=ctx,
            exclusive=True,
            on_cancel_hook=_on_cancel,
        )
        return ToolResult(
            output={
                "started": True,
                "runner": "maa_exe",
                "task_id": rec.task_id,
                "maa_exe": str(maa_exe),
                "timeout_minutes": timeout_minutes,
                "enabled_tasks_preview": enabled_preview,
                "note": "已原生拉起 MAA.exe 在后台执行日常任务，退出后将自动解析 debug/gui.log 并回调汇报。",
            }
        )

    async def _tool_task_status(self, _args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        active = self.tasks.active_task()
        return ToolResult(
            output={
                "active_task": active.to_dict() if active else None,
                "recent_tasks": self.tasks.list_recent(limit=6),
            }
        )

    async def _tool_task_stop(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        ok, msg = await self.tasks.cancel_task(args.get("task_id"))
        return ToolResult(output={"stopped": ok, "message": msg}, is_error=not ok)

    async def _tool_task_wait(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        task_id = args.get("task_id")
        timeout_seconds = max(1, min(180, int(args.get("timeout_seconds", 45))))
        capture_screenshot = bool(args.get("capture_screenshot", True))
        include_image = bool(args.get("include_image", False))

        rec, completed = await self.tasks.wait_for_task(task_id=task_id, timeout_seconds=float(timeout_seconds))
        if rec is None:
            return ToolResult(output={"found": False, "message": "未找到对应的后台任务。"}, is_error=True)

        payload: dict[str, Any] = {
            "completed": completed,
            "task": rec.to_dict(),
        }
        images: list[ImageAttachment] = []
        if capture_screenshot:
            try:
                cap = await self.adb.capture_settled_screen(
                    max_width=self.config.llm.vision_max_width,
                    jpeg_quality=self.config.llm.vision_jpeg_quality,
                    draw_grid=False,
                    save=True,
                    max_attempts=10,
                    interval_s=0.7,
                    render_jpeg=include_image,
                )
                payload["screenshot_path"] = str(cap.saved_path.resolve()) if cap.saved_path else None
                payload["resolution"] = f"{cap.width}x{cap.height}"
                payload["image_included"] = include_image
                if cap.saved_path is not None:
                    raw_ocr = await run_windows_ocr(
                        cap.saved_path,
                        mock_mode=self.config.arknights.mock_mode,
                    )
                    payload["ocr"] = compact_ocr_payload(raw_ocr)
                if include_image and cap.vision_jpeg_bytes:
                    images.append(ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="task_wait_shot"))
            except Exception as exc:
                payload["screenshot_error"] = str(exc)

        return ToolResult(output=payload, images_for_llm=images)

    # ---------------- Operator Training Planner Handlers (Issue #3) ----------------

    async def _tool_training_recommend(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        await self.gamedata.ensure_loaded()
        uploader_id = str(args.get("uploader_id") or self.config.arknights.default_uploader_id or "7661").strip()
        recent_months_raw = args.get("recent_months", 6)
        recent_months = int(recent_months_raw) if recent_months_raw is not None else 6
        if recent_months <= 0:
            recent_months = None
        require_module = bool(args.get("require_module", False))
        standard_mode = bool(args.get("standard_mode", False))
        top_n = max(1, min(50, int(args.get("top_n", 12))))
        save_top_n = max(0, min(30, int(args.get("save_top_n_to_plan", 0))))
        force_box = bool(args.get("force_refresh_box", False))
        force_assign = bool(args.get("force_refresh_assignments", False))

        box = await self.skland.fetch_box(operator_meta=self.gamedata.operators, force_refresh=force_box)
        assign_pack = await self.assignments.get_assignments(uploader_id=uploader_id, force_refresh=force_assign)
        analysis = analyze_training_priority(
            assignments=assign_pack["assignments"],
            box=box,
            gamedata=self.gamedata,
            recent_months=recent_months,
            require_module=require_module,
            standard_mode=standard_mode,
            top_n=top_n,
        )

        saved_plan_names: list[str] = []
        if save_top_n > 0:
            for row in analysis["recommended_owned"][:save_top_n]:
                self.plan_store.add_or_update(
                    operator=row["char_id"] or row["name"],
                    target=row["target"],
                    note=f"作业推荐({assign_pack['uploader']}, score={row['score']})",
                )
                saved_plan_names.append(row["name"])

        out: dict[str, Any] = {
            "account": box.to_summary_dict(),
            "assignment_source": {
                "uploader_id": assign_pack["uploader_id"],
                "uploader": assign_pack["uploader"],
                "source": assign_pack["source"],
                "total_cached": assign_pack["total"],
                "delta_added": assign_pack.get("delta_added", 0),
            },
            "summary": analysis["summary"],
            "recommended_owned": analysis["recommended_owned"],
            "missing_high_frequency": analysis["missing_high_frequency"],
        }
        if assign_pack.get("warning"):
            out["assignment_source"]["warning"] = assign_pack["warning"]
        if saved_plan_names:
            out["saved_to_plan"] = saved_plan_names
        return ToolResult(output=out)

    async def _tool_farming_plan(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        await self.gamedata.ensure_loaded()

        import_path = str(args.get("import_depot_json_path") or "").strip()
        imported_info: dict[str, Any] | None = None
        if import_path:
            imported_info = self.depot.import_external_json(import_path, gamedata=self.gamedata)

        force_box = bool(args.get("force_refresh_box", False))
        box = await self.skland.fetch_box(operator_meta=self.gamedata.operators, force_refresh=force_box)
        box_dict = {op.char_id: op.to_dict() for op in box.operators}

        raw_targets = args.get("targets")
        auto_top_n = max(0, min(20, int(args.get("auto_top_n", 0))))
        has_explicit_targets = isinstance(raw_targets, list) and bool(raw_targets)
        # Keep auto_top_n consistent with arknights_training_recommend's default (False) unless caller overrides it;
        # explicit targets and saved_plan default to True so requested module levels are included in cost.
        default_require_module = False if (not has_explicit_targets and auto_top_n > 0) else True
        require_module = bool(args.get("require_module", default_require_module))
        target_source = "explicit"
        plan_entries: list[dict[str, Any]] = []

        if has_explicit_targets:
            plan_entries = [t for t in raw_targets if isinstance(t, dict)]
            target_source = "explicit"
        elif auto_top_n > 0:
            uploader_id = str(args.get("uploader_id") or self.config.arknights.default_uploader_id or "7661").strip()
            rm = args.get("recent_months", 6)
            recent_months = int(rm) if rm is not None and int(rm) > 0 else None
            assign_pack = await self.assignments.get_assignments(uploader_id=uploader_id)
            analysis = analyze_training_priority(
                assignments=assign_pack["assignments"],
                box=box,
                gamedata=self.gamedata,
                recent_months=recent_months,
                require_module=require_module,
                top_n=auto_top_n,
            )
            for row in analysis["recommended_owned"][:auto_top_n]:
                plan_entries.append(
                    {
                        "char_id": row["char_id"],
                        "name": row["name"],
                        "target": row["target"],
                    }
                )
            target_source = f"auto_recommend_top_{auto_top_n}"
        else:
            saved = self.plan_store.list_plans()
            plan_entries = list(saved["items"])
            target_source = "saved_plan"

        if not plan_entries:
            return ToolResult(
                output={
                    "error": "当前没有指定目标干员，且本地培养清单为空。请传入 targets、使用 auto_top_n（如 3），或先用 arknights_training_recommend / arknights_plan_manage 添加目标干员。"
                },
                is_error=True,
            )

        cost_result = self.gamedata.calculate_batch_cost(
            plan_entries,
            box_by_char_id=box_dict,
            require_module=require_module,
        )

        temp_overrides = args.get("depot_overrides") if isinstance(args.get("depot_overrides"), dict) else None
        depot_meta: dict[str, Any]
        if imported_info is not None:
            owned_items, depot_meta = self.depot.get_cached_inventory(
                temp_overrides=temp_overrides,
                gamedata=self.gamedata,
            )
        else:
            try:
                depot_snap = await self.skland.fetch_depot(
                    uid=box.uid,
                    fallback_lmd=box.lmd,
                    force_refresh=force_box,
                )
                saved_depot = self.depot.save_cache(
                    items=depot_snap.items,
                    source=depot_snap.source,
                    preserve_overrides=False,
                )
                owned_items = self.depot.merge_overrides(
                    depot_snap.items,
                    temp_overrides=temp_overrides,
                    gamedata=self.gamedata,
                )
                depot_meta = {
                    "has_cache": True,
                    "source": depot_snap.source,
                    "updated_at": saved_depot["updated_at"],
                    "item_count": len(owned_items),
                    "lmd": owned_items.get("4001"),
                    "live_skland": True,
                }
            except Exception as exc:
                logger.warning("Skland live depot fetch failed (%s); falling back to local depot cache.", exc)
                owned_items, depot_meta = self.depot.get_cached_inventory(
                    temp_overrides=temp_overrides,
                    gamedata=self.gamedata,
                )
                depot_meta["live_skland"] = False
                depot_meta["skland_depot_warning"] = f"森空岛实时仓库拉取失败，已回退本地缓存（{exc}）。"

        exclude_stages = [str(s) for s in (args.get("exclude_stages") or []) if str(s).strip()] or None
        plan_solution = await self.penguin.solve(
            required_items=cost_result["total_items"],
            owned_items=owned_items,
            total_exp_required=cost_result["total_exp"],
            gamedata=self.gamedata,
            exp_demand=bool(args.get("exp_demand", True)),
            gold_demand=bool(args.get("gold_demand", True)),
            exclude_stages=exclude_stages,
        )

        out: dict[str, Any] = {
            "account": box.to_summary_dict(),
            "target_source": target_source,
            "operators_cost": [
                {
                    "char_id": op["char_id"],
                    "name": op["name"],
                    "notes": op["notes"],
                    "lmd": op["total_lmd"],
                    "exp": op["total_exp"],
                    "item_types_needed": len(op["total_items"]),
                }
                for op in cost_result["operators"]
            ],
            "skipped_operators": cost_result["skipped"],
            "total_required_summary": {
                "total_lmd": cost_result["total_lmd"],
                "total_exp": cost_result["total_exp"],
                "top_items": cost_result["total_items_named"][:20],
            },
            "depot": depot_meta,
            "plan": plan_solution,
        }
        if imported_info is not None:
            out["depot_imported"] = imported_info
        return ToolResult(output=out)

    async def _tool_get_operator_status(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        await self.gamedata.ensure_loaded()
        force_refresh = bool(args.get("force_refresh", False))
        box = await self.skland.fetch_box(operator_meta=self.gamedata.operators, force_refresh=force_refresh)

        queries: list[str] = []
        if args.get("operator"):
            queries.append(str(args["operator"]).strip())
        if isinstance(args.get("operators"), list):
            for q in args["operators"]:
                s = str(q or "").strip()
                if s and s not in queries:
                    queries.append(s)

        if not queries:
            return ToolResult(output={"account": box.to_summary_dict()})

        by_cid = box.by_char_id()
        by_name = box.by_name()
        found: list[dict[str, Any]] = []
        not_owned: list[dict[str, Any]] = []

        for q in queries:
            cid = self.gamedata.resolve_char_id(q)
            op_state = by_cid.get(cid) if cid else None
            if op_state is None:
                op_state = by_name.get(q) or by_cid.get(q)
            if op_state is not None:
                found.append(op_state.to_dict())
            else:
                meta = self.gamedata.get_operator(cid or q)
                not_owned.append(
                    {
                        "query": q,
                        "char_id": meta["char_id"] if meta else "",
                        "name": meta["name"] if meta else q,
                        "known_in_gamedata": meta is not None,
                        "owned": False,
                    }
                )

        return ToolResult(
            output={
                "account": box.to_summary_dict(),
                "found": found,
                "not_owned": not_owned,
            }
        )

    async def _tool_plan_manage(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        await self.gamedata.ensure_loaded()
        action = str(args.get("action") or "list").strip().lower()

        if action == "list":
            return ToolResult(output=self.plan_store.list_plans())
        if action in ("add", "update"):
            op = str(args.get("operator") or "").strip()
            if not op:
                return ToolResult(output={"error": f"{action} 操作必须提供 operator 参数。"}, is_error=True)
            target = args.get("target") if isinstance(args.get("target"), dict) else {}
            prio = int(args["priority"]) if args.get("priority") is not None else None
            note = str(args.get("note") or "")
            res = self.plan_store.add_or_update(op, target, priority=prio, note=note)
            return ToolResult(output=res)
        if action == "remove":
            op = str(args.get("operator") or "").strip()
            if not op:
                return ToolResult(output={"error": "remove 操作必须提供 operator 参数。"}, is_error=True)
            return ToolResult(output=self.plan_store.remove(op))
        if action == "reorder":
            order = args.get("order")
            if not isinstance(order, list) or not order:
                return ToolResult(output={"error": "reorder 操作必须提供非空 order 干员列表。"}, is_error=True)
            return ToolResult(output=self.plan_store.reorder([str(x) for x in order]))
        if action == "clear":
            return ToolResult(output=self.plan_store.clear())
        return ToolResult(output={"error": f"不支持的 action: {action}"}, is_error=True)

    async def _tool_update_gamedata(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        meta = await self.gamedata.refresh()
        out: dict[str, Any] = {"gamedata": meta}
        if bool(args.get("refresh_assignments", False)):
            uid = str(args.get("uploader_id") or self.config.arknights.default_uploader_id or "7661").strip()
            ap = await self.assignments.get_assignments(uploader_id=uid, force_refresh=True)
            out["assignments"] = {
                "uploader_id": ap["uploader_id"],
                "uploader": ap["uploader"],
                "source": ap["source"],
                "total": ap["total"],
                "delta_added": ap.get("delta_added", 0),
            }
        if bool(args.get("refresh_penguin", False)):
            pm = await self.penguin.ensure_metadata(force_refresh=True)
            out["penguin"] = {
                "planner_item_count": len(pm.get("planner_item_ids") or []),
                "stage_count": len(pm.get("stages") or {}),
                "matrix_entries": len(pm.get("matrix") or []),
            }
        return ToolResult(output=out)
