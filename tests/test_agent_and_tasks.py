from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from autoarkknights.config import AppConfig
from autoarkknights.core.agent import GameAgent
from autoarkknights.core.registry import ToolRegistry
from autoarkknights.core.session import ConversationSession
from autoarkknights.core.task_manager import TaskManager, TaskStatus
from autoarkknights.core.types import ImageAttachment, SessionContext
from autoarkknights.games.arknights.plugin import ArknightsPlugin
from autoarkknights.games.arknights.prts import PRTSCopilotClient
from autoarkknights.llm.openai_client import OpenAICompatClient


class AgentAndTaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_image_folding_and_tool_boundary_trim(self) -> None:
        sess = ConversationSession("private:1")
        for idx in range(4):
            sess.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"msg {idx}"},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,IMG{idx}"}},
                    ],
                }
            )
            sess.append({"role": "assistant", "content": f"ok {idx}"})

        built = sess.build_llm_messages("SYS", max_messages=30, max_images=2)
        image_blocks = [
            part
            for m in built
            if isinstance(m.get("content"), list)
            for part in m["content"]
            if isinstance(part, dict) and part.get("type") == "image_url"
        ]
        self.assertEqual(len(image_blocks), 2)
        self.assertIn("IMG2", image_blocks[0]["image_url"]["url"])
        self.assertIn("IMG3", image_blocks[1]["image_url"]["url"])

        # Verify trimming never starts on an orphaned tool message
        sess2 = ConversationSession("private:2")
        sess2.append({"role": "user", "content": "u1"})
        sess2.append({"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}]})
        sess2.append({"role": "tool", "tool_call_id": "c1", "name": "x", "content": "res1"})
        sess2.append({"role": "assistant", "content": "a1"})
        sess2.append({"role": "user", "content": "u2"})
        sess2.append({"role": "assistant", "content": "a2"})
        built2 = sess2.build_llm_messages("SYS", max_messages=3, max_images=2)
        self.assertEqual(built2[1]["role"], "user")
        self.assertEqual(built2[1]["content"], "u2")

    async def test_multimodal_agent_copilot_flow_and_notifications(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig()
            cfg.llm.api_key = "sk-mock"
            cfg.llm.model = "mock-vision-model"
            cfg.arknights.mock_mode = True
            cfg.arknights.maa_dir = str(root / "maa")
            cfg.arknights.copilot_cache_dir = str(root / "copilots")
            cfg.runtime.data_dir = str(root / "data")
            cfg.runtime.screenshot_dir = str(root / "shots")
            cfg.ensure_directories()

            # Mock PRTS API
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

            # Mock OpenAI Chat Completions (3 turns: screen_capture -> run_copilot -> final answer)
            llm_calls: list[dict[str, Any]] = []

            def llm_handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                llm_calls.append(body)
                step = len(llm_calls)
                if step == 1:
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "call_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "screen_capture",
                                                    "arguments": json.dumps({"include_image": True, "draw_grid": True, "send_to_qq": True}),
                                                },
                                            }
                                        ],
                                    },
                                }
                            ]
                        },
                    )
                if step == 2:
                    # Verify screenshot was injected as image_url in the observation turn
                    has_img = any(
                        isinstance(m.get("content"), list)
                        and any(p.get("type") == "image_url" for p in m["content"])
                        for m in body["messages"]
                    )
                    self.assertTrue(has_img, "Expected screen_capture image_url to be injected for VLM")
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "call_2",
                                                "type": "function",
                                                "function": {
                                                    "name": "arknights_run_copilot",
                                                    "arguments": json.dumps({"copilot_id": 73244, "stage_label": "OS-10"}),
                                                },
                                            }
                                        ],
                                    },
                                }
                            ]
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": "已确认画面并启动 OS-10 抄作业，打完发截图给你！",
                                },
                            }
                        ]
                    },
                )

            async with (
                httpx.AsyncClient(transport=httpx.MockTransport(prts_handler)) as prts_http,
                httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)) as llm_http,
            ):
                task_mgr = TaskManager()
                registry = ToolRegistry()
                prts_client = PRTSCopilotClient(
                    cache_dir=cfg.arknights.copilot_cache_dir,
                    maa_dir=cfg.arknights.maa_dir,
                    http_client=prts_http,
                )
                plugin = ArknightsPlugin(config=cfg, task_manager=task_mgr, prts=prts_client)
                registry.register_plugin(plugin)

                llm_client = OpenAICompatClient(cfg.llm, http_client=llm_http)
                agent = GameAgent(cfg.llm, llm_client, registry)

                notifications: list[tuple[str, int]] = []
                done_evt = asyncio.Event()

                async def _notify(text: str, images: list[ImageAttachment]) -> None:
                    notifications.append((text, len(images)))
                    done_evt.set()

                ctx = SessionContext(session_id="private:888", user_id=888, notify_callback=_notify)
                reply = await agent.handle_message("帮我截个图并用作业 73244 打 OS-10", ctx)

                self.assertEqual(reply.tool_calls_used, 2)
                self.assertIn("OS-10", reply.text)
                self.assertEqual(len(reply.images), 1)

                # Wait for background mock MaaCore task to finish and push completion screenshot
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
