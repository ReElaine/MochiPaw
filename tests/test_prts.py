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


if __name__ == "__main__":
    unittest.main()
