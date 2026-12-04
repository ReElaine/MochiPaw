from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mochipaw.config import AppConfig
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager
from mochipaw.core.types import SessionContext
from mochipaw.games.arknights.depot import DepotCacheStore, parse_external_depot_payload
from mochipaw.games.arknights.gamedata import ArknightsGameData, _build_builtin_mock_gamedata
from mochipaw.games.arknights.plugin import ArknightsPlugin
from tests.test_maa_config_logs import SAMPLE_GUI_NEW_JSON


class DepotAndTrainingToolsTests(unittest.IsolatedAsyncioTestCase):
    def test_external_depot_json_import_formats(self) -> None:
        gd = ArknightsGameData()
        gd.load_trimmed_data(_build_builtin_mock_gamedata())

        # Format 1: Penguin / ArkPlanner / Skland list export
        p1 = parse_external_depot_payload(
            {"@type": "@penguin-statistics/planner/config", "items": [{"id": "30012", "have": 42}, {"id": "4001", "count": 500000}]},
            gamedata=gd,
        )
        self.assertEqual(p1, {"30012": 42, "4001": 500000})

        # Format 2: Plain dict with Chinese names
        p2 = parse_external_depot_payload({"龙门币": 1800000, "固源岩": 88}, gamedata=gd)
        self.assertEqual(p2, {"4001": 1800000, "30012": 88})

        # Format 3: Nested JSON-string data
        p3 = parse_external_depot_payload({"data": '{"30013": 15, "4001": 900000}'}, gamedata=gd)
        self.assertEqual(p3, {"30013": 15, "4001": 900000})

    def test_depot_cache_store_save_import_and_overrides(self) -> None:
        gd = ArknightsGameData()
        gd.load_trimmed_data(_build_builtin_mock_gamedata())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = DepotCacheStore(cache_file=root / "depot_cache.json")
            store.save_cache(items={"30012": 100, "4001": 500000}, source="skland_cultivate")

            inv, meta = store.get_cached_inventory(temp_overrides={"龙门币": 1200000}, gamedata=gd)
            self.assertTrue(meta["has_cache"])
            self.assertEqual(meta["source"], "skland_cultivate")
            self.assertEqual(inv["30012"], 100)
            self.assertEqual(inv["4001"], 1200000)

            ext_file = root / "qq_depot.json"
            ext_file.write_text(json.dumps({"固源岩": 250, "龙门币": 900000}, ensure_ascii=False), encoding="utf-8")
            imp = store.import_external_json(ext_file, gamedata=gd)
            self.assertTrue(imp["imported"])
            self.assertEqual(imp["lmd"], 900000)

    async def test_skland_live_depot_farming_plan_and_maa_fight_linkage(self) -> None:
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

            # 5. Farming plan pulls live Skland depot directly (zero emulator scan!) + applies one-off override
            r_farm = await reg.execute("arknights_farming_plan", {"depot_overrides": {"龙门币": 1200000}}, ctx)
            self.assertFalse(r_farm.is_error)
            self.assertEqual(r_farm.output["target_source"], "saved_plan")
            self.assertTrue(r_farm.output["depot"]["live_skland"])
            self.assertEqual(r_farm.output["depot"]["lmd"], 1200000)
            self.assertGreater(len(r_farm.output["operators_cost"]), 0)
            self.assertIn("suggested_maa_fight_stages", r_farm.output["plan"])
            # Live Skland depot snapshot also persisted to depot_cache.json
            self.assertTrue((root / "depot_cache.json").is_file())

            # 6. Write recommended stages into MAA Fight StagePlan via arknights_maa_config
            stages_to_apply = r_farm.output["plan"]["suggested_maa_fight_stages"][:3] or ["DS-8", "1-7"]
            r_upd = await reg.execute("arknights_maa_config", {"action": "update", "fight_stages": stages_to_apply}, ctx)
            self.assertFalse(r_upd.is_error)
            self.assertEqual(r_upd.output["new_stage_plan"], stages_to_apply)
            self.assertTrue(cfg_path.read_bytes().startswith(b"\xef\xbb\xbf"))

            # Verify read-only arknights_maa_config(action="get")
            r_get = await reg.execute("arknights_maa_config", {"action": "get"}, ctx)
            self.assertFalse(r_get.is_error)
            fight_slot = r_get.output["tasks"][r_upd.output["fight_index"]]
            self.assertEqual(fight_slot["stage_plan"], stages_to_apply)


if __name__ == "__main__":
    unittest.main()
