from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from mochipaw.config import AppConfig
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager, TaskStatus
from mochipaw.core.types import ImageAttachment, SessionContext
from mochipaw.games.arknights.plugin import ArknightsPlugin
from mochipaw.games.arknights.prts import PRTSCopilotClient


class TasksAndCopilotFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_registry_copilot_flow_and_background_notifications(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig()
            cfg.arknights.mock_mode = True
            cfg.arknights.maa_dir = str(root / "maa")
            cfg.arknights.copilot_cache_dir = str(root / "copilots")
            cfg.runtime.data_dir = str(root / "data")
            cfg.runtime.screenshot_dir = str(root / "shots")
            cfg.ensure_directories()

            sample_copilot = {
                "stage_name": "act46side_10",
                "doc": {"title": "OS-10 测试作业", "details": "稳过"},
                "opers": [{"name": "维什戴尔"}],
                "actions": [{"type": "Deploy", "name": "维什戴尔", "location": [3, 3], "direction": "Right"}],
            }

            def prts_handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/copilot/get/73244":
                    return httpx.Response(
                        200,
                        json={"status_code": 200, "data": {"id": 73244, "content": json.dumps(sample_copilot)}},
                    )
                return httpx.Response(404)

            async with httpx.AsyncClient(transport=httpx.MockTransport(prts_handler)) as prts_http:
                task_mgr = TaskManager()
                registry = ToolRegistry()
                prts_client = PRTSCopilotClient(
                    cache_dir=cfg.arknights.copilot_cache_dir,
                    maa_dir=cfg.arknights.maa_dir,
                    http_client=prts_http,
                )
                plugin = ArknightsPlugin(config=cfg, task_manager=task_mgr, prts=prts_client)
                registry.register_plugin(plugin)

                notifications: list[tuple[str, int]] = []
                done_evt = asyncio.Event()

                async def _notify(text: str, images: list[ImageAttachment]) -> None:
                    notifications.append((text, len(images)))
                    done_evt.set()

                ctx = SessionContext(session_id="private:888", user_id=888, notify_callback=_notify)

                cap_res = await registry.execute(
                    "screen_capture",
                    {"include_image": True, "draw_grid": True, "send_to_qq": True},
                    ctx,
                )
                self.assertFalse(cap_res.is_error)
                self.assertEqual(len(cap_res.images_for_llm), 1)
                self.assertEqual(len(cap_res.images_for_user), 1)

                run_res = await registry.execute(
                    "arknights_copilot",
                    {"action": "run", "copilot_id": 73244, "stage_label": "OS-10"},
                    ctx,
                )
                self.assertFalse(run_res.is_error)

                await asyncio.wait_for(done_evt.wait(), timeout=5.0)
                self.assertTrue(any("OS-10" in text and img_cnt == 1 for text, img_cnt in notifications))

                recent = task_mgr.list_recent(limit=2)
                self.assertEqual(recent[0]["status"], TaskStatus.SUCCEEDED.value)

    async def test_exclusive_task_lock_and_cancel(self) -> None:
        mgr = TaskManager()
        ctx = SessionContext(session_id="private:1", user_id=1)
        started = asyncio.Event()

        async def _slow_runner(rec: Any, cancel_ev: asyncio.Event) -> str:
            started.set()
            await cancel_ev.wait()
            return "stopped cleanly"

        rec = mgr.start_background_task("long-job", _slow_runner, ctx, exclusive=True)
        await asyncio.wait_for(started.wait(), timeout=2.0)

        with self.assertRaises(RuntimeError):
            mgr.start_background_task("second-job", _slow_runner, ctx, exclusive=True)

        ok, msg = await mgr.cancel_task(rec.task_id)
        self.assertTrue(ok)
        self.assertIn(rec.task_id, msg)
        self.assertEqual(mgr.get(rec.task_id).status, TaskStatus.CANCELLED)  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
