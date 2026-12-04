from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

from mochipaw.config import AppConfig
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager, TaskStatus
from mochipaw.core.types import SessionContext
from mochipaw.games.arknights.depot import (
    DepotManager,
    NightlyDepotScheduler,
    detect_depot_anomalies,
    infer_maa_client_type,
    parse_depot_info_event,
    parse_external_depot_payload,
)
from mochipaw.games.arknights.gamedata import ArknightsGameData, _build_builtin_mock_gamedata
from mochipaw.games.arknights.maa_config import MaaConfigManager
from mochipaw.games.arknights.maacore import MaaCoreEngine, MaaEvent, MaaRunSummary
from mochipaw.games.arknights.plugin import ArknightsPlugin
from mochipaw.games.emulator.adb import ADBController
from mochipaw.games.emulator.mumu import MuMuController
from tests.test_maa_config_logs import SAMPLE_GUI_NEW_JSON


class _FakeDepotMaaCore(MaaCoreEngine):
    """Fake MaaCore engine that emits authentic SubTaskExtraInfo (20003) DepotInfo callbacks."""

    def __init__(self, depot_items: dict[str, int]) -> None:
        super().__init__(maa_dir=".", adb_path="adb", adb_address="127.0.0.1:16384", mock_mode=True)
        self.depot_items = depot_items
        self.recorded_tasks: list[tuple[str, dict[str, Any]]] = []

    async def run_tasks(self, tasks, on_event=None, cancel_event=None, timeout_seconds=1800.0) -> MaaRunSummary:
        self.recorded_tasks = list(tasks)
        evt_partial = MaaEvent(
            msg_id=20003,
            name="SubTaskExtraInfo",
            details={
                "task": "DepotRecognitionTask",
                "what": "DepotInfo",
                "details": {"done": False, "data": json.dumps({"30012": 10})},
            },
            raw="",
        )
        evt_done = MaaEvent(
            msg_id=20003,
            name="SubTaskExtraInfo",
            details={
                "task": "DepotRecognitionTask",
                "what": "DepotInfo",
                "details": {"done": True, "data": json.dumps(self.depot_items)},
            },
            raw="",
        )
        if on_event is not None:
            await on_event(evt_partial)
            await on_event(evt_done)
        return MaaRunSummary(ok=True, stopped=False, task_types=[t[0] for t in tasks], completed_chains=["StartUp", "Depot"])


class DepotAndTrainingToolsTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_depot_info_event_and_lmd_anomaly_detection(self) -> None:
        evt = MaaEvent(
            msg_id=20003,
            name="SubTaskExtraInfo",
            details={
                "task": "DepotRecognitionTask",
                "what": "DepotInfo",
                "details": {"done": True, "data": '{"4001": 120, "30012": 99}'},
            },
            raw="",
        )
        items, done = parse_depot_info_event(evt)
        self.assertTrue(done)
        self.assertEqual(items, {"4001": 120, "30012": 99})

        # Sudden >80% LMD drop triggers OCR truncation warning
        warnings = detect_depot_anomalies({"4001": 1200, "30012": 99}, previous_items={"4001": 1200000})
        self.assertTrue(any("龙门币" in w for w in warnings))
        self.assertEqual(infer_maa_client_type("com.hypergryph.arknights.bilibili"), "Bilibili")
        self.assertEqual(infer_maa_client_type("com.hypergryph.arknights"), "Official")

    def test_external_depot_json_import_formats(self) -> None:
        gd = ArknightsGameData()
        gd.load_trimmed_data(_build_builtin_mock_gamedata())

        # Format 1: Penguin / ArkPlanner export
        p1 = parse_external_depot_payload(
            {"@type": "@penguin-statistics/planner/config", "items": [{"id": "30012", "have": 42}, {"id": "4001", "have": 500000}]},
            gamedata=gd,
        )
        self.assertEqual(p1, {"30012": 42, "4001": 500000})

        # Format 2: Plain dict with Chinese names
        p2 = parse_external_depot_payload({"龙门币": 1800000, "固源岩": 88}, gamedata=gd)
        self.assertEqual(p2, {"4001": 1800000, "30012": 88})

        # Format 3: MAA nested JSON-string data
        p3 = parse_external_depot_payload({"data": '{"30013": 15, "4001": 900000}'}, gamedata=gd)
        self.assertEqual(p3, {"30013": 15, "4001": 900000})

    async def test_full_auto_depot_scan_emulator_lifecycle_and_scheduler(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "depot_cache.json"
            mumu = MuMuController("mumu", "mumu_main", index=0, mock_mode=True)
            adb = ADBController("adb", "127.0.0.1:16384", Path(td) / "shots", mock_mode=True)
            fake_maa = _FakeDepotMaaCore({"4001": 850000, "30012": 75, "30014": 6})

            depot = DepotManager(
                cache_file=cache_file,
                mumu=mumu,
                adb=adb,
                maacore=fake_maa,
                arknights_package="com.hypergryph.arknights.bilibili",
                close_emulator_if_launched=True,
                mock_mode=True,
            )

            # Emulator initially OFF -> scan starts MuMu, runs StartUp(Bilibili)+Depot, saves cache, closes MuMu!
            self.assertFalse(mumu._mock_started)
            res = await depot.run_full_auto_scan()
            self.assertTrue(res["ok"])
            self.assertTrue(res["launched_emulator"])
            self.assertFalse(mumu._mock_started)  # Automatically restored closed!
            self.assertEqual([t[0] for t in fake_maa.recorded_tasks], ["StartUp", "Depot"])
            self.assertEqual(fake_maa.recorded_tasks[0][1]["client_type"], "Bilibili")
            self.assertEqual(res["lmd"], 850000)

            # Emulator initially ON -> scan keeps MuMu open after finishing!
            await mumu.start()
            res2 = await depot.run_full_auto_scan()
            self.assertFalse(res2["launched_emulator"])
            self.assertTrue(mumu._mock_started)

            # Nightly scheduler: fires once within 18:30 window, skips reverse-wakeup, does NOT repeat same day
            mgr = TaskManager()
            sched = NightlyDepotScheduler(
                depot=depot,
                task_manager=mgr,
                scan_time="18:30",
                now_provider=lambda: datetime(2026, 12, 4, 18, 35, 0),
            )
            self.assertTrue(sched.is_due(datetime(2026, 12, 4, 18, 35, 0)))
            self.assertFalse(sched.is_due(datetime(2026, 12, 4, 18, 20, 0)))

            rec = await sched.trigger_once_if_ready()
            assert rec is not None
            rec_done, ok = await mgr.wait_for_task(rec.task_id, timeout_seconds=10.0)
            self.assertTrue(ok)
            assert rec_done is not None
            self.assertEqual(rec_done.status, TaskStatus.SUCCEEDED)
            self.assertTrue(rec_done.metadata.get("skip_reverse_wakeup"))
            # Already ran on 2026-12-04 -> no longer due today
            self.assertFalse(sched.is_due(datetime(2026, 12, 4, 18, 40, 0)))

    async def test_maa_fight_stages_update_and_end_to_end_mcp_planner_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "maa"
            (maa_dir / "config").mkdir(parents=True)
            cfg_path = maa_dir / "config" / "gui.new.json"
            cfg_path.write_bytes(json.dumps(SAMPLE_GUI_NEW_JSON, ensure_ascii=False, indent=2).encode("utf-8-sig"))

            cfg = AppConfig()
            cfg.arknights.maa_dir = str(maa_dir)
            cfg.arknights.mock_mode = True
            cfg.arknights.gamedata_dir = str(root / "gamedata")
            cfg.arknights.plans_file = str(root / "plans.json")
            cfg.arknights.depot_cache_file = str(root / "depot_cache.json")
            cfg.runtime.data_dir = str(root / "data")
            cfg.runtime.screenshot_dir = str(root / "shots")
            cfg.ensure_directories()

            mgr = TaskManager()
            reg = ToolRegistry()
            plugin = ArknightsPlugin(cfg, mgr)
            reg.register_plugin(plugin)
            ctx = SessionContext(session_id="test:planner")

            # 1. Refresh mock gamedata
            r_gd = await reg.execute("arknights_update_gamedata", {}, ctx)
            self.assertFalse(r_gd.is_error)
            self.assertGreater(r_gd.output["gamedata"]["operator_count"], 0)

            # 2. Check operator status
            r_op = await reg.execute("arknights_get_operator_status", {"operators": ["凯尔希", "林"]}, ctx)
            self.assertFalse(r_op.is_error)
            self.assertEqual(r_op.output["found"][0]["name"], "凯尔希")
            self.assertEqual(r_op.output["not_owned"][0]["name"], "林")

            # 3. Training recommend & save top 2 into plan store
            r_rec = await reg.execute("arknights_training_recommend", {"save_top_n_to_plan": 2}, ctx)
            self.assertFalse(r_rec.is_error)
            self.assertEqual(r_rec.output["recommended_owned"][0]["name"], "凯尔希")
            self.assertEqual(len(r_rec.output["saved_to_plan"]), 2)

            # 4. Plan manage list
            r_pl = await reg.execute("arknights_plan_manage", {"action": "list"}, ctx)
            self.assertEqual(r_pl.output["count"], 2)

            # 5. Depot scan (sync in test) + oral LMD override
            r_scan = await reg.execute("arknights_scan_depot", {"mode": "scan", "background": False}, ctx)
            self.assertFalse(r_scan.is_error)
            self.assertTrue(r_scan.output["ok"])

            r_ov = await reg.execute("arknights_scan_depot", {"mode": "override", "overrides": {"龙门币": 1200000}}, ctx)
            self.assertFalse(r_ov.is_error)
            self.assertEqual(r_ov.output["applied_overrides"]["4001"], 1200000)

            # 6. Farming plan using saved queue + depot cache
            r_farm = await reg.execute("arknights_farming_plan", {}, ctx)
            self.assertFalse(r_farm.is_error)
            self.assertEqual(r_farm.output["target_source"], "saved_plan")
            self.assertGreater(len(r_farm.output["operators_cost"]), 0)
            self.assertIn("suggested_maa_fight_stages", r_farm.output["plan"])

            # 7. Write recommended stages into MAA Fight StagePlan via arknights_maa_config
            stages_to_apply = r_farm.output["plan"]["suggested_maa_fight_stages"][:3] or ["DS-8", "1-7"]
            r_upd = await reg.execute("arknights_maa_config", {"action": "update", "fight_stages": stages_to_apply}, ctx)
            self.assertFalse(r_upd.is_error)
            self.assertEqual(r_upd.output["new_stage_plan"], stages_to_apply)
            self.assertTrue(cfg_path.read_bytes().startswith(b"\xef\xbb\xbf"))

            # Also verify read-only arknights_maa_config(action="get")
            r_get = await reg.execute("arknights_maa_config", {"action": "get"}, ctx)
            self.assertFalse(r_get.is_error)
            fight_slot = r_get.output["tasks"][r_upd.output["fight_index"]]
            self.assertEqual(fight_slot["stage_plan"], stages_to_apply)


if __name__ == "__main__":
    unittest.main()
