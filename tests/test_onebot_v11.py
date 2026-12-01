from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from autoarkknights.bot.onebot_v11 import IncomingQQMessage, OneBotV11Server, parse_onebot_message
from autoarkknights.bot.router import MessageRouter
from autoarkknights.bot.ws_transport import open_ws_client
from autoarkknights.config import AppConfig
from autoarkknights.core.agent import GameAgent
from autoarkknights.core.registry import ToolRegistry
from autoarkknights.core.task_manager import TaskManager
from autoarkknights.core.types import SessionContext
from autoarkknights.games.arknights.plugin import ArknightsPlugin
from autoarkknights.llm.openai_client import OpenAICompatClient


class OneBotV11IntegrationTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_segment_and_cq_formats(self) -> None:
        text1, at1, imgs1 = parse_onebot_message(
            {
                "message": [
                    {"type": "at", "data": {"qq": "99999"}},
                    {"type": "text", "data": {"text": " 看看日志"}},
                    {"type": "image", "data": {"url": "https://img.example/a.png"}},
                ]
            },
            self_id=99999,
        )
        self.assertEqual(text1, "看看日志")
        self.assertTrue(at1)
        self.assertEqual(imgs1, ["https://img.example/a.png"])

        text2, at2, imgs2 = parse_onebot_message(
            {"message": "[CQ:at,qq=99999] 截个图 [CQ:image,url=https://img.example/b.jpg]"},
            self_id=99999,
        )
        self.assertEqual(text2, "截个图")
        self.assertTrue(at2)
        self.assertEqual(imgs2, ["https://img.example/b.jpg"])

    async def test_reverse_ws_auth_whitelist_commands_and_ai_reply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig()
            cfg.llm.api_key = "sk-test"
            cfg.llm.model = "mock-model"
            cfg.onebot.host = "127.0.0.1"
            cfg.onebot.port = 0  # Ephemeral free port
            cfg.onebot.ws_path = "/onebot/v11/ws"
            cfg.onebot.access_token = "super-secret-token"
            cfg.onebot.allowed_users = [123456]
            cfg.onebot.allowed_groups = [777888]
            cfg.onebot.group_require_at = True
            cfg.arknights.mock_mode = True
            cfg.runtime.data_dir = str(root / "data")
            cfg.runtime.screenshot_dir = str(root / "shots")
            cfg.arknights.copilot_cache_dir = str(root / "copilots")
            cfg.ensure_directories()

            def llm_handler(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "收到博士指令！"}}]},
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)) as llm_http:
                registry = ToolRegistry()
                task_mgr = TaskManager()
                ark = ArknightsPlugin(cfg, task_mgr)
                registry.register_plugin(ark)
                agent = GameAgent(cfg.llm, OpenAICompatClient(cfg.llm, http_client=llm_http), registry)
                router = MessageRouter(cfg, agent, registry, task_mgr, arknights_plugin=ark)

                server_box: list[OneBotV11Server] = []

                async def _on_msg(msg: IncomingQQMessage) -> None:
                    srv = server_box[0]
                    ctx = SessionContext(session_id=msg.session_id, user_id=msg.user_id, group_id=msg.group_id)
                    reply = await router.process(msg.text, ctx)
                    await srv.send_reply(msg, reply.text, images=reply.images)

                server = OneBotV11Server(cfg.onebot, on_message=_on_msg, prefer_stdlib_ws=True)
                server_box.append(server)
                await server.start()
                port = server.bound_port

                try:
                    # 1. Invalid token must be rejected
                    with self.assertRaises(ConnectionRefusedError):
                        await open_ws_client("127.0.0.1", port, path="/onebot/v11/ws?access_token=wrong")

                    # 2. Wrong path must be rejected
                    with self.assertRaises(ConnectionRefusedError):
                        await open_ws_client(
                            "127.0.0.1",
                            port,
                            path="/wrong/path",
                            headers={"Authorization": "Bearer super-secret-token"},
                        )

                    # 3. Valid connection via Bearer token
                    client = await open_ws_client(
                        "127.0.0.1",
                        port,
                        path="/onebot/v11/ws",
                        headers={"Authorization": "Bearer super-secret-token", "X-Self-ID": "999999"},
                    )
                    try:
                        # 3a. Unauthorized user should produce no outbound action
                        await client.send_text(
                            json.dumps(
                                {
                                    "post_type": "message",
                                    "message_type": "private",
                                    "self_id": 999999,
                                    "user_id": 555555,
                                    "message": "/help",
                                }
                            )
                        )
                        with self.assertRaises(asyncio.TimeoutError):
                            await asyncio.wait_for(client.recv_text(), timeout=0.25)

                        # 3b. Authorized private /shot command returns text + base64 image
                        await client.send_text(
                            json.dumps(
                                {
                                    "post_type": "message",
                                    "message_type": "private",
                                    "self_id": 999999,
                                    "user_id": 123456,
                                    "message": [{"type": "text", "data": {"text": "/shot"}}],
                                }
                            )
                        )
                        outbound_raw = await asyncio.wait_for(client.recv_text(), timeout=3.0)
                        outbound = json.loads(outbound_raw)
                        self.assertEqual(outbound["action"], "send_private_msg")
                        self.assertEqual(outbound["params"]["user_id"], 123456)
                        segs = outbound["params"]["message"]
                        self.assertTrue(any(s["type"] == "image" and s["data"]["file"].startswith("base64://") for s in segs))
                        # Acknowledge echo
                        await client.send_text(json.dumps({"status": "ok", "retcode": 0, "echo": outbound["echo"]}))

                        # 3c. Group message without @ is ignored; with @ triggers AI reply
                        await client.send_text(
                            json.dumps(
                                {
                                    "post_type": "message",
                                    "message_type": "group",
                                    "self_id": 999999,
                                    "group_id": 777888,
                                    "user_id": 123456,
                                    "message": "随便聊聊",
                                }
                            )
                        )
                        with self.assertRaises(asyncio.TimeoutError):
                            await asyncio.wait_for(client.recv_text(), timeout=0.25)

                        await client.send_text(
                            json.dumps(
                                {
                                    "post_type": "message",
                                    "message_type": "group",
                                    "self_id": 999999,
                                    "group_id": 777888,
                                    "user_id": 123456,
                                    "message": [
                                        {"type": "at", "data": {"qq": "999999"}},
                                        {"type": "text", "data": {"text": " 帮我看看状态"}},
                                    ],
                                }
                            )
                        )
                        grp_raw = await asyncio.wait_for(client.recv_text(), timeout=3.0)
                        grp_out = json.loads(grp_raw)
                        self.assertEqual(grp_out["action"], "send_group_msg")
                        self.assertEqual(grp_out["params"]["group_id"], 777888)
                        self.assertEqual(grp_out["params"]["message"][0]["data"]["text"], "收到博士指令！")
                        await client.send_text(json.dumps({"status": "ok", "retcode": 0, "echo": grp_out["echo"]}))
                    finally:
                        await client.close()
                finally:
                    await server.stop()


if __name__ == "__main__":
    unittest.main()
