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
from mochipaw.games.arknights.maa_config import MaaConfigManager
from mochipaw.games.arknights.maa_logs import MaaLogReader
from mochipaw.games.arknights.maa_updater import MaaUpdater
from mochipaw.games.arknights.maacore import MaaCoreEngine, MaaEvent
from mochipaw.games.arknights.prts import PRTSCopilotClient
from mochipaw.games.base import GamePlugin
from mochipaw.games.emulator.adb import ADBController
from mochipaw.games.emulator.mumu import MuMuController, is_windows_process_running
from mochipaw.games.emulator.ocr import compact_ocr_payload, find_ocr_matches, run_windows_ocr
from mochipaw.games.emulator.system_info import get_system_time_and_schedule

logger = logging.getLogger(__name__)

ARKNIGHTS_SYSTEM_PROMPT = """【明日方舟（MAA + ADB + PRTS）操作指南】
1. 动手前先查状态与时间：
   - 先调用 `emulator_status` 和 `system_time_and_schedule`，确认 MuMu 12 / ADB 状态、桌面版 `MAA.exe` 未占用，以及距离下一次 Windows 定时任务「定时启动MAA」的倒计时；若临近定时触发（如不足 5 分钟），先避让日常跑完再开活动作业。
2. OCR 优先导航 + 按需看图（避免上下文被旧截图撑爆）：
   - `screen_capture`、`screen_tap`、`screen_tap_text` 默认**只返回紧凑 OCR 文字与 0~1000 中心坐标，不回传图片给 AI**；绝大多数界面跳转与按钮点击直接基于 OCR 文字坐标即可完成；
   - 凡是带有明确文字的按钮（如“开始行动”、“终端”、“确认”、“DS-1”、“跳过”），**优先直接调用 `screen_tap_text(text=...)`**；点击后默认自动回传最新 OCR 列表，无需再多调一轮 `screen_capture`；
   - **仅在确实看不清画面时**（例如纯图标无文字按钮 `×`/返回箭头、异常弹窗卡住、或需要核验战斗结算星级）才显式传 `include_image=True`（或按需对 `saved_path` 调 `read_file`）。
3. 抄作业全自动闭环流程（默认直接走抄作业，无需检查代理指挥勾选状态）：
   - 用 `arknights_search_copilot` 搜索关卡作业（支持 `DS-1`、`OS-EX-1`、`1-7` 等代号自动映射到 stage_id），挑选干员匹配、评分/浏览高的作业。
   - 执行 `arknights_run_copilot` 前，通过 OCR 确认已位于目标关卡准备界面（能看到「开始行动」与目标关卡代号）即可直接启动抄作业。
   - QQ 模式下启动 `arknights_run_copilot` 或 `arknights_run_daily` 后立刻回复用户，等待系统后台完成回调唤醒，不要调用 `task_wait` 阻塞；仅在无回调的交互式终端中才使用 `task_wait`。
4. 日常挂机与配置排查：
   - 查报错用 `arknights_read_logs(only_errors=True)`；看/改 MAA 配置开关用 `arknights_get_config` / `arknights_update_tasks`（直接改 `gui.new.json`，自动备份与原子回读校验，下次 `MAA.exe` 启动即生效）；
   - 跑日常直接调 `arknights_run_daily`，它会原生拉起本机 `MAA.exe` 执行你在 MAA 中配好的周计划、备选关卡筛选、干员培养及完成后自动退模拟器/退自身，退出后自动解析 `gui.log` 新增日志并回调汇报。
5. 发图给用户：工具返回 JSON 中的 `saved_path` / `screenshot_path` 为干净无网格原图路径，可用 `qq_send_image` 或 `screen_capture(send_to_qq=True)` 直接发给 QQ 用户（`send_to_qq=True` 默认不会把图塞进 AI 上下文）。"""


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

    @property
    def name(self) -> str:
        return "arknights"

    @property
    def description(self) -> str:
        return "明日方舟全自动操控（MuMu 12 / ADB 视觉点击 / MaaCore.dll 日常与抄作业 / MAA 自动更新 / PRTS 作业站 / 配置与日志诊断）"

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
            # --- Emulator & Screen ---
            ToolSpec(
                name="emulator_status",
                description="检查 MuMu 12 模拟器运行状态、ADB 连接状态、前台游戏包名以及桌面版 MAA.exe 是否正在占用。",
                parameters={"type": "object", "properties": {}, "required": []},
                handler=self._tool_emulator_status,
            ),
            ToolSpec(
                name="emulator_start",
                description="启动 MuMu 12 模拟器，并可选直接拉起明日方舟游戏，然后尝试等待 ADB 连接就绪。",
                parameters={
                    "type": "object",
                    "properties": {
                        "launch_game": {
                            "type": "boolean",
                            "description": "是否同时启动明日方舟客户端（默认 true）。",
                        },
                        "wait_seconds": {
                            "type": "integer",
                            "description": "启动后等待 ADB 就绪的最长秒数（默认 30）。",
                        },
                    },
                    "required": [],
                },
                handler=self._tool_emulator_start,
            ),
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
                name="screen_tap",
                description="通过 ADB 点击模拟器屏幕坐标（默认使用 0~1000 归一化坐标，已自动适配横竖屏逻辑分辨率）。默认点击后自动等待并返回最新 OCR 文字坐标（不附带图片，需看图时传 include_image=true）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "x": {"type": "number", "description": "横坐标（normalized=true 时范围 0~1000）。"},
                        "y": {"type": "number", "description": "纵坐标（normalized=true 时范围 0~1000）。"},
                        "normalized": {"type": "boolean", "description": "是否使用 0~1000 归一化坐标（默认 true）。"},
                        "wait_after_ms": {"type": "integer", "description": "点击后等待画面响应的毫秒数（默认 900）。"},
                        "capture_after": {"type": "boolean", "description": "点击等待后是否自动回传最新 OCR 文字坐标（默认 true）。"},
                        "include_image": {"type": "boolean", "description": "capture_after=true 时是否一并把截图图片回传给 AI（默认 false）。"},
                    },
                    "required": ["x", "y"],
                },
                handler=self._tool_screen_tap,
            ),
            ToolSpec(
                name="screen_tap_text",
                description="通过 OCR 按按钮文字直接精准点击（推荐优先用于所有带文字按钮，如“开始行动”“终端”“DS-1”“确认”）。内部自动截屏、OCR 定位文字中心、点击并默认回传点击后的最新 OCR 文字坐标（不回传图片以节省上下文）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "要点击的目标文字（自动忽略空格和大小写，支持子串匹配）。"},
                        "exact": {"type": "boolean", "description": "是否严格完全匹配文字（默认 false，子串匹配）。"},
                        "occurrence": {"type": "integer", "description": "有多个匹配项时点击第几个（从 1 开始，默认 1）。"},
                        "offset_x": {"type": "number", "description": "在识别中心 X 上的 0~1000 归一化偏移量（默认 0）。"},
                        "offset_y": {"type": "number", "description": "在识别中心 Y 上的 0~1000 归一化偏移量（默认 0）。"},
                        "wait_after_ms": {"type": "integer", "description": "点击后等待画面响应的毫秒数（默认 900）。"},
                        "capture_after": {"type": "boolean", "description": "点击等待后是否自动回传最新 OCR 文字坐标（默认 true）。"},
                        "include_image": {"type": "boolean", "description": "是否把截图图片回传给 AI 上下文（默认 false，仅使用并返回 OCR 坐标）。"},
                    },
                    "required": ["text"],
                },
                handler=self._tool_screen_tap_text,
            ),
            ToolSpec(
                name="screen_swipe",
                description="通过 ADB 滑动模拟器屏幕（例如拖动活动关卡地图或列表）。默认使用 0~1000 归一化坐标。",
                parameters={
                    "type": "object",
                    "properties": {
                        "x1": {"type": "number", "description": "起点横坐标。"},
                        "y1": {"type": "number", "description": "起点纵坐标。"},
                        "x2": {"type": "number", "description": "终点横坐标。"},
                        "y2": {"type": "number", "description": "终点纵坐标。"},
                        "duration_ms": {"type": "integer", "description": "滑动持续毫秒数（默认 350）。"},
                        "normalized": {"type": "boolean", "description": "是否使用 0~1000 归一化坐标（默认 true）。"},
                    },
                    "required": ["x1", "y1", "x2", "y2"],
                },
                handler=self._tool_screen_swipe,
            ),
            ToolSpec(
                name="screen_keyevent",
                description="发送 Android 系统按键，例如 BACK（返回上一页）、HOME、ENTER。",
                parameters={
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "description": "按键名称（BACK/HOME/ENTER）或数字 keycode。"},
                    },
                    "required": ["key"],
                },
                handler=self._tool_screen_keyevent,
            ),
            # --- MAA Config & Logs ---
            ToolSpec(
                name="arknights_get_config",
                description="读取 MAA 配置文件（gui.new.json）摘要，包括各任务队列的勾选状态、主要参数、连接预设和内置定时器。",
                parameters={
                    "type": "object",
                    "properties": {
                        "profile": {"type": "string", "description": "可选，指定配置方案名（留空则读取当前 Current 方案）。"},
                    },
                    "required": [],
                },
                handler=self._tool_get_config,
            ),
            ToolSpec(
                name="arknights_update_tasks",
                description="安全修改 MAA gui.new.json 中各任务的启用状态（自动备份 + 原子写入 + 回读验证）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "by_type": {
                            "type": "object",
                            "description": "按 TaskType 批量设置开关，例如 {\"Roguelike\": false, \"StartUp\": true, \"Fight\": true}。",
                            "additionalProperties": {"type": "boolean"},
                        },
                        "by_index": {
                            "type": "object",
                            "description": "按 TaskQueue 索引精确设置开关（键为字符串数字，如 {\"3\": true}）。",
                            "additionalProperties": {"type": "boolean"},
                        },
                        "profile": {"type": "string", "description": "可选，配置方案名。"},
                    },
                    "required": [],
                },
                handler=self._tool_update_tasks,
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
            # --- MAA Auto Update ---
            ToolSpec(
                name="arknights_check_maa_update",
                description="检查本机 MAA 本体版本与游戏资源（resource/version.json）是否有新版本，返回当前与远程最新活动名、更新时间及可更新项（只读，不改动文件）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "channel": {
                            "type": "string",
                            "enum": ["stable", "beta", "alpha"],
                            "description": "MAA 本体发布渠道（默认 stable）。",
                        },
                    },
                    "required": [],
                },
                handler=self._tool_check_maa_update,
            ),
            ToolSpec(
                name="arknights_update_maa",
                description="自动更新本机 MAA 游戏资源（热更新新活动/新干员/新关卡模板，不覆盖 config）或完整更新 MAA 本体。更新完成后自动重载 MAA 资源并刷新 PRTS 关卡缓存。",
                parameters={
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "enum": ["auto", "resource", "full", "binary"],
                            "description": "更新范围：auto（默认，本体有新版则更新本体+资源，否则热更新资源）、resource（仅快速热更新资源）、full/binary（完整更新本体与资源；空闲时独立 MAA Worker 已释放 DLL，可直接覆盖无需重启 agy-qq）。",
                        },
                        "channel": {
                            "type": "string",
                            "enum": ["stable", "beta", "alpha"],
                            "description": "MAA 本体发布渠道（默认 stable）。",
                        },
                        "force": {
                            "type": "boolean",
                            "description": "是否无视版本比对强制重装（默认 false）。",
                        },
                    },
                    "required": [],
                },
                handler=self._tool_update_maa,
            ),
            # --- PRTS Copilot ---
            ToolSpec(
                name="arknights_search_copilot",
                description="在 PRTS 作业站搜索指定关卡的 MAA 自动战斗作业。自动同步 PRTS 全量关卡库，支持全量关卡代号（含 EX/S/H/MO/主线/复刻/突袭，如 DS-1、OS-EX-1、OS-EX-8 突袭、H12-4、1-7）、中文关名或 stage_id；遇到不同活动重名代号（如 DS-1、TN-1）自动优先当前/最新活动并返回 other_matching_stages，也可传 activity 显式指定活动名。",
                parameters={
                    "type": "object",
                    "properties": {
                        "stage": {"type": "string", "description": "关卡代号（如 DS-1、OS-EX-1、OS-EX-8 突袭、H12-4）、中文关名或 stage_id。"},
                        "activity": {"type": "string", "description": "可选，活动名称过滤（当不同活动存在同名代号如 DS-1 时用于指定活动，如 '星星不愿入睡'）。"},
                        "limit": {"type": "integer", "description": "最多返回几条作业（默认 8）。"},
                        "order_by": {
                            "type": "string",
                            "enum": ["views", "hot", "id"],
                            "description": "排序方式（默认 views）。",
                        },
                        "operator": {"type": "string", "description": "可选，按干员名称筛选。"},
                    },
                    "required": ["stage"],
                },
                handler=self._tool_search_copilot,
            ),
            ToolSpec(
                name="arknights_download_copilot",
                description="按作业 ID 从 PRTS 作业站下载完整作业 JSON 并以 UTF-8 无 BOM 缓存到本地，返回文件路径与干员需求。",
                parameters={
                    "type": "object",
                    "properties": {
                        "copilot_id": {"type": "integer", "description": "PRTS 作业 ID，例如 73244。"},
                        "expected_stage": {"type": "string", "description": "可选，用于校验作业对应的关卡是否匹配。"},
                        "activity": {"type": "string", "description": "可选，配合 expected_stage 消歧同名活动关卡。"},
                    },
                    "required": ["copilot_id"],
                },
                handler=self._tool_download_copilot,
            ),
            # --- MAA Core Async Tasks ---
            ToolSpec(
                name="arknights_run_copilot",
                description="在后台启动 MaaCore 自动抄作业任务（不阻塞 QQ 对话），完成后自动推送结果与结算截图。调用前通过 OCR 确认游戏已进入对应关卡准备界面（可见开始行动）即可直接启动。",
                parameters={
                    "type": "object",
                    "properties": {
                        "copilot_id": {"type": "integer", "description": "PRTS 作业 ID（会自动下载或复用本地缓存）。"},
                        "stage_label": {"type": "string", "description": "关卡展示名称，例如 OS-10，用于通知汇报。"},
                        "formation": {"type": "boolean", "description": "是否让 MAA 自动编队（默认 true；教学关通常为 false）。"},
                        "formation_index": {"type": "integer", "description": "编队槽位 1~4（默认 1）。"},
                        "support_unit_usage": {
                            "type": "integer",
                            "description": "助战使用策略：0 不使用，1 按作业需要，2 强制使用（默认 1）。",
                        },
                        "loop_times": {"type": "integer", "description": "循环次数（默认 1）。"},
                        "use_sanity_potion": {"type": "boolean", "description": "是否允许吃理智药（默认 false）。"},
                    },
                    "required": ["copilot_id"],
                },
                handler=self._tool_run_copilot,
            ),
            ToolSpec(
                name="arknights_run_daily",
                description="在后台直接原生拉起本机 MAA.exe 执行日常任务链（完全复用 MAA 桌面版已配置的周计划、备选关卡筛选、干员培养及自动退模拟器/退自身设置），退出后自动解析 debug/gui.log 新增日志并通过回调汇报摘要。如需临时开关某项任务请先调用 arknights_update_tasks。",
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
            # --- Task Manager ---
            ToolSpec(
                name="task_status",
                description="查询当前正在运行和最近执行的后台游戏任务状态与进度日志。",
                parameters={"type": "object", "properties": {}, "required": []},
                handler=self._tool_task_status,
            ),
            ToolSpec(
                name="task_stop",
                description="立即停止当前运行中的后台游戏任务（中止 MaaCore 抄作业或结束原生 MAA.exe 日常进程）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "可选，指定任务 ID；留空则停止当前活动任务。"},
                    },
                    "required": [],
                },
                handler=self._tool_task_stop,
            ),
            ToolSpec(
                name="task_wait",
                description="等待指定（或当前运行中）的后台游戏任务完成或到达单次等待超时；结束或返回进度时默认保存最新游戏截图并返回路径与 OCR 文字坐标（不塞图片进 AI 上下文，需视觉核验时传 include_image=true）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "可选，任务 ID；留空则等待当前活动任务。"},
                        "timeout_seconds": {
                            "type": "integer",
                            "description": "单次最多等待秒数（默认 45，最大 180；超时不会中止后台任务，可再次调用继续等待）。",
                        },
                        "capture_screenshot": {
                            "type": "boolean",
                            "description": "返回时是否自动截取最新游戏画面并运行 OCR（默认 true，便于确认结算结果）。",
                        },
                        "include_image": {
                            "type": "boolean",
                            "description": "capture_screenshot=true 时是否把截图图片回传给 AI 上下文（默认 false，仅返回 screenshot_path 与 OCR）。",
                        },
                    },
                    "required": [],
                },
                handler=self._tool_task_wait,
            ),
            ToolSpec(
                name="system_time_and_schedule",
                description="获取挂机物理机当前精确本地时间，并只读查询指定 Windows 计划任务（默认「定时启动MAA」）的上次运行与下次触发倒计时，避免活动挂机与日常计划任务冲突。",
                parameters={
                    "type": "object",
                    "properties": {
                        "scheduled_task_name": {
                            "type": "string",
                            "description": "Windows 计划任务名（默认 '定时启动MAA'；传空字符串则只返回当前时间）。",
                        },
                    },
                    "required": [],
                },
                handler=self._tool_system_time_and_schedule,
            ),
        ]
        for spec in specs:
            registry.register(spec)

    # ---------------- Handlers ----------------

    async def _tool_emulator_status(self, _args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        mumu_info = await self.mumu.get_info()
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
            }
        )

    async def _tool_emulator_start(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        launch_game = bool(args.get("launch_game", True))
        wait_seconds = max(0, min(120, int(args.get("wait_seconds", 30))))
        pkg = self.config.emulator.arknights_package if launch_game else None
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
        res = self.maa_config.set_task_switches(
            by_type=args.get("by_type"),
            by_index=args.get("by_index"),
            profile=args.get("profile"),
        )
        return ToolResult(output=res)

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
                    "error": f"当前已有运行中的后台任务 [{active.task_id}] {active.name}，请等待结束或先调用 task_stop。"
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

    async def _tool_system_time_and_schedule(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        task_name = args.get("scheduled_task_name", "定时启动MAA")
        info = await get_system_time_and_schedule(
            scheduled_task_name=task_name if task_name else None,
            mock_mode=self.config.arknights.mock_mode,
        )
        return ToolResult(output=info)
