from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import httpx

from autoarkknights.games.arknights.prts import PRTSCopilotClient


class PRTSClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_stage_resolution_search_and_download(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "maa"
            (maa_dir / "resource").mkdir(parents=True)
            (maa_dir / "resource" / "stages.json").write_text(
                json.dumps(
                    {
                        "act46side_10": {"code": "OS-10", "name": "终幕"},
                        "act46side_ex01": {"code": "OS-EX-1", "name": "突袭一"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            sample_copilot = {
                "stage_name": "act46side_10",
                "doc": {"title": "OS-10 稳健双核挂机", "details": "维什戴尔+塞雷娅稳定挂机"},
                "opers": [{"name": "维什戴尔", "skill": 3, "skill_usage": 1}],
                "groups": [{"name": "任意奶盾"}],
                "actions": [{"type": "Deploy", "name": "维什戴尔", "location": [4, 4], "direction": "Right"}],
            }

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/copilot/query":
                    self.assertEqual(request.url.params.get("levelKeyword"), "act46side_10")
                    return httpx.Response(
                        200,
                        json={
                            "status_code": 200,
                            "data": {
                                "total": 2,
                                "data": [
                                    {
                                        "id": 73244,
                                        "available": True,
                                        "views": 12500,
                                        "rating_level": 9.8,
                                        "content": json.dumps(sample_copilot, ensure_ascii=False),
                                    },
                                    {
                                        "id": 99999,
                                        "available": False,
                                        "views": 10,
                                        "rating_level": 1.0,
                                        "content": "{}",
                                    },
                                ],
                            },
                        },
                    )
                if request.url.path == "/copilot/get/73244":
                    return httpx.Response(
                        200,
                        json={
                            "status_code": 200,
                            "data": {"id": 73244, "content": json.dumps(sample_copilot, ensure_ascii=False)},
                        },
                    )
                return httpx.Response(404, json={"status_code": 404})

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                client = PRTSCopilotClient(
                    cache_dir=root / "copilots",
                    maa_dir=maa_dir,
                    http_client=http_client,
                )

                self.assertEqual(client.resolve_stage_keyword("os-10"), "act46side_10")
                search_res = await client.search("OS-10", limit=5)
                self.assertEqual(search_res["resolved_stage_id"], "act46side_10")
                self.assertEqual(len(search_res["results"]), 1)
                self.assertEqual(search_res["results"][0]["id"], 73244)
                self.assertEqual(search_res["results"][0]["operators"], ["维什戴尔"])

                dl = await client.download(73244, expected_stage="OS-10")
                saved = Path(dl["file_path"])
                self.assertTrue(saved.is_file())
                # Ensure UTF-8 without BOM
                self.assertFalse(saved.read_bytes().startswith(b"\xef\xbb\xbf"))
                self.assertEqual(dl["action_count"], 1)

                with self.assertRaises(ValueError):
                    await client.download(73244, expected_stage="OS-EX-1")

    async def test_rerun_rep_suffix_fallback_and_unfiltered_catalog_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "maa"
            (maa_dir / "resource").mkdir(parents=True)
            # Simulate real rerun stages.json where OS-10 maps to act46side_10_rep
            (maa_dir / "resource" / "stages.json").write_text(
                json.dumps(
                    {
                        "act46side_10_rep": {"code": "OS-10", "name": "终幕复刻"},
                        "act99side_99_rep": {"code": "XX-99", "name": "不存在关卡"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            sample_os10 = {
                "stage_name": "act46side_10",
                "doc": {"title": "OS-10 复刻可用作业", "details": "稳过"},
                "opers": [{"name": "维什戴尔"}],
                "actions": [{"type": "Deploy", "name": "维什戴尔", "location": [4, 4], "direction": "Right"}],
            }
            unrelated_hot = {
                "stage_name": "act17side_08",
                "doc": {"title": "无关热榜作业", "details": "保全派驻"},
                "opers": [],
                "actions": [{"type": "Deploy"}],
            }

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/copilot/query":
                    kw = request.url.params.get("levelKeyword")
                    if kw == "act46side_10":
                        return httpx.Response(
                            200,
                            json={
                                "status_code": 200,
                                "data": {
                                    "total": 36,
                                    "data": [
                                        {
                                            "id": 110500,
                                            "available": True,
                                            "views": 9000,
                                            "rating_level": 9.9,
                                            "content": json.dumps(sample_os10, ensure_ascii=False),
                                        }
                                    ],
                                },
                            },
                        )
                    # Simulate PRTS silently returning the entire 45195-item catalog on unrecognized keywords
                    return httpx.Response(
                        200,
                        json={
                            "status_code": 200,
                            "data": {
                                "total": 45195,
                                "data": [
                                    {
                                        "id": 1,
                                        "available": True,
                                        "views": 999999,
                                        "rating_level": 10.0,
                                        "content": json.dumps(unrelated_hot, ensure_ascii=False),
                                    }
                                ],
                            },
                        },
                    )
                if request.url.path == "/copilot/get/110500":
                    return httpx.Response(
                        200,
                        json={
                            "status_code": 200,
                            "data": {"id": 110500, "content": json.dumps(sample_os10, ensure_ascii=False)},
                        },
                    )
                return httpx.Response(404)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                client = PRTSCopilotClient(
                    cache_dir=root / "copilots",
                    maa_dir=maa_dir,
                    http_client=http_client,
                )

                # 1. OS-10 -> strips _rep to act46side_10 and gets the 36 real copilots
                res = await client.search("OS-10")
                self.assertTrue(res["filter_applied"])
                self.assertEqual(res["resolved_stage_id"], "act46side_10")
                self.assertEqual(res["total"], 36)
                self.assertEqual(len(res["results"]), 1)
                self.assertEqual(res["results"][0]["id"], 110500)

                # 2. Download with expected_stage="OS-10" succeeds even though stages.json has _rep and job has act46side_10
                dl = await client.download(110500, expected_stage="OS-10")
                self.assertEqual(dl["stage_name"], "act46side_10")

                # 3. Unknown stage where upstream returns 45195 unrelated hot items is caught and filtered out!
                res_unknown = await client.search("XX-99")
                self.assertFalse(res_unknown["filter_applied"])
                self.assertEqual(res_unknown["results"], [])
                self.assertIn("warning", res_unknown)

    async def test_prts_level_catalog_ex_s_h_hard_mode_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "maa"
            (maa_dir / "resource").mkdir(parents=True)
            # Simulate real MAA stages.json (Penguin Stats drop table ONLY — NO EX / S / H stages!)
            (maa_dir / "resource" / "stages.json").write_text(
                json.dumps(
                    {
                        "act46side_10_rep": {"code": "OS-10", "name": "耶拉冈德在上"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Simulate real /arknights/level where #f# can appear BEFORE normal stage_id, and H/Main stages have （标准）/（磨难）
            prts_levels = [
                {"stage_id": "act46side_ex01#f#", "cat_three": "OS-EX-1", "name": "饮净水"},
                {"stage_id": "act46side_ex01", "cat_three": "OS-EX-1", "name": "饮净水"},
                {"stage_id": "act46side_ex08#f#", "cat_three": "OS-EX-8", "name": "以人的名"},
                {"stage_id": "act46side_ex08", "cat_three": "OS-EX-8", "name": "以人的名"},
                {"stage_id": "act46side_s01#f#", "cat_three": "OS-S-1", "name": "打雪仗"},
                {"stage_id": "act46side_s01", "cat_three": "OS-S-1", "name": "打雪仗"},
                {"stage_id": "hard_12-04", "cat_three": "H12-4（标准）", "name": "惊霆行动-4"},
                {"stage_id": "tough_12-04", "cat_three": "12-4（磨难）", "name": "前夜"},
                {"stage_id": "main_12-04", "cat_three": "12-4（标准）", "name": "前夜"},
            ]

            ex1_copilot = {
                "stage_name": "act46side_ex01",
                "difficulty": 3,
                "doc": {"title": "OS-EX-1 饮净水 一摆到底", "details": "普通突袭通用"},
                "opers": [{"name": "维什戴尔"}],
                "actions": [{"type": "Deploy", "name": "维什戴尔", "location": [4, 4], "direction": "Right"}],
            }
            ex8_normal_only = {
                "stage_name": "act46side_ex08",
                "difficulty": 1,
                "doc": {"title": "OS-EX-8 仅普通", "details": "仅普通"},
                "opers": [{"name": "棘刺"}],
                "actions": [{"type": "Deploy"}],
            }
            ex8_both = {
                "stage_name": "act46side_ex08",
                "difficulty": 3,
                "doc": {"title": "OS-EX-8 普通+突袭通用", "details": "双通"},
                "opers": [{"name": "玛恩纳"}],
                "actions": [{"type": "Deploy"}],
            }
            h12_copilot = {
                "stage_name": "hard_12-04",
                "doc": {"title": "H12-4 稳过", "details": "低配"},
                "opers": [{"name": "塞雷娅"}],
                "actions": [{"type": "Deploy"}],
            }

            level_hits = {"count": 0}

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/arknights/level":
                    level_hits["count"] += 1
                    return httpx.Response(200, json={"status_code": 200, "data": prts_levels})
                if request.url.path == "/copilot/query":
                    kw = request.url.params.get("levelKeyword")
                    if kw == "act46side_ex01":
                        return httpx.Response(
                            200,
                            json={
                                "status_code": 200,
                                "data": {
                                    "total": 26,
                                    "data": [
                                        {
                                            "id": 74469,
                                            "available": True,
                                            "views": 8000,
                                            "rating_level": 9.5,
                                            "content": json.dumps(ex1_copilot, ensure_ascii=False),
                                        }
                                    ],
                                },
                            },
                        )
                    if kw == "act46side_ex08":
                        return httpx.Response(
                            200,
                            json={
                                "status_code": 200,
                                "data": {
                                    "total": 68,
                                    "data": [
                                        {
                                            "id": 74501,
                                            "available": True,
                                            "views": 9999,
                                            "rating_level": 9.0,
                                            "content": json.dumps(ex8_normal_only, ensure_ascii=False),
                                        },
                                        {
                                            "id": 74578,
                                            "available": True,
                                            "views": 7000,
                                            "rating_level": 9.8,
                                            "content": json.dumps(ex8_both, ensure_ascii=False),
                                        },
                                    ],
                                },
                            },
                        )
                    if kw == "hard_12-04":
                        return httpx.Response(
                            200,
                            json={
                                "status_code": 200,
                                "data": {
                                    "total": 50,
                                    "data": [
                                        {
                                            "id": 30365,
                                            "available": True,
                                            "views": 5000,
                                            "rating_level": 9.2,
                                            "content": json.dumps(h12_copilot, ensure_ascii=False),
                                        }
                                    ],
                                },
                            },
                        )
                    return httpx.Response(200, json={"status_code": 200, "data": {"total": 45186, "data": []}})
                if request.url.path == "/copilot/get/74469":
                    return httpx.Response(
                        200,
                        json={"status_code": 200, "data": {"id": 74469, "content": json.dumps(ex1_copilot, ensure_ascii=False)}},
                    )
                if request.url.path == "/copilot/get/74578":
                    return httpx.Response(
                        200,
                        json={"status_code": 200, "data": {"id": 74578, "content": json.dumps(ex8_both, ensure_ascii=False)}},
                    )
                return httpx.Response(404)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                cache_dir = root / "copilots"
                client = PRTSCopilotClient(cache_dir=cache_dir, maa_dir=maa_dir, http_client=http_client)

                # 1. OS-EX-1 (missing from stages.json) resolves via /arknights/level to base act46side_ex01 (not #f#)
                res_ex1 = await client.search("OS-EX-1")
                self.assertTrue(res_ex1["filter_applied"])
                self.assertEqual(res_ex1["resolved_stage_id"], "act46side_ex01")
                self.assertEqual(res_ex1["total"], 26)
                self.assertEqual(res_ex1["results"][0]["difficulty"], "普通+突袭")
                self.assertTrue((cache_dir / "prts_levels.json").is_file())

                # 2. Download EX copilot with expected_stage="OS-EX-1" or "OS-EX-1 突袭"
                dl_ex1 = await client.download(74469, expected_stage="OS-EX-1")
                self.assertEqual(dl_ex1["stage_name"], "act46side_ex01")
                self.assertEqual(dl_ex1["difficulty"], "普通+突袭")

                # 3. Querying "OS-EX-8 突袭" ranks 普通+突袭 (#74578) ahead of 仅普通 (#74501)
                res_ex8_hard = await client.search("OS-EX-8 突袭")
                self.assertTrue(res_ex8_hard["filter_applied"])
                self.assertEqual(res_ex8_hard["resolved_stage_id"], "act46side_ex08")
                self.assertEqual(res_ex8_hard["results"][0]["id"], 74578)
                self.assertEqual(res_ex8_hard["results"][0]["difficulty"], "普通+突袭")
                dl_ex8 = await client.download(74578, expected_stage="OS-EX-8 突袭")
                self.assertEqual(dl_ex8["stage_name"], "act46side_ex08")

                # 4. H12-4 matches H12-4（标准） -> hard_12-04; 12-4 vs 12-4 磨难 distinguish properly
                res_h12 = await client.search("H12-4")
                self.assertTrue(res_h12["filter_applied"])
                self.assertEqual(res_h12["resolved_stage_id"], "hard_12-04")
                self.assertEqual(client.resolve_stage_keyword("12-4"), "main_12-04")
                self.assertEqual(client.resolve_stage_keyword("12-4 磨难"), "tough_12-04")
                self.assertEqual(client.resolve_stage_keyword("OS-S-1"), "act46side_s01")
                # Chinese stage name fallback
                self.assertEqual(client.resolve_stage_keyword("以人的名"), "act46side_ex08")

                # 5. A fresh client instance reuses fresh disk cache without calling /arknights/level again
                self.assertEqual(level_hits["count"], 1)
                client2 = PRTSCopilotClient(cache_dir=cache_dir, maa_dir=maa_dir, http_client=http_client)
                res_cached = await client2.search("OS-EX-1")
                self.assertTrue(res_cached["filter_applied"])
                self.assertEqual(level_hits["count"], 1)

    async def test_cross_activity_duplicate_stage_code_disambiguation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            maa_dir = root / "maa"
            (maa_dir / "resource").mkdir(parents=True)

            # Put older event act1dp_s01 BEFORE newer SideStory act56side_01 to verify priority sorting!
            prts_levels = [
                {"stage_id": "act1dp_s01", "cat_one": "活动关卡", "cat_two": "逐影集趣", "cat_three": "DS-1", "name": "午间休息！"},
                {"stage_id": "act56side_01", "cat_one": "活动关卡", "cat_two": "星星不愿入睡", "cat_three": "DS-1", "name": "小仙女"},
            ]

            new_copilot = {
                "stage_name": "act56side_01",
                "doc": {"title": "星星不愿入睡 - DS-1 - 小仙女", "details": "稳过"},
                "opers": [{"name": "维什戴尔"}],
                "actions": [{"type": "Deploy"}],
            }
            old_copilot = {
                "stage_name": "act1dp_s01",
                "doc": {"title": "逐影集趣 - DS-1", "details": "老活动"},
                "opers": [{"name": "棘刺"}],
                "actions": [{"type": "Deploy"}],
            }

            state = {"empty_new_event": False}

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/arknights/level":
                    return httpx.Response(200, json={"status_code": 200, "data": prts_levels})
                if request.url.path == "/copilot/query":
                    kw = request.url.params.get("levelKeyword")
                    if kw == "act56side_01":
                        if state["empty_new_event"]:
                            return httpx.Response(200, json={"status_code": 200, "data": {"total": 0, "data": []}})
                        return httpx.Response(
                            200,
                            json={
                                "status_code": 200,
                                "data": {
                                    "total": 9,
                                    "data": [{"id": 111128, "available": True, "views": 500, "rating_level": 9.5, "content": json.dumps(new_copilot, ensure_ascii=False)}],
                                },
                            },
                        )
                    if kw == "act1dp_s01":
                        return httpx.Response(
                            200,
                            json={
                                "status_code": 200,
                                "data": {
                                    "total": 2,
                                    "data": [{"id": 103219, "available": True, "views": 200, "rating_level": 9.0, "content": json.dumps(old_copilot, ensure_ascii=False)}],
                                },
                            },
                        )
                    return httpx.Response(200, json={"status_code": 200, "data": {"total": 45186, "data": []}})
                return httpx.Response(404)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                client = PRTSCopilotClient(cache_dir=root / "copilots", maa_dir=maa_dir, http_client=http_client)

                # 1. Newer event act56side_01 wins over act1dp_s01 even without version.json
                res = await client.search("DS-1")
                self.assertTrue(res["filter_applied"])
                self.assertEqual(res["resolved_stage_id"], "act56side_01")
                self.assertEqual(res["resolved_activity"], "星星不愿入睡")
                self.assertEqual(res["results"][0]["id"], 111128)
                self.assertEqual(len(res["other_matching_stages"]), 1)
                self.assertEqual(res["other_matching_stages"][0]["stage_id"], "act1dp_s01")

                # 2. Even if new event has 0 copilots so far, NEVER silently fall back to older unrelated activity act1dp_s01!
                state["empty_new_event"] = True
                res_empty = await client.search("DS-1")
                self.assertTrue(res_empty["filter_applied"])
                self.assertEqual(res_empty["resolved_stage_id"], "act56side_01")
                self.assertEqual(res_empty["results"], [])
                state["empty_new_event"] = False

                # 3. Explicit activity parameter selects the requested event
                res_old = await client.search("DS-1", activity="逐影集趣")
                self.assertEqual(res_old["resolved_stage_id"], "act1dp_s01")
                self.assertEqual(res_old["resolved_activity"], "逐影集趣")
                self.assertEqual(res_old["results"][0]["id"], 103219)

                # 4. MAA resource/version.json active activity takes #1 priority
                (maa_dir / "resource" / "version.json").write_text(
                    json.dumps({"activity": {"name": "逐影集趣"}, "last_updated": "2026-12-02 05:32:04.000"}, ensure_ascii=False),
                    encoding="utf-8",
                )
                client.invalidate_cache(reset_prts_levels=False)
                res_active = await client.search("DS-1")
                self.assertEqual(res_active["resolved_stage_id"], "act1dp_s01")


if __name__ == "__main__":
    unittest.main()
