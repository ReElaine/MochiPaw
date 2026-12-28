from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from mochipaw.config import AppConfig
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager, TaskRecord
from mochipaw.core.types import SessionContext, ToolResult
from mochipaw.games.arknights.depot import DepotCacheStore
from mochipaw.games.arknights.gamedata import ArknightsGameData
from mochipaw.games.arknights.maa_config import MaaConfigManager
from mochipaw.games.arknights.maa_logs import MaaLogReader
from mochipaw.games.arknights.maa_updater import MaaUpdater
from mochipaw.games.arknights.maacore import MaaCoreEngine
from mochipaw.games.arknights.planner import (
    PRTSAssignmentRepository,
    PenguinPlannerClient,
    TrainingPlanStore,
)
from mochipaw.games.arknights.prts import PRTSCopilotClient
from mochipaw.games.arknights.schemas import ARKNIGHTS_SYSTEM_PROMPT, build_arknights_tool_specs
from mochipaw.games.arknights.skland import SklandClient
from mochipaw.games.arknights.tools_maa import _ArknightsMaaToolsMixin
from mochipaw.games.arknights.tools_planner import _ArknightsPlannerToolsMixin
from mochipaw.games.base import GamePlugin
from mochipaw.games.emulator.adb import ADBController
from mochipaw.games.emulator.mumu import MuMuController, is_windows_process_running
from mochipaw.games.runtime.device_plugin import HostDevicePlugin

logger = logging.getLogger(__name__)

__all__ = ["ARKNIGHTS_SYSTEM_PROMPT", "ArknightsPlugin"]


class ArknightsPlugin(
    _ArknightsMaaToolsMixin,
    _ArknightsPlannerToolsMixin,
    GamePlugin,
):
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
        host_device: HostDevicePlugin | None = None,
        register_device_tools: bool = True,
    ) -> None:
        self.config = config
        self.tasks = task_manager
        self._maa_exe_command_override = list(maa_exe_command_override) if maa_exe_command_override else None
        self._register_device_tools = bool(register_device_tools)
        self.ensure_directories()
        mock = config.arknights.mock_mode

        self.adb = adb or (host_device.adb if host_device is not None else None) or ADBController(
            adb_path=config.emulator.adb_path,
            address=config.emulator.adb_address,
            screenshot_dir=config.runtime.screenshot_dir,
            mock_mode=mock,
        )
        self.mumu = mumu or (host_device.mumu if host_device is not None else None) or MuMuController(
            manager_path=config.emulator.mumu_manager_path,
            main_path=config.emulator.mumu_main_path,
            index=config.emulator.mumu_index,
            mock_mode=mock,
        )
        self._device = host_device or HostDevicePlugin(
            config=config,
            task_manager=task_manager,
            adb=self.adb,
            mumu=self.mumu,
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
        maa_update_dir = (config.arknights.maa_update_dir or "").strip()
        self.maa_updater = maa_updater or MaaUpdater(
            maa_dir=config.arknights.maa_dir,
            update_cache_dir=Path(maa_update_dir) if maa_update_dir else (Path(config.runtime.data_dir) / "maa_updates"),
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

    def ensure_directories(self) -> None:
        Path(self.config.arknights.copilot_cache_dir).mkdir(parents=True, exist_ok=True)
        Path(self.config.arknights.gamedata_dir).mkdir(parents=True, exist_ok=True)
        if (self.config.arknights.maa_update_dir or "").strip():
            Path(self.config.arknights.maa_update_dir).mkdir(parents=True, exist_ok=True)

    def is_mock_mode(self) -> bool:
        return bool(self.config.arknights.mock_mode)

    def help_summary(self) -> str:
        return "控制模拟器、搜 PRTS 作业并自动抄作业"

    def rules_text(self) -> str:
        candidates: list[Path] = []
        if self.config.acp_bridge.workdir:
            candidates.append(
                Path(self.config.acp_bridge.workdir).resolve()
                / "integrations"
                / "agy-plugin"
                / "mochipaw"
                / "rules"
                / "AGENTS.md"
            )
        candidates.append(
            Path(__file__).resolve().parents[4] / "integrations" / "agy-plugin" / "mochipaw" / "rules" / "AGENTS.md"
        )
        for cand in candidates:
            if cand.is_file():
                try:
                    return cand.read_text(encoding="utf-8-sig").strip()
                except Exception as exc:
                    logger.debug("Failed to read Arknights rules %s: %s", cand, exc)
        return ""

    def get_restart_blocker(self) -> str | None:
        if not self.config.arknights.mock_mode and is_windows_process_running("MAA.exe"):
            return "桌面版 MAA.exe 正在运行中"
        return None

    def format_task_callback(self, record: TaskRecord) -> tuple[list[str], str] | None:
        meta = record.metadata or {}
        if not any(k in meta for k in ("maa_ok", "gui_log_summary", "settlement_ocr_texts", "settlement_screenshot_path")):
            return None
        extra_lines: list[str] = []
        if "maa_ok" in meta:
            extra_lines.append(f"- MaaCore 判定成功: {bool(meta['maa_ok'])}")
        gui_log_summary = str(meta.get("gui_log_summary") or "").strip()
        if gui_log_summary:
            extra_lines.append(f"- MAA gui.log 摘要: {gui_log_summary}")
        ocr_texts = meta.get("settlement_ocr_texts")
        if isinstance(ocr_texts, list) and ocr_texts:
            extra_lines.append(f"- 结算画面 OCR: {' | '.join(str(t) for t in ocr_texts[:20])}")
        settlement_path = str(meta.get("settlement_screenshot_path") or "").strip()
        if settlement_path:
            extra_lines.append(f"- 结算截图路径: {settlement_path}")
        instructions = (
            "\n请你处理本次后台回调：\n"
            "1. 优先根据 MaaCore 判定结果与「结算画面 OCR」判断是否成功通关；仅在 MAA 报错/异常、OCR 不明确或需要确认星级/异常弹窗时才用 read_file 查看结算截图（避免无谓塞图进上下文）；\n"
            "2. 如果任务失败且用户此前要求自动重试或连推后续关卡，可查阅日志/换作业或继续下一关；\n"
            "3. 如果已全部完成或需要用户确认，请给出简洁清晰的中文汇报（如需把特定截图发给用户可调用 qq_send_image，否则若未发起新后台任务，系统也会自动附带本次结算截图）。"
        )
        return extra_lines, instructions

    def check_environment(self) -> list[str]:
        skland_status = (
            "已配置 (cred,token)"
            if self.config.arknights.skland_cred
            else ("已配置 (通行证 token)" if self.config.arknights.skland_hg_token else "未配置（启用干员培养规划时在 config.yaml 或 .env 配置）")
        )
        lines = [
            f"森空岛凭证   : {skland_status} | 渠道={self.config.arknights.skland_channel}",
            f"Mock 模式    : {self.config.arknights.mock_mode}",
        ]
        checks = [
            ("MuMuManager.exe", Path(self.config.emulator.mumu_manager_path)),
            ("ADB 可执行文件", Path(self.config.emulator.adb_path)),
            ("MAA 目录", Path(self.config.arknights.maa_dir)),
            ("MaaCore.dll", Path(self.config.arknights.maa_dir) / "MaaCore.dll"),
            ("MAA gui.new.json", Path(self.config.arknights.maa_dir) / "config" / "gui.new.json"),
        ]
        for label, path in checks:
            exists = path.exists()
            status = "OK" if exists else "缺失（无模拟器环境测试可加 --mock）"
            lines.append(f"  - {label:18s}: {status} ({path})")
        return lines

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

    # Thin delegation helpers so direct callers reuse HostDevicePlugin without duplicate logic
    async def _tool_emulator_control(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_emulator_control(args, ctx)

    async def _tool_emulator_status(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_emulator_status(args, ctx)

    async def _tool_emulator_start(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_emulator_start(args, ctx)

    async def _tool_emulator_stop(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_emulator_stop(args, ctx)

    async def _tool_screen_capture(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_screen_capture(args, ctx)

    async def _tool_screen_act(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_screen_act(args, ctx)

    async def _tool_task_manage(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_task_manage(args, ctx)

    async def _tool_task_status(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_task_manage({"action": "status", **args}, ctx)

    async def _tool_task_stop(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_task_manage({"action": "stop", **args}, ctx)

    async def _tool_task_wait(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        return await self._device._tool_task_manage({"action": "wait", **args}, ctx)

    def register_tools(self, registry: ToolRegistry) -> None:
        if self._register_device_tools:
            self._device.register_tools(registry)
        for spec in build_arknights_tool_specs(self):
            registry.register(spec)
