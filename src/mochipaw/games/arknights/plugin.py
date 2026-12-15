from __future__ import annotations

import logging
from pathlib import Path

from mochipaw.config import AppConfig
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager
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
from mochipaw.games.arknights.tools_screen import _ArknightsScreenToolsMixin
from mochipaw.games.base import GamePlugin
from mochipaw.games.emulator.adb import ADBController
from mochipaw.games.emulator.mumu import MuMuController

logger = logging.getLogger(__name__)

__all__ = ["ARKNIGHTS_SYSTEM_PROMPT", "ArknightsPlugin"]


class ArknightsPlugin(
    _ArknightsScreenToolsMixin,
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
        for spec in build_arknights_tool_specs(self):
            registry.register(spec)
