from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from mochipaw.games.arknights.gamedata import ArknightsGameData, _build_builtin_mock_gamedata
from mochipaw.games.arknights.planner import (
    PRTSAssignmentRepository,
    PenguinPlannerClient,
    TrainingPlanStore,
    analyze_training_priority,
    normalize_slot_requirements,
)
from mochipaw.games.arknights.skland import ModuleState, OperatorBoxState, SklandBoxSnapshot


def _make_box(ops: list[OperatorBoxState]) -> SklandBoxSnapshot:
    return SklandBoxSnapshot(
        uid="80001",
        nick_name="TestDoc",
        channel_name="B服",
        is_official=False,
        player_level=120,
        fetched_at=time.time(),
        operators=ops,
    )


class TrainingPlannerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.gd = ArknightsGameData()
        self.gd.load_trimmed_data(_build_builtin_mock_gamedata())

    def test_implied_elite_and_marginal_gain_scoring(self) -> None:
        # Implied elite checks
        req_s3 = normalize_slot_requirements({"name": "凯尔希", "skill": 3, "requirements": {}}, self.gd)
        self.assertEqual(req_s3["elite"], 2)
        req_mod = normalize_slot_requirements({"name": "凯尔希", "skill": 1, "requirements": {"module": 1}}, self.gd)
        self.assertEqual(req_mod["elite"], 2)
        req_s2 = normalize_slot_requirements({"name": "桃金娘", "skill": 2, "requirements": {}}, self.gd)
        self.assertEqual(req_s2["elite"], 1)

        now_iso = datetime.now(timezone.utc).isoformat()
        old_iso = (datetime.now(timezone.utc) - timedelta(days=240)).isoformat()

        # Player owns: 维什戴尔(满), 凯尔希(精1 50 7/7/7), 伊内丝(精2 60 7/8/7); does NOT own 林
        box = _make_box(
            [
                OperatorBoxState("char_1035_wisdel", "维什戴尔", 6, "SNIPER", 2, 90, 7, 7, 7, 10, [ModuleState("m1", "X", 3, False)], 3),
                OperatorBoxState("char_003_kalts", "凯尔希", 6, "MEDIC", 1, 50, 7, 7, 7, 7),
                OperatorBoxState("char_4087_ines", "伊内丝", 6, "PIONEER", 2, 60, 7, 7, 8, 7),
            ]
        )

        assignments = [
            # Job 1: only 凯尔希 is missing -> upgrading 凯尔希 unlocks immediately (coreGain += 1)
            {
                "id": 101,
                "uploadTime": now_iso,
                "required": [
                    {"name": "维什戴尔", "skill": 3, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                    {"name": "凯尔希", "skill": 3, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                ],
                "groups": [],
            },
            # Job 2: only 凯尔希 is missing -> coreGain += 1 again (total coreGain = 2)
            {
                "id": 102,
                "uploadTime": now_iso,
                "required": [
                    {"name": "凯尔希", "skill": 3, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                ],
                "groups": [],
            },
            # Job 3: requires both 伊内丝 AND unowned 林 -> raising 伊内丝 alone does NOT unlock (coreGain = 0, unsatisfiedCore = 1)
            {
                "id": 103,
                "uploadTime": now_iso,
                "required": [
                    {"name": "伊内丝", "skill": 2, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                    {"name": "林", "skill": 3, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                ],
                "groups": [],
            },
            # Job 4: older than 6 months -> filtered out when recent_months=6
            {
                "id": 50,
                "uploadTime": old_iso,
                "required": [
                    {"name": "伊内丝", "skill": 2, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                ],
                "groups": [],
            },
        ]

        res = analyze_training_priority(
            assignments=assignments,
            box=box,
            gamedata=self.gd,
            recent_months=6,
            require_module=False,
            standard_mode=False,
        )
        self.assertEqual(res["summary"]["total_assignments"], 3)  # Old job #50 excluded
        owned = res["recommended_owned"]
        missing = res["missing_high_frequency"]

        # 凯尔希 unlocks 2 jobs -> score = 2*1000 + 0 + 2*50 + 2*10 + 0 = 2120 -> ranks #1!
        self.assertEqual(owned[0]["name"], "凯尔希")
        self.assertEqual(owned[0]["core_gain"], 2)
        self.assertEqual(owned[0]["score"], 2120)
        self.assertIn("cost_preview", owned[0])

        # 伊内丝 ranks #2 with core_gain=0, unsatisfied_core=1, recent_core_demand=1 -> score = 60
        self.assertEqual(owned[1]["name"], "伊内丝")
        self.assertEqual(owned[1]["score"], 60)

        # 维什戴尔 already ready -> NOT recommended
        self.assertNotIn("维什戴尔", [r["name"] for r in owned])
        self.assertEqual(res["summary"]["owned_already_ready"], 1)

        # 林 is separated into missing_high_frequency
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["name"], "林")
        self.assertFalse(missing[0]["owned"])

    async def test_prts_snapshot_plus_delta_and_offline_fallback(self) -> None:
        fail_prts = {"flag": False}

        def _handler(request: httpx.Request) -> httpx.Response:
            if "assignments.snapshot.json" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "uploader": "萨拉托加",
                        "assignments": [
                            {"id": 100, "uploadTime": "2026-10-01T00:00:00Z", "title": "Old", "stageName": "1-7", "required": [], "groups": []}
                        ],
                    },
                )
            if request.url.path == "/copilot/query":
                if fail_prts["flag"]:
                    return httpx.Response(503, text="PRTS offline")
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "has_next": False,
                            "data": [
                                {"id": 102, "uploader": "萨拉托加", "upload_time": "2026-12-01T00:00:00Z", "content": json.dumps({"stage_name": "DS-8", "opers": [{"name": "凯尔希", "skill": 3}]})},
                                {"id": 100, "uploader": "萨拉托加", "upload_time": "2026-10-01T00:00:00Z", "content": json.dumps({"stage_name": "1-7", "opers": []})},
                            ],
                        }
                    },
                )
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as td:
            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
                repo = PRTSAssignmentRepository(
                    cache_dir=Path(td),
                    snapshot_mirrors=("https://snap.test/assignments.snapshot.json",),
                    prts_base_url="https://prts.test",
                    http_client=http_client,
                )
                pack = await repo.get_assignments("7661")
                self.assertEqual(pack["source"], "snapshot+delta")
                self.assertEqual(pack["delta_added"], 1)
                self.assertEqual(pack["total"], 2)
                self.assertEqual(pack["assignments"][0]["id"], 102)

                # Now simulate PRTS outage on force_refresh -> graceful fallback to cached snapshot!
                fail_prts["flag"] = True
                pack2 = await repo.get_assignments("7661", force_refresh=True)
                self.assertEqual(pack2["source"], "snapshot_offline_fallback")
                self.assertEqual(pack2["total"], 2)
                self.assertIn("warning", pack2)

    def test_training_plan_store_crud_and_reorder(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TrainingPlanStore(plans_file=Path(td) / "plans.json", gamedata=self.gd)
            store.add_or_update("凯尔希", {"elite": 2, "level": 60, "skill3": 10}, note="核心治疗")
            store.add_or_update("伊内丝", {"elite": 2, "level": 60, "skill2": 10})
            lst = store.list_plans()
            self.assertEqual([it["name"] for it in lst["items"]], ["凯尔希", "伊内丝"])
            self.assertEqual(lst["items"][0]["char_id"], "char_003_kalts")

            store.reorder(["伊内丝", "凯尔希"])
            lst2 = store.list_plans()
            self.assertEqual([it["name"] for it in lst2["items"]], ["伊内丝", "凯尔希"])
            self.assertEqual(lst2["items"][0]["priority"], 1)

            store.remove("伊内丝")
            self.assertEqual(store.list_plans()["count"], 1)
            store.clear()
            self.assertEqual(store.list_plans()["count"], 0)

    async def test_penguin_online_lp_self_healing_and_offline_fallback(self) -> None:
        plan_calls: list[dict[str, Any]] = []
        offline_flag = {"down": False}

        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/items"):
                return httpx.Response(
                    200,
                    json=[
                        {"itemId": "30012", "itemType": "MATERIAL"},
                        {"itemId": "30014", "itemType": "MATERIAL"},
                        {"itemId": "30145", "itemType": "ARKPLANNER"},
                        {"itemId": "30999", "itemType": "MATERIAL"},  # Simulated brand-new ID rejected by LP
                    ],
                )
            if request.url.path.endswith("/stages"):
                now_ms = int(time.time() * 1000)
                return httpx.Response(
                    200,
                    json=[
                        {"stageId": "main_01-07", "code": "1-7", "apCost": 6, "existence": {"CN": {"exist": True, "openTime": 1}}},
                        {
                            "stageId": "act56side_08",
                            "code": "DS-8",
                            "apCost": 18,
                            "existence": {"CN": {"exist": True, "openTime": now_ms - 86400_000, "closeTime": now_ms + 86400_000}},
                        },
                    ],
                )
            if request.url.path.endswith("/result/matrix"):
                return httpx.Response(
                    200,
                    json={
                        "matrix": [
                            {"stageId": "main_01-07", "itemId": "30012", "quantity": 1250, "times": 1000},
                            {"stageId": "act56side_08", "itemId": "30014", "quantity": 600, "times": 1000},
                        ]
                    },
                )
            if request.url.path.endswith("/plan"):
                if offline_flag["down"]:
                    return httpx.Response(502, text="bad gateway")
                body = json.loads(request.content.decode("utf-8"))
                plan_calls.append(body)
                if "30999" in body.get("required", {}):
                    return httpx.Response(200, json={"error": True, "reason": "'30999'"})
                return httpx.Response(
                    200,
                    json={
                        "cost": 480,
                        "gcost": 2000,
                        "gold": 4000,
                        "exp": 10000,
                        "stages": [
                            {"stageId": "main_01-07", "count": "20", "items": {"30012": "25"}},
                            {"stageId": "act56side_08", "count": "15", "items": {"30014": "9"}},
                        ],
                        "syntheses": [{"target": "30014", "count": "3", "materials": {"30013": "12"}}],
                    },
                )
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as td:
            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
                client = PenguinPlannerClient(
                    cache_dir=Path(td),
                    planner_url="https://planner.test/plan",
                    api_base="https://penguin.test/PenguinStats/api/v2",
                    http_client=http_client,
                )
                res = await client.solve(
                    required_items={
                        "30014": 10,
                        "30999": 2,             # Triggers self-healing strip & retry
                        "4001": 200000,         # LMD
                        "3263": 4,              # Dual chip -> PR-A-2
                        "mod_unlock_token": 4,  # Module token
                    },
                    owned_items={"30012": 15, "4001": 100000, "2003": 10, "3263": 1, "mod_unlock_token": 2},
                    total_exp_required=50000,
                    gamedata=self.gd,
                )
                self.assertEqual(res["planner_mode"], "penguin_online_lp")
                self.assertEqual(len(plan_calls), 2)  # Retried cleanly without 30999
                # Active event stage DS-8 prioritized before 1-7
                self.assertEqual(res["stages"][0]["code"], "DS-8")
                self.assertTrue(res["stages"][0]["is_event_stage"])
                self.assertEqual(res["syntheses"][0]["target_name"], "提纯源岩")
                # Non-LP items accounted accurately
                self.assertEqual(res["resources"]["chips"][0]["deficit"], 3)
                self.assertEqual(res["resources"]["chips"][0]["stage"], "PR-A-2")
                self.assertEqual(res["resources"]["module_tokens"][0]["deficit"], 2)
                self.assertEqual(res["resources"]["other_non_lp"][0]["id"], "30999")
                self.assertGreater(res["summary"]["estimated_natural_days"], 0)
                self.assertIn("DS-8", res["suggested_maa_fight_stages"])

                # Now simulate online LP outage -> offline fallback using cached matrix + workshop formulas
                offline_flag["down"] = True
                res_off = await client.solve(
                    required_items={"30014": 5},
                    owned_items={"30012": 2},
                    total_exp_required=0,
                    gamedata=self.gd,
                )
                self.assertEqual(res_off["planner_mode"], "offline_fallback")
                self.assertIn("warning", res_off)
                self.assertGreater(res_off["summary"]["material_sanity"], 0)

    async def test_penguin_dual_chip_pack_crafting_and_stage_dedup(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/items"):
                return httpx.Response(200, json=[{"itemId": "30043", "itemType": "MATERIAL"}])
            if request.url.path.endswith("/stages"):
                return httpx.Response(
                    200,
                    json=[
                        {"stageId": "main_10-10", "code": "10-11", "apCost": 24, "existence": {"CN": {"exist": True, "openTime": 1}}},
                        {"stageId": "tough_10-10", "code": "10-11", "apCost": 24, "existence": {"CN": {"exist": True, "openTime": 1}}},
                    ],
                )
            if request.url.path.endswith("/result/matrix"):
                return httpx.Response(200, json={"matrix": []})
            if request.url.path.endswith("/plan"):
                return httpx.Response(
                    200,
                    json={
                        "cost": 120,
                        "gcost": 0,
                        "gold": 0,
                        "exp": 0,
                        "stages": [
                            {"stageId": "main_10-10", "count": "4", "items": {"30043": "2"}},
                            {"stageId": "tough_10-10", "count": "1", "items": {"30043": "0.4"}},
                        ],
                        "syntheses": [],
                    },
                )
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as td:
            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
                client = PenguinPlannerClient(
                    cache_dir=Path(td),
                    planner_url="https://planner.test/plan",
                    api_base="https://penguin.test/PenguinStats/api/v2",
                    http_client=http_client,
                )
                res = await client.solve(
                    required_items={"30043": 3, "3243": 4},  # 4 sniper dual chips
                    owned_items={"3242": 20, "32001": 1},    # 20 sniper chip packs (>=8), only 1 catalyst
                    total_exp_required=0,
                    gamedata=self.gd,
                )
                # main_10-10 + tough_10-10 both map to "10-11" and must be deduplicated
                self.assertEqual(res["suggested_maa_fight_stages"].count("10-11"), 1)
                # Owned chip packs cover all 4 dual chips -> 0 PR-B-2 sanity, PR-B-2 not suggested
                self.assertEqual(res["summary"]["chip_sanity"], 0)
                self.assertNotIn("PR-B-2", res["suggested_maa_fight_stages"])
                # Workshop synthesis step added for 3243
                syn_ids = [s["target_id"] for s in res["syntheses"]]
                self.assertIn("3243", syn_ids)
                # Catalyst (32001) deficit = 4 - 1 = 3 reported cleanly
                cat = [c for c in res["resources"]["chips"] if c["id"] == "32001"]
                self.assertEqual(len(cat), 1)
                self.assertEqual(cat[0]["deficit"], 3)


if __name__ == "__main__":
    unittest.main()
