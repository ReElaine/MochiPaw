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


if __name__ == "__main__":
    unittest.main()
