from __future__ import annotations

import asyncio
import http.client
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mochipaw.bot.qq_markdown import (
    _normalize_emoji_cluster,
    _tokenize_inline,
    render_markdown_card_png,
)
from mochipaw.bot.qq_official import OfficialQQMessage, QQOfficialBotClient
from mochipaw.config import ArknightsConfig, QQOfficialConfig, load_config
from mochipaw.core.registry import ToolRegistry, ToolSpec
from mochipaw.core.types import SessionContext, ToolResult
from mochipaw.games.emulator.system_info import get_system_time_and_schedule
from mochipaw.mcp.server import MCPProtocolHandler, StreamableHTTPMCPServer
from mochipaw.room.hub import RoomHTTPServer, RoomHub
from mochipaw.room.store import RoomStore


class SecurityFailClosedTests(unittest.IsolatedAsyncioTestCase):
    async def test_c2c_empty_allowlist_is_fail_closed_and_notifies_once(self) -> None:
        received: list[OfficialQQMessage] = []
        sent_notices: list[tuple[str, str]] = []

        async def _on_msg(msg: OfficialQQMessage) -> None:
            received.append(msg)

        client = QQOfficialBotClient(
            QQOfficialConfig(allowed_openids=[]),
            on_message=_on_msg,
        )

        async def _fake_send_text(openid: str, text: str, **kwargs: object) -> dict[str, object]:
            sent_notices.append((openid, text))
            return {"id": "m_notice"}

        client.send_c2c_text = _fake_send_text  # type: ignore[method-assign]

        # First message from stranger while allowlist is empty -> refused + single notice with openid
        await client._handle_dispatch(
            "C2C_MESSAGE_CREATE",
            {
                "id": "m1",
                "content": "帮我执行命令",
                "author": {"user_openid": "STRANGER_OPENID_1"},
            },
        )
        await asyncio.sleep(0.05)
        self.assertEqual(len(received), 0)
        self.assertEqual(len(sent_notices), 1)
        self.assertEqual(sent_notices[0][0], "STRANGER_OPENID_1")
        self.assertIn("STRANGER_OPENID_1", sent_notices[0][1])
        self.assertIn("allowed_openids", sent_notices[0][1])

        # Second message from same openid -> refused silently (no spam)
        await client._handle_dispatch(
            "C2C_MESSAGE_CREATE",
            {
                "id": "m2",
                "content": "再来一次",
                "author": {"user_openid": "STRANGER_OPENID_1"},
            },
        )
        await asyncio.sleep(0.05)
        self.assertEqual(len(received), 0)
        self.assertEqual(len(sent_notices), 1)

    async def test_group_empty_allowlist_is_fail_closed(self) -> None:
        received: list[OfficialQQMessage] = []

        async def _on_msg(msg: OfficialQQMessage) -> None:
            received.append(msg)

        client = QQOfficialBotClient(
            QQOfficialConfig(group_enabled=True, allowed_group_openids=[], group_require_mention=False),
            on_message=_on_msg,
        )
        await client._handle_dispatch(
            "GROUP_MESSAGE_CREATE",
            {"id": "gm1", "group_openid": "G_UNLISTED", "content": "大家好", "author": {"member_openid": "U1"}},
        )
        await client._handle_dispatch(
            "GROUP_AT_MESSAGE_CREATE",
            {"id": "gm2", "group_openid": "G_UNLISTED", "content": "<@!X> 执行任务", "author": {"member_openid": "U1"}},
        )
        await asyncio.sleep(0.05)
        self.assertEqual(len(received), 0)


class LocalHTTPServerSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_http_blocks_cross_origin_enforces_token_and_body_limits(self) -> None:
        reg = ToolRegistry()

        async def _ping(_args: dict[str, object], _ctx: SessionContext) -> ToolResult:
            return ToolResult(output={"pong": True})

        reg.register(
            ToolSpec(
                name="ping",
                description="ping test",
                parameters={"type": "object", "properties": {}, "required": []},
                handler=_ping,
            )
        )
        handler = MCPProtocolHandler(registry=reg)
        srv = StreamableHTTPMCPServer(handler=handler, host="127.0.0.1", port=0, auth_token="secret-mcp-tok")
        await srv.start()
        try:
            assert srv.bound_port > 0
            port = srv.bound_port

            def _req(method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    hdrs = {k.lower(): v for k, v in resp.getheaders()}
                    return resp.status, hdrs, resp.read()
                finally:
                    conn.close()

            # 1. Cross-origin POST with Origin header -> 403, no ACAO header
            st, hdrs, _ = await asyncio.to_thread(
                _req,
                "POST",
                "/mcp",
                {
                    "Origin": "https://evil.example",
                    "Authorization": "Bearer secret-mcp-tok",
                    "Content-Type": "application/json",
                },
                b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            )
            self.assertEqual(st, 403)
            self.assertNotIn("access-control-allow-origin", hdrs)

            # 2. Cross-origin OPTIONS preflight -> 403, no ACAO header
            st, hdrs, _ = await asyncio.to_thread(
                _req,
                "OPTIONS",
                "/mcp",
                {"Origin": "https://evil.example"},
            )
            self.assertEqual(st, 403)
            self.assertNotIn("access-control-allow-origin", hdrs)

            # 3. Wrong Bearer token -> 401
            st, hdrs, _ = await asyncio.to_thread(
                _req,
                "POST",
                "/mcp",
                {"Authorization": "Bearer wrong-tok", "Content-Type": "application/json"},
                b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            )
            self.assertEqual(st, 401)
            self.assertNotIn("access-control-allow-origin", hdrs)

            # 4. Valid local request (no Origin, right Bearer) -> 200 + nosniff + no ACAO
            st, hdrs, raw = await asyncio.to_thread(
                _req,
                "POST",
                "/mcp",
                {"Authorization": "Bearer secret-mcp-tok", "Content-Type": "application/json"},
                b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertNotIn("access-control-allow-origin", hdrs)
            data = json.loads(raw.decode("utf-8"))
            self.assertEqual(data["result"]["tools"][0]["name"], "ping")

            # 5. Oversized Content-Length (> 16 MiB) -> 413
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(
                    (
                        "POST /mcp HTTP/1.1\r\n"
                        "Host: 127.0.0.1\r\n"
                        "Authorization: Bearer secret-mcp-tok\r\n"
                        "Content-Length: 99999999\r\n\r\n"
                    ).encode("ascii")
                )
                await writer.drain()
                head = await asyncio.wait_for(reader.read(512), timeout=3.0)
                self.assertIn(b"413", head.splitlines()[0])
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await srv.stop()

    async def test_room_http_blocks_cross_origin_and_omits_wildcard_cors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = RoomStore(td)
            hub = RoomHub(store, coalesce_window_ms=0)
            srv = RoomHTTPServer(hub, host="127.0.0.1", port=0, auth_token="room-secret-tok")
            await srv.start()
            try:
                port = srv.bound_port

                def _req(method: str, path: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request(method, path, headers=headers)
                        resp = conn.getresponse()
                        hdrs = {k.lower(): v for k, v in resp.getheaders()}
                        return resp.status, hdrs, resp.read()
                    finally:
                        conn.close()

                # Cross-origin blocked
                st, hdrs, _ = await asyncio.to_thread(
                    _req,
                    "GET",
                    "/healthz",
                    {"Origin": "https://evil.example", "Authorization": "Bearer room-secret-tok"},
                )
                self.assertEqual(st, 403)
                self.assertNotIn("access-control-allow-origin", hdrs)

                # Local health succeeds without ACAO wildcard
                st, hdrs, raw = await asyncio.to_thread(
                    _req,
                    "GET",
                    "/healthz",
                    {"Authorization": "Bearer room-secret-tok"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
                self.assertNotIn("access-control-allow-origin", hdrs)
                self.assertEqual(json.loads(raw.decode("utf-8")).get("status"), "ok")
            finally:
                await srv.stop()


class MarkdownCardAndHardcodingTests(unittest.IsolatedAsyncioTestCase):
    def test_markdown_card_rendering_and_edge_cases(self) -> None:
        # Italic is tokenized separately from bold
        toks = _tokenize_inline("包含 **加粗**、*斜体*、`中文代码`")
        self.assertIn(("bold", "加粗"), toks)
        self.assertIn(("italic", "斜体"), toks)
        self.assertIn(("code", "中文代码"), toks)

        # FE0F normalization avoids double-width blank gap in FreeType
        self.assertEqual(_normalize_emoji_cluster("⚠️"), "⚠")
        self.assertEqual(_normalize_emoji_cluster("🚀"), "🚀")

        sample = (
            "# 规划测试\n\n"
            "> 摘要：包含 *中文斜体* 与 *Italic*。\n\n"
            "| 干员 | 阶段 | 耗时 | 说明 |\n"
            "| --- | --- | --- | --- |\n"
            "| 维什戴尔 | 精二 90 | 12.5天 | 聚合剂×4、双极纳米片×6、晶体电子单元×4 |\n\n"
            "10. 发送 `/status` 查看进度 ✅ ⚠️ 🎯\n\n"
            "```python\n"
            "# 中文注释测试\n"
            "print('已就绪')\n"
            "```\n"
        )
        png = render_markdown_card_png(sample)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        with Image.open(io.BytesIO(png)) as im:
            self.assertEqual(im.width, 860)
            self.assertGreater(im.height, 300)

        # Truncation guard keeps image strictly within max_height
        long_md = "# 长文测试\n\n" + "\n\n".join(f"第 {i} 段：用于验证最大高度裁剪与底部省略提示。" for i in range(1, 50))
        trunc_png = render_markdown_card_png(long_md, max_height=420)
        with Image.open(io.BytesIO(trunc_png)) as im:
            self.assertEqual(im.width, 860)
            self.assertLessEqual(im.height, 420)

    async def test_scheduled_task_name_defaults_empty_and_is_configurable(self) -> None:
        self.assertEqual(ArknightsConfig().scheduled_task_name, "")

        # Default mock call omits scheduled_task when not specified
        no_sched = await get_system_time_and_schedule(mock_mode=True)
        self.assertNotIn("scheduled_task", no_sched)

        # Explicit task name includes scheduled_task
        with_sched = await get_system_time_and_schedule(scheduled_task_name="MyDailyTask", mock_mode=True)
        self.assertEqual(with_sched["scheduled_task"]["task_name"], "MyDailyTask")

        # load_config parses arknights.scheduled_task_name from YAML
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.yaml"
            cfg_path.write_text('arknights:\n  scheduled_task_name: "CustomMAA"\n', encoding="utf-8")
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.arknights.scheduled_task_name, "CustomMAA")

    def test_no_personal_hardcoding_or_conflicting_prompt_in_sources(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        targets = [
            repo / "src" / "mochipaw" / "bridge" / "commands.py",
            repo / "src" / "mochipaw" / "room" / "hub.py",
            repo / "src" / "mochipaw" / "games" / "emulator" / "system_info.py",
            repo / "src" / "mochipaw" / "games" / "runtime" / "device_plugin.py",
            repo / "src" / "mochipaw" / "games" / "arknights" / "tools_screen.py",
            repo / "src" / "mochipaw" / "games" / "arknights" / "schemas.py",
            repo / "integrations" / "agy-plugin" / "mochipaw" / "rules" / "AGENTS.md",
            repo / "integrations" / "agy-plugin" / "mochipaw" / "skills" / "arknights-automation" / "SKILL.md",
        ]
        for path in targets:
            content = path.read_text(encoding="utf-8")
            self.assertNotIn("大肥鱼", content, f"Hardcoded bot nickname found in {path}")
            self.assertNotIn("定时启动MAA", content, f"Hardcoded scheduled task found in {path}")

        agents_md = (repo / "integrations" / "agy-plugin" / "mochipaw" / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertNotIn("调工具前先自然说一句短话", agents_md)


if __name__ == "__main__":
    unittest.main()
