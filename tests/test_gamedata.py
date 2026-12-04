from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from mochipaw.games.arknights.gamedata import (
    ArknightsGameData,
    normalize_rarity,
    trim_raw_gamedata,
)


def _sample_raw_cn_tables() -> dict[str, dict[str, Any]]:
    character_table = {
        "char_003_kalts": {
            "name": "凯尔希",
            "rarity": "TIER_6",
            "profession": "MEDIC",
            "subProfessionId": "physician",
            "phases": [
                {"maxLevel": 50, "evolveCost": None},
                {"maxLevel": 80, "evolveCost": [{"id": "3261", "count": 5}, {"id": "30022", "count": 8}]},
                {"maxLevel": 90, "evolveCost": [{"id": "3263", "count": 4}, {"id": "30145", "count": 4}]},
            ],
            "allSkillLvlup": [
                {"lvlUpCost": [{"id": "3301", "count": 5}]},
                {"lvlUpCost": [{"id": "3301", "count": 5}, {"id": "30012", "count": 4}]},
                {"lvlUpCost": [{"id": "3302", "count": 8}]},
                {"lvlUpCost": [{"id": "3302", "count": 8}, {"id": "30022", "count": 4}]},
                {"lvlUpCost": [{"id": "3302", "count": 8}, {"id": "30053", "count": 4}]},
                {"lvlUpCost": [{"id": "3303", "count": 8}, {"id": "30013", "count": 5}]},
            ],
            "skills": [
                {"skillId": "sk1", "levelUpCostCond": [{"levelUpCost": [{"id": "3303", "count": 8}]}] * 3},
                {"skillId": "sk2", "levelUpCostCond": [{"levelUpCost": [{"id": "3303", "count": 8}]}] * 3},
                {
                    "skillId": "sk3",
                    "levelUpCostCond": [
                        {"levelUpCost": [{"id": "3303", "count": 8}, {"id": "30074", "count": 4}]},
                        {"levelUpCost": [{"id": "3303", "count": 12}, {"id": "31034", "count": 4}]},
                        {"levelUpCost": [{"id": "3303", "count": 15}, {"id": "30145", "count": 6}]},
                    ],
                },
            ],
        },
        "token_10002_kalts_mon3tr": {
            "name": "Mon3tr",
            "rarity": "TIER_6",
            "profession": "TOKEN",
            "phases": [{"maxLevel": 90, "evolveCost": None}],
        },
    }
    uniequip_table = {
        "charEquip": {"char_003_kalts": ["uniequip_001_kalts", "uniequip_002_kalts"]},
        "equipDict": {
            "uniequip_001_kalts": {
                "uniEquipId": "uniequip_001_kalts",
                "uniEquipName": "凯尔希证章",
                "typeName1": "ORIGINAL",
                "typeName2": None,
                "charId": "char_003_kalts",
                "itemCost": None,
            },
            "uniequip_002_kalts": {
                "uniEquipId": "uniequip_002_kalts",
                "uniEquipName": "Mon2tr",
                "typeName1": "PHY",
                "typeName2": "X",
                "charId": "char_003_kalts",
                "itemCost": {
                    "1": [{"id": "mod_unlock_token", "count": 4}, {"id": "30135", "count": 2}, {"id": "4001", "count": 80000}],
                    "2": [{"id": "mod_unlock_token", "count": 4}, {"id": "mod_update_token_1", "count": 60}, {"id": "4001", "count": 100000}],
                    "3": [{"id": "mod_unlock_token", "count": 4}, {"id": "mod_update_token_2", "count": 20}, {"id": "4001", "count": 120000}],
                },
            },
        },
    }
    gamedata_const = {
        "dataVersion": "80.0.0",
        "maxLevel": [[30], [30], [40, 55], [45, 60, 70], [50, 70, 80], [50, 80, 90]],
        "characterExpMap": [
            [100] * 49 + [-1] * 41,
            [200] * 79 + [-1] * 11,
            [500] * 89 + [-1],
        ],
        "characterUpgradeCostMap": [
            [30] * 49 + [-1] * 41,
            [60] * 79 + [-1] * 11,
            [100] * 89 + [-1],
        ],
        "evolveGoldCost": [[-1, -1], [-1, -1], [10000, -1], [15000, 60000], [20000, 120000], [30000, 180000]],
    }
    item_table = {
        "items": {
            "4001": {"itemId": "4001", "name": "龙门币", "rarity": "TIER_4", "classifyType": "NONE", "itemType": "GOLD"},
            "2003": {"itemId": "2003", "name": "中级作战记录", "rarity": "TIER_4", "classifyType": "MATERIAL", "itemType": "CARD_EXP"},
            "30012": {"itemId": "30012", "name": "固源岩", "rarity": "TIER_2", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "30013": {"itemId": "30013", "name": "固源岩组", "rarity": "TIER_3", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "30022": {"itemId": "30022", "name": "糖", "rarity": "TIER_2", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "30053": {"itemId": "30053", "name": "酮凝集组", "rarity": "TIER_3", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "30074": {"itemId": "30074", "name": "白马醇", "rarity": "TIER_4", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "30135": {"itemId": "30135", "name": "D32钢", "rarity": "TIER_5", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "30145": {"itemId": "30145", "name": "晶体电子单元", "rarity": "TIER_5", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "31034": {"itemId": "31034", "name": "晶体电路", "rarity": "TIER_4", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "3261": {"itemId": "3261", "name": "医疗芯片", "rarity": "TIER_3", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "3263": {"itemId": "3263", "name": "医疗双芯片", "rarity": "TIER_5", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "3301": {"itemId": "3301", "name": "技巧概要·卷1", "rarity": "TIER_2", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "3302": {"itemId": "3302", "name": "技巧概要·卷2", "rarity": "TIER_3", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "3303": {"itemId": "3303", "name": "技巧概要·卷3", "rarity": "TIER_4", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "mod_unlock_token": {"itemId": "mod_unlock_token", "name": "模组数据块", "rarity": "TIER_5", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "mod_update_token_1": {"itemId": "mod_update_token_1", "name": "数据增补仪", "rarity": "TIER_4", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
            "mod_update_token_2": {"itemId": "mod_update_token_2", "name": "数据增补条", "rarity": "TIER_5", "classifyType": "MATERIAL", "itemType": "MATERIAL"},
        }
    }
    building_data = {
        "workshopFormulas": {
            "10": {
                "formulaId": "10",
                "itemId": "30013",
                "count": 1,
                "goldCost": 200,
                "formulaType": "F_EVOLVE",
                "extraOutcomeRate": 0.1,
                "costs": [{"id": "30012", "count": 5}],
            }
        }
    }
    return {
        "character_table.json": character_table,
        "uniequip_table.json": uniequip_table,
        "gamedata_const.json": gamedata_const,
        "item_table.json": item_table,
        "building_data.json": building_data,
    }


class GameDataTests(unittest.IsolatedAsyncioTestCase):
    def test_normalize_rarity_and_trim_skips_tokens(self) -> None:
        self.assertEqual(normalize_rarity("TIER_6"), 6)
        self.assertEqual(normalize_rarity("TIER_1"), 1)
        self.assertEqual(normalize_rarity(5), 6)
        self.assertEqual(normalize_rarity(0), 1)

        raw = _sample_raw_cn_tables()
        trimmed = trim_raw_gamedata(
            character_table=raw["character_table.json"],
            uniequip_table=raw["uniequip_table.json"],
            gamedata_const=raw["gamedata_const.json"],
            item_table=raw["item_table.json"],
            building_data=raw["building_data.json"],
        )
        self.assertIn("char_003_kalts", trimmed["operators"])
        self.assertNotIn("token_10002_kalts_mon3tr", trimmed["operators"])
        self.assertEqual(trimmed["operators"]["char_003_kalts"]["rarity"], 6)
        self.assertIn("X", trimmed["operators"]["char_003_kalts"]["modules"])
        self.assertEqual(len(trimmed["operators"]["char_003_kalts"]["modules"]), 1)

    async def test_multi_mirror_failover_and_disk_reload(self) -> None:
        raw = _sample_raw_cn_tables()

        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "mirror1.invalid":
                return httpx.Response(503, text="mirror down")
            fname = request.url.path.rsplit("/", 1)[-1]
            if fname in raw:
                return httpx.Response(200, json=raw[fname])
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as td:
            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
                gd = ArknightsGameData(
                    cache_dir=Path(td) / "gd",
                    mirrors=("https://mirror1.invalid/excel", "https://mirror2.valid/excel"),
                    http_client=http_client,
                )
                meta = await gd.refresh()
                self.assertEqual(meta["operator_count"], 1)
                self.assertEqual(meta["data_version"], "80.0.0")
                self.assertIn("mirror2.valid", meta["source_mirror"])

            # Reload strictly from disk with no network
            gd2 = ArknightsGameData(cache_dir=Path(td) / "gd")
            self.assertTrue(gd2.load_from_disk())
            self.assertEqual(gd2.resolve_char_id("凯尔希"), "char_003_kalts")
            self.assertEqual(gd2.resolve_item_id("提纯源岩"), None)
            self.assertEqual(gd2.resolve_item_id("白马醇"), "30074")

    def test_five_stage_incremental_cost_calculator(self) -> None:
        raw = _sample_raw_cn_tables()
        trimmed = trim_raw_gamedata(
            character_table=raw["character_table.json"],
            uniequip_table=raw["uniequip_table.json"],
            gamedata_const=raw["gamedata_const.json"],
            item_table=raw["item_table.json"],
            building_data=raw["building_data.json"],
        )
        gd = ArknightsGameData()
        gd.load_trimmed_data(trimmed)

        # Case 1: E1 Lv50, skill 5/5/5, mod X Lv1 -> E2 Lv60, skill 7/7/10, mod X Lv3
        bd = gd.calculate_operator_cost(
            "凯尔希",
            current={
                "elite": 1,
                "level": 50,
                "main_skill_lvl": 5,
                "skill1": 5,
                "skill2": 5,
                "skill3": 5,
                "unlocked_modules": {"X": 1},
            },
            target={
                "elite": 2,
                "level": 60,
                "skill3": 10,
                "modules": {"X": 3},
            },
        )
        # Stage 1 (Elite): E2 only (NOT E1!), 180k gold + 3263x4 + 30145x4
        self.assertEqual(bd.elite_items["4001"], 180000)
        self.assertEqual(bd.elite_items["3263"], 4)
        self.assertEqual(bd.elite_items["30145"], 4)
        self.assertNotIn("3261", bd.elite_items)

        # Stage 2 (Level): E1 50->80 (30 steps * 200 exp, 60 gold) + E2 1->60 (59 steps * 500 exp, 100 gold)
        expected_exp = 30 * 200 + 59 * 500
        expected_lv_gold = 30 * 60 + 59 * 100
        self.assertEqual(bd.total_exp, expected_exp)
        self.assertEqual(bd.level_items["4001"], expected_lv_gold)
        self.assertEqual(bd.level_items["2003"], math.ceil(expected_exp / 1000))

        # Stage 3 (Common skill 5 -> 7): only lv6 + lv7
        self.assertEqual(bd.common_skill_items["3302"], 8)
        self.assertEqual(bd.common_skill_items["3303"], 8)
        self.assertEqual(bd.common_skill_items["30053"], 4)
        self.assertEqual(bd.common_skill_items["30013"], 5)

        # Stage 4 (Mastery S3 7 -> 10): M1+M2+M3
        self.assertEqual(bd.mastery_items["3303"], 8 + 12 + 15)
        self.assertEqual(bd.mastery_items["30074"], 4)
        self.assertEqual(bd.mastery_items["31034"], 4)
        self.assertEqual(bd.mastery_items["30145"], 6)

        # Stage 5 (Module X 1 -> 3): only Lv2 + Lv3 (skips Lv1!)
        self.assertEqual(bd.module_items["mod_unlock_token"], 8)
        self.assertEqual(bd.module_items["mod_update_token_1"], 60)
        self.assertEqual(bd.module_items["mod_update_token_2"], 20)
        self.assertEqual(bd.module_items["4001"], 220000)
        self.assertNotIn("30135", bd.module_items)

        # Total aggregated LMD & 30145
        self.assertEqual(bd.total_lmd, 180000 + expected_lv_gold + 220000)
        self.assertEqual(bd.total_items["30145"], 4 + 6)

        # Case 2: Lexicographic (elite, level): already E2 Lv1 satisfies E1 Lv80 -> zero cost!
        bd2 = gd.calculate_operator_cost(
            "char_003_kalts",
            current={"elite": 2, "level": 1, "main_skill_lvl": 7, "skill1": 7, "skill2": 7, "skill3": 7},
            target={"elite": 1, "level": 80, "skill1": 7},
        )
        self.assertEqual(bd2.total_items, {})
        self.assertEqual(bd2.total_exp, 0)


if __name__ == "__main__":
    unittest.main()
