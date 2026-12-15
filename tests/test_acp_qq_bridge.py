from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

import websockets

from mochipaw.bot.qq_official import (
    INTENT_GROUP_AND_C2C_EVENT,
    OP_DISPATCH,
    OP_HEARTBEAT,
    OP_HELLO,
    OP_IDENTIFY,
    OfficialQQMessage,
    QQOfficialBotClient,
)
from mochipaw.bridge.acp_runner import (
    AcpRunner,
    infer_agy_context_window,
    parse_acp_config_options,
    read_agy_transcript_context_usage,
    resolve_dsh_command,
    select_dsh_account_fallback_model,
)
from mochipaw.bridge.agy_runner import AgyRunner, build_agy_subprocess_env, parse_windows_proxy_server
from mochipaw.bridge.plugin_installer import install_agy_plugin
from mochipaw.bridge.service import AcpQQBridgeService, AgyQQBridgeService
from mochipaw.config import AcpBridgeConfig, AgyBridgeConfig, AppConfig, ArknightsConfig, QQOfficialConfig, RuntimeConfig
from mochipaw.core.task_manager import TaskRecord
from mochipaw.core.types import SessionContext


MOCK_AGY_SCRIPT = r"""
import json, sys, urllib.request
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

args = sys.argv[1:]
if "models" in args:
    print("Fetching available models...", file=sys.stderr, flush=True)
    print("gemini-4-neon-high\tGemini 4 Neon (High)", flush=True)
    print("claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)", flush=True)
    sys.exit(0)
if "/model" in args:
    print("gemini-4-neon-high\tGemini 4 Neon (High)", flush=True)
    sys.exit(0)
if "/usage" in args:
    print("Gemini Models\tWeekly Limit Remaining\t63%\t2026-12-08T06:06:26Z", flush=True)
    sys.exit(0)

conv_id = "conv-new-001"
if "--conversation" in args:
    idx = args.index("--conversation")
    if idx + 1 < len(args):
        conv_id = args[idx + 1]

model_arg = ""
if "--model" in args:
    idx = args.index("--model")
    if idx + 1 < len(args):
        model_arg = args[idx + 1]

effort_arg = ""
if "--effort" in args:
    idx = args.index("--effort")
    if idx + 1 < len(args):
        effort_arg = args[idx + 1]

mcp_url = ""
if "--mock-mcp-url" in args:
    idx = args.index("--mock-mcp-url")
    if idx + 1 < len(args):
        mcp_url = args[idx + 1]

print(json.dumps({"event": "init", "conversation_id": conv_id, "init": {"cwd": ".", "tools": ["screen_capture"]}}), flush=True)

turn = 0
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    if msg.get("event") != "user":
        continue
    turn += 1
    content = (msg.get("message") or {}).get("content", "")

    if mcp_url and "截屏" in content:
        req_body = json.dumps({
            "jsonrpc": "2.0",
            "id": turn,
            "method": "tools/call",
            "params": {"name": "screen_capture", "arguments": {"send_to_qq": True, "draw_grid": False, "include_ocr": False}},
        }).encode("utf-8")
        req = urllib.request.Request(mcp_url, data=req_body, headers={"Content-Type": "application/json"}, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=10) as resp:
            resp.read()
        print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "screen_capture"}}), flush=True)
        reply = f"已通过MCP截屏完成（turn={turn}, conv={conv_id}）"
    elif "[系统后台任务完成回调]" in content:
        has_shot = "结算截图路径:" in content
        reply = f"已收到后台回调并验图（has_shot={has_shot}, conv={conv_id}）"
    else:
        reply = f"AGY回复: {content} (turn={turn}, conv={conv_id}, model={model_arg}, effort={effort_arg})"

    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": "SUCCESS",
            "response": reply,
            "duration_seconds": 0.05,
            "num_turns": turn,
        },
    }), flush=True)
"""


class _MockQQPlatform:
    """In-process mock Official QQ Bot HTTP API + WebSocket Gateway."""

    def __init__(self, fail_passive_once: bool = False, allow_stream_messages: bool = False) -> None:
        self.fail_passive_once = fail_passive_once
        self.allow_stream_messages = allow_stream_messages
        self._failed_passive_already = False
        self.sent_messages: list[dict[str, Any]] = []
        self.stream_frames: list[dict[str, Any]] = []
        self.uploaded_files: list[dict[str, Any]] = []
        self.identified_payloads: list[dict[str, Any]] = []
        self.download_files: dict[str, tuple[bytes, str, dict[str, str]]] = {}
        self.download_requests: list[str] = []
        self._stream_counter: int = 0
        self._http_server: asyncio.AbstractServer | None = None
        self._ws_server: Any = None
        self.http_port: int = 0
        self.ws_port: int = 0
        self._ws_client: Any = None
        self.ws_ready = asyncio.Event()

    async def start(self) -> None:
        self._ws_server = await websockets.serve(self._handle_ws, "127.0.0.1", 0)
        self.ws_port = self._ws_server.sockets[0].getsockname()[1]
        self._http_server = await asyncio.start_server(self._handle_http, "127.0.0.1", 0)
        self.http_port = self._http_server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._ws_server is not None:
            self._ws_server.close()
            await self._ws_server.wait_closed()
        if self._http_server is not None:
            self._http_server.close()
            await self._http_server.wait_closed()

    async def _handle_ws(self, ws: Any) -> None:
        self._ws_client = ws
        await ws.send(json.dumps({"op": OP_HELLO, "d": {"heartbeat_interval": 60000}}))
        try:
            async for raw in ws:
                frame = json.loads(raw)
                if frame.get("op") == OP_IDENTIFY:
                    self.identified_payloads.append(frame["d"])
                    await ws.send(
                        json.dumps(
                            {
                                "op": OP_DISPATCH,
                                "s": 1,
                                "t": "READY",
                                "d": {"session_id": "mock-sess-1", "user": {"username": "MochiPawTestBot"}},
                            }
                        )
                    )
                    self.ws_ready.set()
        except Exception:
            pass

    async def push_c2c_event(
        self,
        msg_id: str,
        openid: str,
        content: str,
        seq: int = 2,
        attachments: list[dict[str, Any]] | None = None,
    ) -> None:
        assert self._ws_client is not None
        d: dict[str, Any] = {
            "id": msg_id,
            "content": content,
            "author": {"user_openid": openid},
        }
        if attachments is not None:
            d["attachments"] = attachments
        await self._ws_client.send(
            json.dumps(
                {
                    "op": OP_DISPATCH,
                    "s": seq,
                    "t": "C2C_MESSAGE_CREATE",
                    "d": d,
                }
            )
        )

    async def _handle_http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            lines = raw_head.decode("iso-8859-1").split("\r\n")
            method, target = lines[0].split(" ")[:2]
            path = urlsplit(target).path
            headers: dict[str, str] = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            clen = int(headers.get("content-length", "0"))
            body = await reader.readexactly(clen) if clen > 0 else b""

            if method.upper() == "GET" and path.startswith("/downloads/"):
                self.download_requests.append(path)
                if path in self.download_files:
                    raw_bytes, ctype, extra_hdrs = self.download_files[path]
                    hdr_lines = [
                        "HTTP/1.1 200 OK",
                        f"Content-Type: {ctype}",
                        f"Content-Length: {len(raw_bytes)}",
                    ]
                    for hk, hv in extra_hdrs.items():
                        hdr_lines.append(f"{hk}: {hv}")
                    hdr_lines.append("Connection: close")
                    head = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("iso-8859-1")
                    writer.write(head + raw_bytes)
                    await writer.drain()
                    return
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return

            payload = json.loads(body.decode("utf-8")) if body else {}

            status = 200
            resp_obj: dict[str, Any] = {}
            if path == "/app/getAppAccessToken":
                resp_obj = {"access_token": "tok_mock_123", "expires_in": "7200"}
            elif path == "/gateway":
                resp_obj = {"url": f"ws://127.0.0.1:{self.ws_port}"}
            elif path.endswith("/files"):
                self.uploaded_files.append({"path": path, "payload": payload})
                resp_obj = {"file_info": f"file_info_{len(self.uploaded_files)}"}
            elif path.endswith("/stream_messages"):
                if not self.allow_stream_messages:
                    status = 403
                    resp_obj = {"code": 11253, "message": "ErrorCheckAppPrivilegeNotPass"}
                else:
                    self.stream_frames.append({"path": path, "payload": payload})
                    sid = payload.get("stream_msg_id")
                    if not sid:
                        self._stream_counter += 1
                        sid = f"stream_bubble_{self._stream_counter}"
                    resp_obj = {"id": sid}
            elif path.endswith("/messages"):
                if self.fail_passive_once and not self._failed_passive_already and payload.get("msg_id"):
                    self._failed_passive_already = True
                    status = 400
                    resp_obj = {"code": 40054005, "message": "msg_id expired"}
                else:
                    self.sent_messages.append({"path": path, "payload": payload})
                    resp_obj = {"id": f"sent_{len(self.sent_messages)}"}
            else:
                status = 404
                resp_obj = {"error": f"unknown path {path}"}

            resp_bytes = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
            reason = "OK" if status == 200 else "Bad Request"
            head = (
                f"HTTP/1.1 {status} {reason}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(resp_bytes)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            writer.write(head + resp_bytes)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


class AgyQQBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_windows_proxy_parsing_and_env_builder(self) -> None:
        self.assertEqual(
            parse_windows_proxy_server("127.0.0.1:7897"),
            ("http://127.0.0.1:7897", "http://127.0.0.1:7897"),
        )
        self.assertEqual(
            parse_windows_proxy_server("http=127.0.0.1:7890;https=127.0.0.1:7891"),
            ("http://127.0.0.1:7890", "http://127.0.0.1:7891"),
        )
        self.assertEqual(
            parse_windows_proxy_server("socks=127.0.0.1:7897"),
            ("socks5://127.0.0.1:7897", "socks5://127.0.0.1:7897"),
        )

        env = build_agy_subprocess_env(proxy_url="127.0.0.1:7897", base_env={"PATH": "C:\\Windows"})
        self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:7897")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:7897")
        self.assertIn("127.0.0.1", env["NO_PROXY"])
        self.assertIn("localhost", env["NO_PROXY"])

        env_none = build_agy_subprocess_env(proxy_url="none", base_env={"PATH": "C:\\Windows"})
        self.assertNotIn("HTTPS_PROXY", env_none)
        self.assertIn("127.0.0.1", env_none["NO_PROXY"])

    async def test_plugin_installer_http_and_cli_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cli_dir = home / ".gemini" / "antigravity-cli"
            cli_dir.mkdir(parents=True)
            # Pre-existing settings must be preserved
            (cli_dir / "settings.json").write_text(
                json.dumps({"theme": "dark", "permissions": {"allow": ["command(git status)"]}}),
                encoding="utf-8",
            )

            cfg = AppConfig(
                runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "data" / "screenshots")),
                agy_bridge=AgyBridgeConfig(mcp_host="127.0.0.1", mcp_port=8799, mcp_path="/mcp"),
            )
            info = install_agy_plugin(cfg, config_path=root / "config.yaml", mode="http", home_dir=home)
            pdir = Path(info["plugin_dir"])
            self.assertTrue((pdir / "plugin.json").is_file())
            self.assertTrue((pdir / "rules" / "AGENTS.md").is_file())
            self.assertTrue((pdir / "skills" / "arknights-automation" / "SKILL.md").is_file())

            mcp_json = json.loads((pdir / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(mcp_json["mcpServers"]["mochipaw"]["url"], "http://127.0.0.1:8799/mcp")

            settings = json.loads((cli_dir / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(settings["theme"], "dark")
            self.assertIn("command(git status)", settings["permissions"]["allow"])
            self.assertIn("mcp(mochipaw_mochipaw/*)", settings["permissions"]["allow"])
            self.assertIn("mcp(mochipaw/*)", settings["permissions"]["allow"])
            # Idempotent on second install
            info2 = install_agy_plugin(cfg, config_path=root / "config.yaml", mode="http", home_dir=home)
            self.assertEqual(info2["added_permissions"], [])

    async def test_agy_runner_stream_json_resume_and_idle_close(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")

            sessions_file = root / "agy_sessions.json"
            cfg = AgyBridgeConfig(
                protocol="stream-json",
                workdir=str(root),
                idle_timeout_seconds=0,  # Close process right after each turn
                sessions_file=str(sessions_file),
            )
            runner = AgyRunner(cfg, command_override=[sys.executable, str(mock_script)])
            try:
                r1 = await runner.ask("user_a", "你好")
                self.assertTrue(r1.ok)
                self.assertEqual(r1.conversation_id, "conv-new-001")
                self.assertIn("你好", r1.response)
                await asyncio.sleep(0.15)
                self.assertFalse(runner.is_process_warm("user_a"))
                self.assertTrue(sessions_file.is_file())

                # New runner instance reloads persisted conversation_id and resumes via --conversation
                runner2 = AgyRunner(cfg, command_override=[sys.executable, str(mock_script)])
                try:
                    self.assertEqual(runner2.get_conversation_id("user_a"), "conv-new-001")
                    r2 = await runner2.ask("user_a", "继续上一轮")
                    self.assertTrue(r2.ok)
                    self.assertIn("conv=conv-new-001", r2.response)
                finally:
                    await runner2.shutdown()
            finally:
                await runner.shutdown()

    async def test_qq_official_ws_bridge_end_to_end_and_reverse_wakeup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")

            platform = _MockQQPlatform(fail_passive_once=True)
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(
                        enabled=True,
                        mock_mode=True,
                        copilot_cache_dir=str(root / "data" / "copilots"),
                    ),
                    runtime=RuntimeConfig(
                        data_dir=str(root / "data"),
                        screenshot_dir=str(root / "data" / "screenshots"),
                    ),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_USER_1"],
                        inbound_media_dir=str(root / "data" / "qq_inbound"),
                        markdown_mode="text",
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="stream-json",
                        workdir=str(root),
                        idle_timeout_seconds=60,
                        prewarm_on_startup=False,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        reverse_wakeup_enabled=True,
                        max_auto_callbacks=1,
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )

                # Start service, then point mock agy script at the live bound MCP HTTP port
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(mock_script)])
                await service.start()
                mcp_url = f"http://127.0.0.1:{service.mcp_server.bound_port}/mcp"
                service.agy._command_override = [sys.executable, str(mock_script), "--mock-mcp-url", mcp_url]

                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    self.assertEqual(len(platform.identified_payloads), 1)
                    self.assertEqual(platform.identified_payloads[0]["intents"], INTENT_GROUP_AND_C2C_EVENT)
                    self.assertEqual(platform.identified_payloads[0]["token"], "QQBot tok_mock_123")

                    # 1. Quick command /status (first passive fails -> auto-retries as active without msg_id!)
                    await platform.push_c2c_event("msg_status_1", "OPENID_USER_1", "/status", seq=2)
                    # Duplicate msg_id should be ignored
                    await platform.push_c2c_event("msg_status_1", "OPENID_USER_1", "/status", seq=3)

                    for _ in range(40):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(len(platform.sent_messages), 1)
                    self.assertIn("AGY 会话", platform.sent_messages[0]["payload"]["content"])
                    self.assertNotIn("msg_id", platform.sent_messages[0]["payload"])  # Fell back to active!
                    self.assertFalse(service.agy.is_process_warm("OPENID_USER_1"))  # Quick cmd didn't wake AGY!

                    # 2. User asks to capture screenshot -> wakes AGY -> calls HTTP MCP screen_capture(send_to_qq=True)
                    await platform.push_c2c_event("msg_cap_2", "OPENID_USER_1", "帮我截屏看看", seq=4)
                    for _ in range(60):
                        if len(platform.sent_messages) >= 3 and len(platform.uploaded_files) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertGreaterEqual(len(platform.uploaded_files), 1)
                    self.assertEqual(platform.uploaded_files[0]["payload"]["file_type"], 1)
                    self.assertEqual(platform.sent_messages[-1]["payload"]["msg_type"], 7)
                    self.assertEqual(service.agy.get_conversation_id("OPENID_USER_1"), "conv-new-001")

                    # 3. Background task completes while AGY is idle -> Reverse-Wakeup AGY + auto-send settlement shot!
                    shot_path = root / "data" / "screenshots" / "settlement_test.png"
                    shot_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)

                    async def _fake_copilot(rec: TaskRecord, _ev: asyncio.Event) -> str:
                        await asyncio.sleep(0.05)
                        rec.metadata["settlement_screenshot_path"] = str(shot_path)
                        rec.metadata["qq_openid"] = "OPENID_USER_1"
                        return "✅ 抄作业 OS-EX-8 已完成"

                    before_msgs = len(platform.sent_messages)
                    service.task_manager.start_background_task(
                        name="抄作业 OS-EX-8",
                        runner=_fake_copilot,
                        ctx=SessionContext(session_id="mcp:agy-qq"),
                    )

                    for _ in range(80):
                        if len(platform.sent_messages) >= before_msgs + 2:
                            break
                        await asyncio.sleep(0.05)
                    callback_text_msg = platform.sent_messages[before_msgs]["payload"]["content"]
                    self.assertIn("已收到后台回调并验图（has_shot=True, conv=conv-new-001）", callback_text_msg)
                    # Auto-attached settlement image
                    self.assertEqual(platform.sent_messages[before_msgs + 1]["payload"]["msg_type"], 7)

                    # 4. Circuit breaker: max_auto_callbacks=1 already used -> next task falls back to direct push
                    before_msgs2 = len(platform.sent_messages)

                    async def _fake_copilot_2(rec: TaskRecord, _ev: asyncio.Event) -> str:
                        await asyncio.sleep(0.05)
                        rec.metadata["qq_openid"] = "OPENID_USER_1"
                        return "第二次完成"

                    service.task_manager.start_background_task(
                        name="抄作业 OS-EX-9",
                        runner=_fake_copilot_2,
                        ctx=SessionContext(session_id="mcp:agy-qq"),
                    )
                    for _ in range(60):
                        if len(platform.sent_messages) >= before_msgs2 + 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("熔断保护", platform.sent_messages[before_msgs2]["payload"]["content"])

                    # 5. Re-entrancy guard: if task_wait is actively awaiting, do NOT fire reverse-wakeup or direct push!
                    service._auto_callback_counts["OPENID_USER_1"] = 0
                    before_msgs3 = len(platform.sent_messages)

                    async def _awaited_task(rec: TaskRecord, _ev: asyncio.Event) -> str:
                        await asyncio.sleep(0.12)
                        rec.metadata["qq_openid"] = "OPENID_USER_1"
                        return "被 task_wait 守候完成"

                    rec3 = service.task_manager.start_background_task(
                        name="守候任务",
                        runner=_awaited_task,
                        ctx=SessionContext(session_id="mcp:agy-qq"),
                    )
                    waited_rec, finished = await service.task_manager.wait_for_task(rec3.task_id, timeout_seconds=5.0)
                    self.assertTrue(finished)
                    self.assertEqual(waited_rec.task_id, rec3.task_id)
                    await asyncio.sleep(0.2)
                    self.assertEqual(len(platform.sent_messages), before_msgs3)  # Zero duplicate wakeup!

                    # 6. /model, /model 2, /effort, /usage commands work cleanly without breaking stream-json!
                    m0 = len(platform.sent_messages)
                    await platform.push_c2c_event("msg_model_list", "OPENID_USER_1", "/model", seq=10)
                    for _ in range(40):
                        if len(platform.sent_messages) >= m0 + 1:
                            break
                        await asyncio.sleep(0.05)
                    list_txt = platform.sent_messages[m0]["payload"]["content"]
                    self.assertIn("gemini-4-neon-high", list_txt)
                    self.assertIn("claude-sonnet-5-5-high", list_txt)

                    # Switch to model #2 + set effort=high, then send normal message and verify flags passed!
                    await platform.push_c2c_event("msg_model_set", "OPENID_USER_1", "/model 2", seq=11)
                    for _ in range(40):
                        if len(platform.sent_messages) >= m0 + 2:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("claude-sonnet-5-5-high", platform.sent_messages[m0 + 1]["payload"]["content"])

                    await platform.push_c2c_event("msg_effort_set", "OPENID_USER_1", "/effort high", seq=12)
                    for _ in range(40):
                        if len(platform.sent_messages) >= m0 + 3:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("high", platform.sent_messages[m0 + 2]["payload"]["content"])

                    await platform.push_c2c_event("msg_usage_q", "OPENID_USER_1", "/usage", seq=13)
                    for _ in range(40):
                        if len(platform.sent_messages) >= m0 + 4:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("63%", platform.sent_messages[m0 + 3]["payload"]["content"])

                    await platform.push_c2c_event("msg_after_switch", "OPENID_USER_1", "测试新模型", seq=14)
                    for _ in range(60):
                        if len(platform.sent_messages) >= m0 + 5:
                            break
                        await asyncio.sleep(0.05)
                    switched_reply = platform.sent_messages[m0 + 4]["payload"]["content"]
                    self.assertIn("model=claude-sonnet-5-5-high", switched_reply)
                    self.assertIn("effort=high", switched_reply)
                    self.assertIn("conv=conv-new-001", switched_reply)
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_always_warm_prewarm_on_startup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_WARM_1"],
                        inbound_media_dir=str(root / "inbound"),
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="stream-json",
                        workdir=str(root),
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(mock_script)])
                await service.start()
                try:
                    # Process should be prewarmed right after startup before any user message!
                    for _ in range(40):
                        if service.agy.is_process_warm("OPENID_WARM_1"):
                            break
                        await asyncio.sleep(0.05)
                    self.assertTrue(service.agy.is_process_warm("OPENID_WARM_1"))

                    # First turn reuses the prewarmed process and stays warm afterward
                    r = await service.agy.ask("OPENID_WARM_1", "热启动测试")
                    self.assertTrue(r.ok)
                    self.assertIn("热启动测试", r.response)
                    await asyncio.sleep(0.15)
                    self.assertTrue(service.agy.is_process_warm("OPENID_WARM_1"))
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_acp_live_midturn_steering_hot_model_and_cancel(self) -> None:
        mock_acp_script = r'''
import json, os, sys, threading, time
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

args = sys.argv[1:]
if "acp" not in args:
    if "models" in args:
        print("gemini-4-neon-high\tGemini 4 Neon (High)", flush=True)
        print("gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)", flush=True)
        sys.exit(0)
    sys.exit(0)

write_lock = threading.Lock()
state_lock = threading.Lock()
pid = os.getpid()
session_id = "acp-sess-001"
current_model = "gemini-4-neon-high"
current_effort = "high"
current_mode = "default"
active_prompt_id = None
active_cancel = None
perm_events = {}
perm_results = {}

def emit(obj):
    with write_lock:
        print(json.dumps(obj, ensure_ascii=False), flush=True)

def run_turn(rid, text, cancel_ev):
    global active_prompt_id
    if "SLOW_TOOL" in text:
        # Simulate MCP permission request + slow in-progress tool
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": session_id, "update": {"sessionUpdate": "tool_call", "title": "MCP Tool emulator_status", "status": "in_progress"}},
        })
        ev = threading.Event()
        perm_events["perm-1"] = ev
        emit({
            "jsonrpc": "2.0",
            "id": "perm-1",
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": {"title": "MCP Tool emulator_status"},
                "options": [
                    {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                ],
            },
        })
        ev.wait(timeout=3.0)
        # Wait up to 3s for either mid-turn steer or /stop cancel
        for _ in range(60):
            if cancel_ev.is_set():
                return
            time.sleep(0.05)
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OLD_UNSTEERED"}}},
        })
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        with state_lock:
            if active_prompt_id == rid:
                active_prompt_id = None
        return

    reply = f"**收到引导**：{text} (pid={pid}, model={current_model}, effort={current_effort}, mode={current_mode}, perm={perm_results.get('perm-1')})"
    emit({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}},
    })
    emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    with state_lock:
        if active_prompt_id == rid:
            active_prompt_id = None

for raw in sys.stdin:
    s = raw.strip()
    if not s:
        continue
    obj = json.loads(s)
    # Client response to server->client request (e.g. session/request_permission)
    if "id" in obj and "method" not in obj:
        pid_key = obj["id"]
        perm_results[pid_key] = ((obj.get("result") or {}).get("outcome") or {}).get("optionId")
        ev = perm_events.get(pid_key)
        if ev:
            ev.set()
        continue

    method = obj.get("method")
    rid = obj.get("id")
    params = obj.get("params") or {}

    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": {"resume": {}}}}})
    elif method in ("session/new", "session/resume"):
        sid = params.get("sessionId") or session_id
        session_id = sid
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": sid,
                "models": {
                    "availableModels": [
                        {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                        {"modelId": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
                    ]
                },
            },
        })
    elif method == "session/set_mode":
        current_mode = params.get("modeId") or current_mode
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_model":
        current_model = params.get("modelId") or current_model
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_config_option":
        if params.get("configId") == "thought_level":
            current_effort = params.get("value") or current_effort
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/cancel":
        with state_lock:
            if active_prompt_id is not None and active_cancel is not None:
                old_id = active_prompt_id
                active_cancel.set()
                active_prompt_id = None
                emit({"jsonrpc": "2.0", "id": old_id, "result": {"stopReason": "cancelled"}})
    elif method == "session/prompt":
        blocks = params.get("prompt") or []
        txt = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        with state_lock:
            # Mirror real agy acp: mid-turn prompt immediately ends previous turn and steers!
            if active_prompt_id is not None and active_cancel is not None:
                old_id = active_prompt_id
                active_cancel.set()
                emit({"jsonrpc": "2.0", "id": old_id, "result": {"stopReason": "end_turn"}})
            cancel_ev = threading.Event()
            active_prompt_id = rid
            active_cancel = cancel_ev
        threading.Thread(target=run_turn, args=(rid, txt, cancel_ev), daemon=True).start()
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acp_script = root / "mock_acp.py"
            acp_script.write_text(mock_acp_script, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_ACP_1"],
                        inbound_media_dir=str(root / "inbound"),
                        markdown_mode="auto",
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(acp_script)])
                await service.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    # Wait for startup ACP prewarm
                    for _ in range(60):
                        if service.agy.is_process_warm("OPENID_ACP_1"):
                            break
                        await asyncio.sleep(0.05)
                    self.assertTrue(service.agy.is_process_warm("OPENID_ACP_1"))
                    self.assertEqual(service.agy.get_conversation_id("OPENID_ACP_1"), "acp-sess-001")
                    live_before = service.agy._processes["OPENID_ACP_1"]
                    pid_before = live_before.proc.pid

                    # 1. Start a slow turn (triggers ACP permission request), then inject steering message mid-turn!
                    await platform.push_c2c_event("msg_acp_1", "OPENID_ACP_1", "SLOW_TOOL 先查状态再打DS-1", seq=2)
                    await asyncio.sleep(0.25)
                    await platform.push_c2c_event("msg_acp_2", "OPENID_ACP_1", "改打DS-2吧！", seq=3)

                    for _ in range(60):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.2)

                    # ONLY ONE reply (the steered one, native msg_type=2 Markdown!), zero superseded/robotic fallback!
                    self.assertEqual(len(platform.sent_messages), 1)
                    payload = platform.sent_messages[0]["payload"]
                    self.assertEqual(payload["msg_type"], 2)
                    md_content = payload["markdown"]["content"]
                    self.assertIn("改打DS-2吧", md_content)
                    self.assertIn("perm=allow", md_content)
                    self.assertIn("mode=auto", md_content)
                    self.assertNotIn("OLD_UNSTEERED", md_content)
                    self.assertNotIn("已完成本次操作", md_content)
                    import re
                    m_pid = re.search(r"pid=(\d+)", md_content)
                    self.assertIsNotNone(m_pid)
                    inner_pid = m_pid.group(1)

                    # 2. Hot-switch /model and /effort WITHOUT restarting the warm ACP process!
                    await platform.push_c2c_event("msg_m", "OPENID_ACP_1", "/model 2", seq=4)
                    await platform.push_c2c_event("msg_e", "OPENID_ACP_1", "/effort low", seq=5)
                    await platform.push_c2c_event("msg_md", "OPENID_ACP_1", "/md text", seq=6)
                    for _ in range(60):
                        if len(platform.sent_messages) >= 4:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIs(service.agy._processes["OPENID_ACP_1"], live_before)
                    self.assertEqual(service.agy._processes["OPENID_ACP_1"].proc.pid, pid_before)

                    await platform.push_c2c_event("msg_after_hot", "OPENID_ACP_1", "确认热切模型", seq=7)
                    for _ in range(60):
                        if len(platform.sent_messages) >= 5:
                            break
                        await asyncio.sleep(0.05)
                    # Because /md text was selected, msg_type=0 with ** stripped!
                    hot_payload = platform.sent_messages[-1]["payload"]
                    self.assertEqual(hot_payload["msg_type"], 0)
                    self.assertNotIn("**", hot_payload["content"])
                    self.assertIn(f"pid={inner_pid}", hot_payload["content"])
                    self.assertIn("model=gemini-4-hydrogen-low", hot_payload["content"])
                    self.assertIn("effort=low", hot_payload["content"])

                    # 3. /stop cancels active ACP turn cleanly WITHOUT killing the warm process!
                    cnt_before_stop = len(platform.sent_messages)
                    await platform.push_c2c_event("msg_slow_2", "OPENID_ACP_1", "SLOW_TOOL 第二轮", seq=8)
                    await asyncio.sleep(0.2)
                    await platform.push_c2c_event("msg_stop_2", "OPENID_ACP_1", "/stop", seq=9)
                    for _ in range(60):
                        if len(platform.sent_messages) >= cnt_before_stop + 1:
                            break
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.2)
                    self.assertEqual(len(platform.sent_messages), cnt_before_stop + 1)
                    self.assertIn("已中止", platform.sent_messages[-1]["payload"]["content"])
                    self.assertTrue(service.agy.is_process_warm("OPENID_ACP_1"))
                    self.assertEqual(service.agy._processes["OPENID_ACP_1"].proc.pid, pid_before)
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_acp_native_c2c_streaming_and_steer_finalize(self) -> None:
        mock_stream_acp = r'''
import json, sys, threading, time
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

write_lock = threading.Lock()
state_lock = threading.Lock()
session_id = "acp-stream-001"
active_rid = None
active_cancel = None

def emit(obj):
    with write_lock:
        print(json.dumps(obj, ensure_ascii=False), flush=True)

def emit_chunk(text):
    emit({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}},
    })

def run_turn(rid, text, cancel_ev):
    global active_rid
    if "MULTI_CHUNK" in text:
        for part in ("## 进度汇报\n", "第一段内容，", "第二段完整收尾喵！"):
            if cancel_ev.is_set():
                return
            emit_chunk(part)
            time.sleep(0.35)
        if not cancel_ev.is_set():
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif "STEER_ME_MID_STREAM" in text:
        emit_chunk("先开始说第一句，")
        for _ in range(40):
            if cancel_ev.is_set():
                return
            time.sleep(0.05)
        emit_chunk("旧结尾")
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    else:
        emit_chunk(f"**已改道**：{text}")
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    with state_lock:
        if active_rid == rid:
            active_rid = None

for raw in sys.stdin:
    s = raw.strip()
    if not s:
        continue
    obj = json.loads(s)
    method = obj.get("method")
    rid = obj.get("id")
    params = obj.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif method in ("session/new", "session/resume"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": session_id}})
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        blocks = params.get("prompt") or []
        txt = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        with state_lock:
            if active_rid is not None and active_cancel is not None:
                old_id = active_rid
                active_cancel.set()
                emit({"jsonrpc": "2.0", "id": old_id, "result": {"stopReason": "end_turn"}})
            cancel_ev = threading.Event()
            active_rid = rid
            active_cancel = cancel_ev
        threading.Thread(target=run_turn, args=(rid, txt, cancel_ev), daemon=True).start()
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_stream_acp.py"
            script.write_text(mock_stream_acp, encoding="utf-8")

            platform = _MockQQPlatform(allow_stream_messages=True)
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_STRM_1"],
                        inbound_media_dir=str(root / "inbound"),
                        markdown_mode="auto",
                        streaming_enabled=True,
                        stream_throttle_ms=300,
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(script)])
                await service.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    for _ in range(60):
                        if service.agy.is_process_warm("OPENID_STRM_1"):
                            break
                        await asyncio.sleep(0.05)

                    # 1. Multi-chunk live streaming -> stream_messages frames with monotonic index, shared msg_seq, final state=10
                    await platform.push_c2c_event("msg_s1", "OPENID_STRM_1", "MULTI_CHUNK", seq=2)
                    for _ in range(80):
                        if any(f["payload"]["input_state"] == 10 for f in platform.stream_frames):
                            break
                        await asyncio.sleep(0.05)

                    frames_1 = [f["payload"] for f in platform.stream_frames]
                    self.assertGreaterEqual(len(frames_1), 3)
                    self.assertEqual(frames_1[0]["input_mode"], "replace")
                    self.assertEqual(frames_1[0]["content_type"], "markdown")
                    self.assertEqual(frames_1[0]["input_state"], 1)
                    self.assertEqual(frames_1[0]["index"], 0)
                    self.assertNotIn("stream_msg_id", frames_1[0])

                    seq0 = frames_1[0]["msg_seq"]
                    for idx, fr in enumerate(frames_1):
                        self.assertEqual(fr["msg_seq"], seq0)
                        self.assertEqual(fr["index"], idx)
                        if idx > 0:
                            self.assertEqual(fr["stream_msg_id"], "stream_bubble_1")
                    self.assertEqual(frames_1[-1]["input_state"], 10)
                    self.assertIn("第二段完整收尾喵", frames_1[-1]["content_raw"])
                    # No duplicate static message sent!
                    self.assertEqual(len(platform.sent_messages), 0)

                    # 2. Mid-turn steering AFTER chunk 0 already opened a bubble -> old bubble cleanly closes (state=10),
                    # and new steered reply streams/delivers cleanly!
                    prev_count = len(platform.stream_frames)
                    await platform.push_c2c_event("msg_s2", "OPENID_STRM_1", "STEER_ME_MID_STREAM", seq=3)
                    for _ in range(40):
                        if len(platform.stream_frames) > prev_count:
                            break
                        await asyncio.sleep(0.05)
                    await platform.push_c2c_event("msg_s3", "OPENID_STRM_1", "快换打DS-2", seq=4)
                    for _ in range(60):
                        new_frames = [f["payload"] for f in platform.stream_frames[prev_count:]]
                        b2_done = any(fr.get("msg_id") == "msg_s2" and fr.get("input_state") == 10 for fr in new_frames)
                        s3_done = any(
                            "快换打DS-2" in (fr.get("content_raw") or "") and fr.get("input_state") == 10
                            for fr in new_frames
                        ) or any(
                            "快换打DS-2" in ((m["payload"].get("markdown") or {}).get("content") or m["payload"].get("content", ""))
                            for m in platform.sent_messages
                        )
                        if b2_done and s3_done:
                            break
                        await asyncio.sleep(0.05)

                    new_frames = [f["payload"] for f in platform.stream_frames[prev_count:]]
                    # Old bubble MUST have received DONE=10 so QQ doesn't stay stuck in "generating..."
                    self.assertTrue(any(fr.get("msg_id") == "msg_s2" and fr.get("input_state") == 10 for fr in new_frames))

                    # 3. /stream off disables streaming and switches to static msg_type=2
                    await platform.push_c2c_event("msg_off", "OPENID_STRM_1", "/stream off", seq=5)
                    for _ in range(40):
                        if any("已关闭" in (m["payload"].get("content") or "") for m in platform.sent_messages):
                            break
                        await asyncio.sleep(0.05)
                    self.assertFalse(service.qq.effective_streaming_enabled)
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_acp_per_model_persona_switching_and_session_isolation(self) -> None:
        mock_persona_acp = r'''
import json, sys
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

def emit(o):
    print(json.dumps(o, ensure_ascii=False), flush=True)

session_id = ""
sys_prompt = ""
cur_model = "gemini-4-neon-high"

for raw in sys.stdin:
    s = raw.strip()
    if not s:
        continue
    obj = json.loads(s)
    method = obj.get("method")
    rid = obj.get("id")
    params = obj.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": True}}}}}})
    elif method in ("session/new", "session/resume"):
        meta = ((params.get("_meta") or {}).get("antigravity") or {}).get("systemPrompt") or {}
        sys_prompt = str(meta.get("append") or "")
        if params.get("sessionId"):
            session_id = str(params["sessionId"])
        else:
            session_id = "conv-claude-001" if "克劳德" in sys_prompt else "conv-gemini-001"
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": session_id,
                "models": {
                    "availableModels": [
                        {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                        {"modelId": "claude-sonnet-5-5-low", "name": "Claude Sonnet 5.5 (Low)"},
                        {"modelId": "claude-opus-5-5-high", "name": "Claude Opus 5.5 (High)"},
                    ]
                },
            },
        })
    elif method == "session/set_model":
        cur_model = str(params.get("modelId") or cur_model)
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method in ("session/set_mode", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        who = "克劳德" if "克劳德" in sys_prompt else ("哈基米猫娘" if "哈基米猫娘" in sys_prompt else "NONE")
        txt = f"who={who}|sid={session_id}|model={cur_model}"
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": session_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": txt}}},
        })
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_persona_acp.py"
            script.write_text(mock_persona_acp, encoding="utf-8")
            (root / "personas").mkdir()
            (root / "personas" / "gemini.md").write_text("# 角色设定：哈基米猫娘\n【身份】你是「哈基米猫娘」。", encoding="utf-8")
            (root / "personas" / "claude.md").write_text("# 角色设定：克劳德\n【身份】你是「克劳德」，圣女大小姐。", encoding="utf-8")

            cfg = AgyBridgeConfig(
                protocol="acp",
                workdir=str(root),
                idle_timeout_seconds=-1,
                prewarm_on_startup=False,
                sessions_file=str(root / "agy_sessions.json"),
                personas={
                    "gemini": "personas/gemini.md",
                    "claude": "personas/claude.md",
                },
            )
            runner = AgyRunner(cfg, command_override=[sys.executable, str(script)])
            try:
                # 1. Default (Gemini) -> 哈基米猫娘 on conv-gemini-001
                r1 = await runner.ask("u1", "你好")
                self.assertTrue(r1.ok)
                self.assertIn("who=哈基米猫娘", r1.response)
                self.assertIn("sid=conv-gemini-001", r1.response)
                self.assertIn("哈基米猫娘", runner.active_persona_label("u1"))

                # 2. Switch to Claude -> persona changes to 克劳德, isolated conv-claude-001
                changed = await runner.set_model("u1", "claude-sonnet-5-5-low")
                self.assertTrue(changed)
                r2 = await runner.ask("u1", "你好")
                self.assertTrue(r2.ok)
                self.assertIn("who=克劳德", r2.response)
                self.assertIn("sid=conv-claude-001", r2.response)
                self.assertIn("model=claude-sonnet-5-5-low", r2.response)
                live_claude = runner._processes["u1"]

                # 3. Same-family switch (Claude Sonnet -> Claude Opus) -> hot switch without restarting!
                changed2 = await runner.set_model("u1", "claude-opus-5-5-high")
                self.assertFalse(changed2)
                self.assertIs(runner._processes["u1"], live_claude)
                r3 = await runner.ask("u1", "继续")
                self.assertIn("who=克劳德", r3.response)
                self.assertIn("model=claude-opus-5-5-high", r3.response)

                # 4. Reset (/new) while on Claude clears ONLY Claude, preserving Gemini's conv-gemini-001
                await runner.reset("u1")
                self.assertIsNone(runner.get_conversation_id("u1"))

                # 5. Switch back to Gemini -> resumes conv-gemini-001 with 哈基米猫娘!
                changed3 = await runner.set_model("u1", "gemini-4-neon-high")
                self.assertTrue(changed3)
                self.assertEqual(runner.get_conversation_id("u1"), "conv-gemini-001")
                r4 = await runner.ask("u1", "回来了")
                self.assertIn("who=哈基米猫娘", r4.response)
                self.assertIn("sid=conv-gemini-001", r4.response)
            finally:
                await runner.shutdown()

    async def test_compact_silent_completion_sends_qq_ack(self) -> None:
        mock_compact_acp = r'''
import json, sys
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    rid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/load"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "conv-compact-1"}})
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        # Native /compact finishes with CHECKPOINT and zero assistant text chunks
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_compact_acp.py"
            script.write_text(mock_compact_acp, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_COMPACT"],
                        inbound_media_dir=str(root / "inbound"),
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                        streaming_enabled=False,
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=False,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        sessions_file=str(root / "data" / "agy_sessions.json"),
                    ),
                )
                service = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(script)])
                await service.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    await platform.push_c2c_event("msg_compact_1", "OPENID_COMPACT", "/compact", seq=1)
                    for _ in range(50):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(len(platform.sent_messages), 1)
                    payload = platform.sent_messages[0]["payload"]
                    sent_txt = payload.get("content") or (payload.get("markdown") or {}).get("content", "")
                    self.assertIn("上下文已压缩完成", sent_txt)
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    async def test_restart_and_update_commands_permissions_busy_guard_and_ready_notice(self) -> None:
        from mochipaw.bot.qq_official import OfficialQQMessage
        from mochipaw.bridge.lifecycle import GitUpdateResult

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                # 1. Empty whitelist must reject /restart with openid hint
                cfg_open = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data_open"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=[],
                        inbound_media_dir=str(root / "inbound"),
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                        streaming_enabled=False,
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="stream-json",
                        workdir=str(root),
                        prewarm_on_startup=False,
                        mcp_port=0,
                        sessions_file=str(root / "data_open" / "agy_sessions.json"),
                    ),
                )
                svc_open = AgyQQBridgeService(cfg_open, agy_command_override=[sys.executable, str(mock_script)], repo_dir=root)
                await svc_open.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                    await platform.push_c2c_event("m_deny_1", "OPENID_ADMIN", "/restart", seq=1)
                    for _ in range(40):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("白名单", platform.sent_messages[0]["payload"]["content"])
                    self.assertIn("OPENID_ADMIN", platform.sent_messages[0]["payload"]["content"])
                    self.assertFalse(svc_open.restart_requested)
                finally:
                    await svc_open.stop()

                # 2. Admin whitelisted: test busy guard, up-to-date /update, real /update -> restart -> ready notice!
                platform.sent_messages.clear()
                platform.ws_ready.clear()

                pull_state = {"mode": "uptodate"}
                plugin_synced_count = {"n": 0}
                deps_called = {"n": 0}

                async def _fake_pull(_repo: Path) -> GitUpdateResult:
                    if pull_state["mode"] == "uptodate":
                        return GitUpdateResult(ok=True, updated=False, old_commit="aaaa111", new_commit="aaaa111", new_oneline="aaaa111 same")
                    return GitUpdateResult(
                        ok=True,
                        updated=True,
                        old_commit="aaaa111",
                        new_commit="bbbb222",
                        new_oneline="bbbb222 add cool feature",
                        changed_files=["pyproject.toml", "src/mochipaw/main.py"],
                        commits_summary="bbbb222 add cool feature",
                        deps_changed=True,
                    )

                def _fake_plugin_sync() -> dict[str, Any]:
                    plugin_synced_count["n"] += 1
                    return {"plugin_dir": str(root)}

                async def _fake_deps(_repo: Path) -> tuple[bool, str]:
                    deps_called["n"] += 1
                    return True, "依赖清单已同步"

                data_dir = root / "data_admin"
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(data_dir), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_ADMIN"],
                        inbound_media_dir=str(root / "inbound"),
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                        streaming_enabled=False,
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="stream-json",
                        workdir=str(root),
                        prewarm_on_startup=False,
                        mcp_port=0,
                        sessions_file=str(data_dir / "agy_sessions.json"),
                    ),
                )
                svc = AgyQQBridgeService(
                    cfg,
                    agy_command_override=[sys.executable, str(mock_script)],
                    repo_dir=root,
                    git_pull_override=_fake_pull,
                    plugin_sync_override=_fake_plugin_sync,
                    deps_sync_override=_fake_deps,
                )
                await svc.start()
                await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)

                    # Busy task blocks /restart (without force)
                    gate = asyncio.Event()

                    async def _busy_job(_rec: TaskRecord, ev: asyncio.Event) -> str:
                        t1 = asyncio.create_task(gate.wait())
                        t2 = asyncio.create_task(ev.wait())
                        _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                        for p in pending:
                            p.cancel()
                            try:
                                await p
                            except asyncio.CancelledError:
                                pass
                        return "done"

                    svc.task_manager.start_background_task("测试挂机中", _busy_job, SessionContext(session_id="s"))
                    await platform.push_c2c_event("m_busy_1", "OPENID_ADMIN", "/restart", seq=2)
                    for _ in range(40):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("/restart force", platform.sent_messages[0]["payload"]["content"])
                    self.assertFalse(svc.restart_requested)

                    # Cancel busy task cleanly (cancelled tasks skip reverse-wakeup)
                    await svc.task_manager.cancel_task()
                    before_upd_idx = len(platform.sent_messages)

                    # /update when already up-to-date
                    await platform.push_c2c_event("m_upd_same", "OPENID_ADMIN", "/update", seq=3)
                    for _ in range(40):
                        if len(platform.sent_messages) >= before_upd_idx + 1:
                            break
                        await asyncio.sleep(0.05)
                    same_txt = (
                        platform.sent_messages[before_upd_idx]["payload"].get("content")
                        or (platform.sent_messages[before_upd_idx]["payload"].get("markdown") or {}).get("content", "")
                    )
                    self.assertIn("当前已是最新版本", same_txt)
                    self.assertFalse(svc.restart_requested)

                    # /update with new commit -> syncs plugin & deps, saves restart notice, triggers restart!
                    before_new_idx = len(platform.sent_messages)
                    pull_state["mode"] = "new"
                    await platform.push_c2c_event("m_upd_new", "OPENID_ADMIN", "/update", seq=4)
                    await asyncio.wait_for(svc.wait_until_stopped(), timeout=5.0)
                    self.assertTrue(svc.restart_requested)
                    self.assertEqual(plugin_synced_count["n"], 1)
                    self.assertEqual(deps_called["n"], 1)
                    new_txts = [
                        (m["payload"].get("content") or (m["payload"].get("markdown") or {}).get("content", ""))
                        for m in platform.sent_messages[before_new_idx:]
                    ]
                    self.assertTrue(any("aaaa111 → bbbb222" in t for t in new_txts), f"Unexpected messages: {new_txts}")

                    # Debounce rejects duplicate /restart once restart is already in progress
                    dup_reply = await svc._handle_quick_command(
                        OfficialQQMessage(msg_id="m_dup", user_openid="OPENID_ADMIN", text="/restart")
                    )
                    self.assertIn("正在重启", dup_reply or "")
                finally:
                    await svc.stop()

                # 3. Simulate respawned fresh service instance -> reads restart_notice.json & actively notifies QQ!
                platform.sent_messages.clear()
                platform.ws_ready.clear()
                svc2 = AgyQQBridgeService(
                    cfg,
                    agy_command_override=[sys.executable, str(mock_script)],
                    repo_dir=Path(__file__).resolve().parents[1],
                    plugin_sync_override=_fake_plugin_sync,
                )
                await svc2.start()
                try:
                    for _ in range(60):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(len(platform.sent_messages), 1)
                    ready_txt = platform.sent_messages[0]["payload"]["content"]
                    self.assertIn("已重启就绪", ready_txt)
                    self.assertIn("/update", ready_txt)
                    self.assertIn("依赖清单已同步", ready_txt)
                    # Notice file must be consumed (deleted) so it won't fire again
                    self.assertFalse((data_dir / "restart_notice.json").exists())
                finally:
                    await svc2.stop()
            finally:
                await platform.stop()

    async def test_git_pull_ff_only_aborts_on_dirty_repo_and_pulls_clean_ff(self) -> None:
        import subprocess
        from mochipaw.bridge.lifecycle import run_git_pull_ff_only

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "remote.git"
            work_a = root / "work_a"
            work_b = root / "work_b"

            def _git(cwd: Path, *args: str) -> None:
                subprocess.run(
                    ["git", *args],
                    cwd=str(cwd),
                    check=True,
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                )

            bare.mkdir()
            _git(bare, "init", "--bare")
            _git(root, "clone", str(bare), str(work_a))
            _git(work_a, "config", "user.email", "test@example.com")
            _git(work_a, "config", "user.name", "Tester")
            (work_a / "hello.txt").write_text("v1\n", encoding="utf-8")
            (work_a / "pyproject.toml").write_text('version = "0.1.0"\n', encoding="utf-8")
            _git(work_a, "add", ".")
            _git(work_a, "commit", "-m", "init v1")
            _git(work_a, "push", "-u", "origin", "HEAD")

            _git(root, "clone", str(bare), str(work_b))
            _git(work_b, "config", "user.email", "test@example.com")
            _git(work_b, "config", "user.name", "Tester")

            # 1. Clean & already up-to-date
            r_same = await run_git_pull_ff_only(work_b, proxy_url="none")
            self.assertTrue(r_same.ok)
            self.assertFalse(r_same.updated)

            # 2. Push new commit from work_a modifying pyproject.toml
            (work_a / "pyproject.toml").write_text('version = "0.2.0"\n', encoding="utf-8")
            _git(work_a, "add", "pyproject.toml")
            _git(work_a, "commit", "-m", "bump version to 0.2.0")
            _git(work_a, "push")

            # 3. Dirty tracked file in work_b -> must abort cleanly without overwriting!
            (work_b / "hello.txt").write_text("local dirty edit\n", encoding="utf-8")
            r_dirty = await run_git_pull_ff_only(work_b, proxy_url="none")
            self.assertFalse(r_dirty.ok)
            self.assertIn("未提交改动", r_dirty.error_output)
            self.assertEqual((work_b / "hello.txt").read_text(encoding="utf-8"), "local dirty edit\n")

            # 4. Revert local dirty file -> clean fast-forward succeeds and flags deps_changed!
            _git(work_b, "checkout", "--", "hello.txt")
            r_ff = await run_git_pull_ff_only(work_b, proxy_url="none")
            self.assertTrue(r_ff.ok)
            self.assertTrue(r_ff.updated)
            self.assertTrue(r_ff.deps_changed)
            self.assertIn("bump version to 0.2.0", r_ff.commits_summary)
            self.assertIn('version = "0.2.0"', (work_b / "pyproject.toml").read_text(encoding="utf-8"))

    async def test_inbound_filename_sanitization_and_classification(self) -> None:
        from mochipaw.bot.qq_official import (
            classify_inbound_attachment,
            extract_content_disposition_filename,
            sanitize_inbound_filename,
        )

        # Path traversal & Windows reserved/illegal characters
        self.assertEqual(sanitize_inbound_filename("../../etc/基建换班.json"), ("基建换班", ".json"))
        self.assertEqual(sanitize_inbound_filename(r"..\..\Windows\win.ini"), ("win", ".ini"))
        self.assertEqual(sanitize_inbound_filename(r"C:\Users\kanna\plan<1>:?.YAML"), ("plan_1", ".yaml"))
        self.assertEqual(sanitize_inbound_filename("CON.txt"), ("_CON", ".txt"))
        self.assertEqual(sanitize_inbound_filename("../../.."), ("", ""))
        self.assertEqual(sanitize_inbound_filename(".env"), ("env", ""))

        # RFC 5987 Content-Disposition parsing
        self.assertEqual(
            extract_content_disposition_filename("attachment; filename*=UTF-8''%E6%8D%A2%E7%8F%AD.json"),
            "换班.json",
        )
        self.assertEqual(
            extract_content_disposition_filename('attachment; filename="maa_plan.yaml"'),
            "maa_plan.yaml",
        )

        # Allowlist classification (images vs non-image documents vs blocked binaries)
        self.assertEqual(classify_inbound_attachment(".json", "file"), ("file", ".json"))
        self.assertEqual(classify_inbound_attachment(".json", "application/octet-stream"), ("file", ".json"))
        self.assertEqual(classify_inbound_attachment(".yaml", ""), ("file", ".yaml"))
        self.assertEqual(classify_inbound_attachment(".log", "text/plain; charset=utf-8"), ("file", ".log"))
        self.assertEqual(classify_inbound_attachment(".zip", "application/zip"), ("file", ".zip"))
        self.assertEqual(classify_inbound_attachment(".png", "image/png"), ("image", ".png"))
        self.assertEqual(classify_inbound_attachment("", "application/json; charset=utf-8"), ("file", ".json"))
        self.assertEqual(classify_inbound_attachment("", "image/webp"), ("image", ".webp"))
        # Spoofed MIME cannot bypass explicit disallowed extension
        self.assertEqual(classify_inbound_attachment(".exe", "image/png"), (None, ".exe"))
        self.assertEqual(classify_inbound_attachment(".exe", "text/plain"), (None, ".exe"))
        self.assertEqual(classify_inbound_attachment("", "video/mp4"), (None, ""))

    async def test_qq_c2c_inbound_non_image_and_mixed_attachments_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_agy.py"
            mock_script.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")

            inbound_dir = root / "custom_inbound"
            data_dir = root / "data"
            fake_home = root / "home"

            platform = _MockQQPlatform()
            await platform.start()
            base_url = f"http://127.0.0.1:{platform.http_port}"
            shift_json_bytes = json.dumps(
                {"title": "基建三班倒", "plans": [{"name": "早班", "rooms": {}}]},
                ensure_ascii=False,
            ).encode("utf-8")
            fake_png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
            yaml_bytes = b"mode: auto\ninterval: 60\n"
            oversize_bytes = b"x" * 4096

            platform.download_files["/downloads/shift"] = (
                shift_json_bytes,
                "application/octet-stream",
                {},
            )
            platform.download_files["/downloads/shot"] = (
                fake_png_bytes,
                "image/png",
                {},
            )
            platform.download_files["/downloads/cd_yaml"] = (
                yaml_bytes,
                "application/octet-stream",
                {"Content-Disposition": "attachment; filename*=UTF-8''%E9%85%8D%E7%BD%AE.yaml"},
            )
            platform.download_files["/downloads/big_stream"] = (
                oversize_bytes,
                "text/plain",
                {},
            )
            platform.download_files["/downloads/evil_exe"] = (
                b"MZfake",
                "application/x-msdownload",
                {},
            )

            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=False, mock_mode=True),
                    runtime=RuntimeConfig(
                        data_dir=str(data_dir),
                        screenshot_dir=str(data_dir / "screenshots"),
                    ),
                    qq_official=QQOfficialConfig(
                        app_id="app_att",
                        client_secret="sec_att",
                        allowed_openids=["OPENID_ATT"],
                        inbound_media_dir=str(inbound_dir),
                        inbound_max_file_bytes=2048,
                        streaming_enabled=False,
                        api_base_url=base_url,
                        token_url=f"{base_url}/app/getAppAccessToken",
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="stream-json",
                        workdir=str(root),
                        proxy_url="none",
                        mcp_port=0,
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=False,
                        progress_hint_seconds=0,
                        sessions_file=str(data_dir / "agy_sessions.json"),
                    ),
                )

                # Verify plugin_installer grants read_file for custom inbound_media_dir outside data_dir
                inst = install_agy_plugin(cfg, config_path=root / "config.yaml", mode="http", home_dir=fake_home)
                added_perms = inst["added_permissions"]
                self.assertTrue(
                    any(p.startswith("read_file(") and "custom_inbound" in p for p in added_perms),
                    f"Expected read_file permission for custom inbound dir, got: {added_perms}",
                )

                svc = AgyQQBridgeService(cfg, agy_command_override=[sys.executable, str(mock_script)])
                await svc.start()
                await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)

                    # 1. Mixed message: traversal filename JSON (content_type="file") + PNG image
                    await platform.push_c2c_event(
                        "msg_mix_1",
                        "OPENID_ATT",
                        "帮我看看这个基建换班表",
                        seq=2,
                        attachments=[
                            {
                                "url": f"{base_url}/downloads/shift",
                                "filename": "../../基建换班.json",
                                "content_type": "file",
                                "size": len(shift_json_bytes),
                            },
                            {
                                "url": f"{base_url}/downloads/shot",
                                "filename": "ui_shot.png",
                                "content_type": "image/png",
                                "size": len(fake_png_bytes),
                            },
                        ],
                    )
                    for _ in range(80):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)

                    def _sent_text(idx: int) -> str:
                        pl = platform.sent_messages[idx]["payload"]
                        return str(pl.get("content") or (pl.get("markdown") or {}).get("content") or "")

                    self.assertEqual(len(platform.sent_messages), 1)
                    reply1 = _sent_text(0)
                    self.assertIn("帮我看看这个基建换班表", reply1)
                    self.assertIn("[用户附带普通文件:", reply1)
                    self.assertIn("文件名: 基建换班.json", reply1)
                    self.assertIn("类型: .json", reply1)
                    self.assertIn("请用 read_file 读取文件内容", reply1)
                    self.assertIn("[用户附带图片文件:", reply1)
                    self.assertIn("文件名: ui_shot.png", reply1)

                    saved_jsons = list(inbound_dir.glob("*_基建换班.json"))
                    self.assertEqual(len(saved_jsons), 1)
                    self.assertEqual(saved_jsons[0].read_bytes(), shift_json_bytes)
                    # Verify nothing escaped inbound_dir via "../"
                    self.assertFalse((root / "基建换班.json").exists())

                    # 2. Bare non-image file upload (no text, filename only in Content-Disposition)
                    await platform.push_c2c_event(
                        "msg_bare_yaml",
                        "OPENID_ATT",
                        "",
                        seq=3,
                        attachments=[
                            {
                                "url": f"{base_url}/downloads/cd_yaml",
                                "content_type": "file",
                            }
                        ],
                    )
                    for _ in range(80):
                        if len(platform.sent_messages) >= 2:
                            break
                        await asyncio.sleep(0.05)

                    self.assertEqual(len(platform.sent_messages), 2)
                    reply2 = _sent_text(1)
                    self.assertIn("[用户附带普通文件:", reply2)
                    self.assertIn("文件名: 配置.yaml", reply2)
                    self.assertIn("类型: .yaml", reply2)
                    saved_yamls = list(inbound_dir.glob("*_配置.yaml"))
                    self.assertEqual(len(saved_yamls), 1)
                    self.assertEqual(saved_yamls[0].read_bytes(), yaml_bytes)

                    # 3. Rejected-only attachments (oversize via metadata, oversize via stream, blocked .exe)
                    # Must not download blocked .exe or metadata-oversize file, must not save oversize stream,
                    # and must reply directly to QQ without wasting an AGY turn.
                    files_before = set(inbound_dir.iterdir())
                    await platform.push_c2c_event(
                        "msg_rejected_only",
                        "OPENID_ATT",
                        "",
                        seq=4,
                        attachments=[
                            {
                                "url": f"{base_url}/downloads/evil_exe",
                                "filename": "dropper.exe",
                                "content_type": "application/octet-stream",
                                "size": 6,
                            },
                            {
                                "url": f"{base_url}/downloads/big_stream",
                                "filename": "huge_meta.json",
                                "content_type": "application/json",
                                "size": 99999,
                            },
                            {
                                "url": f"{base_url}/downloads/big_stream",
                                "filename": "huge_stream.txt",
                                "content_type": "text/plain",
                            },
                        ],
                    )
                    for _ in range(80):
                        if len(platform.sent_messages) >= 3:
                            break
                        await asyncio.sleep(0.05)

                    self.assertEqual(len(platform.sent_messages), 3)
                    reply3 = _sent_text(2)
                    self.assertIn("未能接收", reply3)
                    self.assertIn("dropper.exe", reply3)
                    self.assertIn("不支持的文件类型", reply3)
                    self.assertIn("huge_meta.json", reply3)
                    self.assertIn("huge_stream.txt", reply3)
                    self.assertIn("超过上限", reply3)
                    # Blocked .exe must never have triggered an HTTP GET
                    self.assertNotIn("/downloads/evil_exe", platform.download_requests)
                    # No new files saved to disk for rejected attachments
                    self.assertEqual(set(inbound_dir.iterdir()), files_before)
                finally:
                    await svc.stop()
            finally:
                await platform.stop()

    def test_resolve_dsh_command_and_parse_acp_config_options(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Parse grouped DSH configOptions (models + reasoning_effort)
            raw_opts = [
                {
                    "id": "model",
                    "name": "Model",
                    "category": "model",
                    "type": "select",
                    "currentValue": '["deepseek-official","deepseek-v4-flash"]',
                    "options": [
                        {
                            "group": "deepseek-official",
                            "name": "DeepSeek",
                            "options": [
                                {"value": '["deepseek-official","deepseek-v4-flash"]', "name": "deepseek-v4-flash"},
                                {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                            ],
                        },
                        {
                            "group": "deepseek-account",
                            "name": "DeepSeek Account",
                            "options": [
                                {"value": '["deepseek-account","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                            ],
                        },
                    ],
                },
                {
                    "id": "reasoning_effort",
                    "name": "Reasoning effort",
                    "category": "thought_level",
                    "type": "select",
                    "currentValue": "high",
                    "options": [
                        {"value": "off", "name": "Off"},
                        {"value": "low", "name": "Low"},
                        {"value": "high", "name": "High"},
                        {"value": "max", "name": "Max"},
                    ],
                },
            ]
            parsed = parse_acp_config_options(raw_opts)
            self.assertEqual(parsed["model_config_id"], "model")
            self.assertEqual(parsed["current_model"], '["deepseek-official","deepseek-v4-flash"]')
            self.assertEqual(len(parsed["models"]), 3)
            self.assertIn(('["deepseek-official","deepseek-v4-pro"]', "DeepSeek-V4-Pro (DeepSeek)"), parsed["models"])
            self.assertIn(('["deepseek-account","deepseek-v4-pro"]', "DeepSeek-V4-Pro (DeepSeek Account)"), parsed["models"])
            self.assertEqual(parsed["effort_config_id"], "reasoning_effort")
            self.assertEqual(parsed["current_effort"], "high")
            self.assertEqual([e[0] for e in parsed["efforts"]], ["off", "low", "high", "max"])

            # Fake npm layout on Windows: dsh.cmd + sibling node.exe + node_modules/@deepseek-ai/dsh/lib/bin.js
            if sys.platform.startswith("win"):
                npm_dir = root / "npm"
                bin_js = npm_dir / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
                bin_js.parent.mkdir(parents=True)
                bin_js.write_text("// stub", encoding="utf-8")
                node_exe = npm_dir / "node.exe"
                node_exe.write_text("stub", encoding="utf-8")
                dsh_cmd = npm_dir / "dsh.cmd"
                dsh_cmd.write_text("@echo off", encoding="utf-8")

                argv = resolve_dsh_command(str(dsh_cmd), profile="acp", extra_patches=["p1.yml"])
                self.assertEqual(
                    argv,
                    [str(node_exe.resolve()), str(bin_js.resolve()), "--profile", "acp", "--patch", "p1.yml"],
                )

    async def test_sessions_migration_from_agy_sessions_and_backend_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy_file = root / "agy_sessions.json"
            new_file = root / "acp_sessions.json"
            legacy_file.write_text(
                json.dumps(
                    {
                        "conversations": {"USER1": "agy-conv-1", "USER1::persona:claude": "agy-conv-claude"},
                        "models": {"USER1": "claude-sonnet-5-5-high"},
                        "efforts": {"USER1": "high"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            agy_cfg = AcpBridgeConfig(backend="agy", sessions_file=str(new_file))
            agy_runner = AcpRunner(agy_cfg)
            self.assertEqual(agy_runner.get_conversation_id("USER1"), "agy-conv-1")
            self.assertEqual(agy_runner.effective_model("USER1"), "claude-sonnet-5-5-high")
            self.assertEqual(agy_runner.known_session_keys(), ["USER1"])

            # DSH backend sees the migrated session file but isolates its own conversations/models/efforts
            dsh_cfg = AcpBridgeConfig(backend="dsh", prewarm_on_startup=False, sessions_file=str(new_file))
            dsh_runner = AcpRunner(dsh_cfg)
            self.assertIsNone(dsh_runner.get_conversation_id("USER1"))
            self.assertEqual(dsh_runner.effective_model("USER1"), "")
            dsh_runner._conversations[dsh_runner._conv_storage_key("USER1", "deepseek")] = "dsh-conv-99"
            await dsh_runner.set_model("USER1", '["deepseek-official","deepseek-v4-pro"]')
            await dsh_runner.set_effort("USER1", "max")
            # Persisted under ::backend:dsh without disturbing legacy AGY keys
            saved = json.loads(new_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["conversations"]["USER1"], "agy-conv-1")
            self.assertEqual(saved["models"]["USER1"], "claude-sonnet-5-5-high")
            self.assertIn("USER1::backend:dsh", saved["models"])
            self.assertEqual(AcpRunner(agy_cfg).get_conversation_id("USER1"), "agy-conv-1")

    async def test_dsh_acp_bridge_end_to_end_mcp_permission_models_and_callback(self) -> None:
        mock_dsh_acp_script = r'''
import json, sys, urllib.request, uuid
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

args = sys.argv[1:]
profile = args[args.index("--profile") + 1] if "--profile" in args else ""
patches = [args[i + 1] for i, a in enumerate(args) if a == "--patch" and i + 1 < len(args)]
patch_contents = []
for p in patches:
    try:
        with open(p, encoding="utf-8") as fh:
            patch_contents.append(fh.read())
    except Exception:
        patch_contents.append("")

mcp_url = ""
cur_model = '["deepseek-official","deepseek-v4-flash"]'
cur_effort = "high"
sessions = {}
closed_sessions = []

def _config_options():
    return [
        {
            "id": "model",
            "name": "Model",
            "category": "model",
            "type": "select",
            "currentValue": cur_model,
            "options": [
                {
                    "group": "deepseek-official",
                    "name": "DeepSeek",
                    "options": [
                        {"value": '["deepseek-official","deepseek-v4-flash"]', "name": "DeepSeek-V4-Flash"},
                        {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                    ],
                },
            ],
        },
        {
            "id": "reasoning_effort",
            "name": "Reasoning effort",
            "category": "thought_level",
            "type": "select",
            "currentValue": cur_effort,
            "options": [
                {"value": "off", "name": "Off"},
                {"value": "low", "name": "Low"},
                {"value": "high", "name": "High"},
                {"value": "max", "name": "Max"},
            ],
        },
    ]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "initialize":
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "deepseek-harness-acp", "version": "0.0.1"},
                "agentCapabilities": {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}, "list": {}, "resume": {}}},
            },
        }), flush=True)
    elif method == "session/new":
        # Validate standard DSH ACP contract: HTTP mcpServers list headers, NO _meta
        if "_meta" in params:
            print(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "_meta unsupported"}}), flush=True)
            continue
        servers = params.get("mcpServers") or []
        for s in servers:
            if s.get("type") == "http":
                assert isinstance(s.get("headers"), list), "DSH requires list of {name, value} headers"
                mcp_url = s["url"]
        sid = "dsh-sess-" + uuid.uuid4().hex[:6]
        sessions[sid] = True
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": _config_options()}}), flush=True)
    elif method == "session/set_mode":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "mode unsupported"}}), flush=True)
    elif method == "session/set_config_option":
        cid = params.get("configId")
        val = params.get("value")
        if cid == "model":
            cur_model = val
        elif cid == "reasoning_effort":
            cur_effort = val
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": _config_options()}}), flush=True)
    elif method == "session/close":
        closed_sessions.append(params.get("sessionId"))
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
    elif method == "session/prompt":
        sid = params.get("sessionId")
        text = "\n".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))
        if "截屏" in text and mcp_url:
            # Ask ACP client permission just like @deepseek-ai/dsh-acp does
            perm_id = 9001
            print(json.dumps({
                "jsonrpc": "2.0",
                "id": perm_id,
                "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": "tc1", "title": "screen_capture"},
                    "options": [{"optionId": "allow-once", "name": "Allow", "kind": "allow_once"}],
                },
            }), flush=True)
            perm_resp = json.loads(sys.stdin.readline())
            assert perm_resp["result"]["outcome"]["optionId"] == "allow-once"
            print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "tc1", "title": "screen_capture", "status": "in_progress"}}}), flush=True)
            req_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "screen_capture", "arguments": {"send_to_qq": True, "include_ocr": False}}}).encode("utf-8")
            req = urllib.request.Request(mcp_url, data=req_body, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as resp:
                resp.read()
            reply = f"DSH已通过HTTP-MCP截屏(profile={profile},model={cur_model},effort={cur_effort},patches={len(patches)},persona_ok={'哈基米' in ''.join(patch_contents)})"
        elif "[系统后台任务完成回调]" in text:
            reply = f"DSH收到后台回调(model={cur_model})"
        else:
            reply = f"DSH回复:{text}"

        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": 1200, "size": 64000}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mock_script = root / "mock_dsh_acp.py"
            mock_script.write_text(mock_dsh_acp_script, encoding="utf-8")
            persona_file = root / "deepseek.md"
            persona_file.write_text("# 角色设定：哈基米\n【身份】你是「哈基米」", encoding="utf-8")
            extra_patch = root / "extra.yml"
            extra_patch.write_text("- id: test\n", encoding="utf-8")

            platform = _MockQQPlatform(allow_stream_messages=True)
            await platform.start()
            base_url = f"http://127.0.0.1:{platform.http_port}"
            try:
                cfg = AppConfig(
                    qq_official=QQOfficialConfig(
                        app_id="APP1",
                        client_secret="SEC1",
                        allowed_openids=["OPENID_DSH"],
                        api_base_url=base_url,
                        token_url=f"{base_url}/app/getAppAccessToken",
                        streaming_enabled=True,
                        stream_throttle_ms=300,
                    ),
                    acp_bridge=AcpBridgeConfig(
                        backend="dsh",
                        dsh_profile="acp",
                        dsh_patch=str(extra_patch),
                        workdir=str(root),
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        sessions_file=str(root / "data" / "acp_sessions.json"),
                        personas={"deepseek": str(persona_file)},
                    ),
                    arknights=ArknightsConfig(maa_dir=str(root / "maa"), mock_mode=True),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                )

                async def _fake_git_pull(_repo: Path) -> Any:
                    from mochipaw.bridge.lifecycle import GitUpdateResult

                    return GitUpdateResult(ok=True, updated=True, old_commit="aaa", new_commit="bbb", new_oneline="bbb test")

                plugin_sync_calls: list[bool] = []
                svc = AcpQQBridgeService(
                    config=cfg,
                    acp_command_override=[sys.executable, str(mock_script)],
                    repo_dir=root,
                    git_pull_override=_fake_git_pull,
                )
                self.assertEqual(svc.acp.backend, "dsh")
                self.assertFalse(svc.acp.supports_steering)
                await svc.start()
                await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                try:
                    # 1. Pre-warmed via /model list command -> fetches live models from DSH configOptions
                    await platform.push_c2c_event("m1", "OPENID_DSH", "/model", seq=1)
                    for _ in range(80):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    model_list_msg = platform.sent_messages[0]["payload"]["content"]
                    self.assertIn("DSH", model_list_msg)
                    self.assertIn("DeepSeek-V4-Pro", model_list_msg)
                    self.assertIn("reasoning_effort" if False else "off|low|high|max", model_list_msg)

                    # 2. Switch model & effort via standard session/set_config_option
                    await platform.push_c2c_event("m2", "OPENID_DSH", "/model 2", seq=2)
                    await platform.push_c2c_event("m3", "OPENID_DSH", "/effort max", seq=3)
                    for _ in range(80):
                        if len(platform.sent_messages) >= 3:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("DeepSeek-V4-Pro", platform.sent_messages[1]["payload"]["content"])
                    self.assertIn("max", platform.sent_messages[2]["payload"]["content"])

                    # 3. User prompt triggers permission approval + real HTTP MCP screen_capture(send_to_qq=True)
                    await platform.push_c2c_event("m4", "OPENID_DSH", "截屏给我看", seq=4)
                    for _ in range(100):
                        has_media = any("media" in m["payload"] for m in platform.sent_messages)
                        has_txt = any(
                            "DSH已通过HTTP-MCP截屏" in (f["payload"].get("content_raw") or "")
                            and f["payload"].get("input_state") == 10
                            for f in platform.stream_frames
                        )
                        if has_media and has_txt:
                            break
                        await asyncio.sleep(0.05)
                    stream_txt = " ".join((f["payload"].get("content_raw") or "") for f in platform.stream_frames)
                    self.assertIn("profile=acp", stream_txt)
                    self.assertIn("deepseek-v4-pro", stream_txt)
                    self.assertIn("effort=max", stream_txt)
                    self.assertIn("patches=2", stream_txt)
                    self.assertIn("persona_ok=True", stream_txt)
                    self.assertTrue(any("media" in m["payload"] for m in platform.sent_messages))

                    # 4. /usage prints token context usage cleanly on DSH backend
                    before_cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("m5", "OPENID_DSH", "/usage", seq=5)
                    for _ in range(60):
                        if len(platform.sent_messages) > before_cnt:
                            break
                        await asyncio.sleep(0.05)
                    usage_reply = platform.sent_messages[-1]["payload"]["content"]
                    self.assertIn("1,200 / 64,000 tokens", usage_reply)

                    # 5. Background task completion triggers DSH reverse-wakeup
                    async def _bg_job(rec: TaskRecord, _ev: asyncio.Event) -> str:
                        await asyncio.sleep(0.08)
                        rec.metadata["qq_openid"] = "OPENID_DSH"
                        return "DSH后台完成"

                    before_cb = len(platform.sent_messages)
                    svc.task_manager.start_background_task(
                        name="DSH背景任务",
                        runner=_bg_job,
                        ctx=SessionContext(session_id="mcp:acp-qq"),
                        exclusive=True,
                    )
                    def _msg_txt(m: dict[str, Any]) -> str:
                        pl = m.get("payload") or {}
                        md = pl.get("markdown") or {}
                        return str(md.get("content") or pl.get("content") or "")

                    for _ in range(80):
                        if any("DSH收到后台回调" in _msg_txt(m) for m in platform.sent_messages[before_cb:]):
                            break
                        await asyncio.sleep(0.05)
                    self.assertTrue(
                        any("DSH收到后台回调" in _msg_txt(m) for m in platform.sent_messages[before_cb:]),
                        f"Missing callback reply in {platform.sent_messages[before_cb:]}",
                    )

                    # 6. /update skips install_agy_plugin cleanly on DSH backend
                    before_upd = len(platform.sent_messages)
                    await platform.push_c2c_event("m6", "OPENID_DSH", "/update", seq=6)
                    for _ in range(60):
                        if len(platform.sent_messages) > before_upd:
                            break
                        await asyncio.sleep(0.05)
                    upd_reply = platform.sent_messages[-1]["payload"]["content"]
                    self.assertIn("无需插件同步", upd_reply)
                    self.assertEqual(plugin_sync_calls, [])
                finally:
                    await svc.stop()
            finally:
                await platform.stop()

    async def test_acp_backend_hot_switch_persistence_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sess_file = root / "acp_sessions.json"
            cfg = AcpBridgeConfig(
                backend="agy",
                model="gemini-4-neon-high",
                effort="xhigh",
                prewarm_on_startup=False,
                sessions_file=str(sess_file),
            )
            overrides = {
                "agy": [sys.executable, "-c", "pass"],
                "dsh": [sys.executable, "-c", "pass"],
            }
            runner = AcpRunner(cfg, command_overrides_by_backend=overrides)

            # Default config -> AGY inherits config.model & config.effort
            self.assertEqual(runner.effective_backend("U1"), "agy")
            self.assertEqual(runner.get_backend_override("U1"), "")
            self.assertEqual(runner.effective_model("U1"), "gemini-4-neon-high")
            self.assertEqual(runner.effective_effort("U1"), "xhigh")
            self.assertTrue(runner.supports_steering_for("U1"))
            self.assertTrue(runner.supports_usage_cli_for("U1"))
            self.assertIn("xhigh", [e[0] for e in runner.available_efforts("U1")])

            # Switch to DSH -> AGY config.model/effort do NOT leak into DSH
            info = await runner.set_backend("U1", "dsh")
            self.assertTrue(info["changed"])
            self.assertEqual(info["old_backend"], "agy")
            self.assertEqual(info["new_backend"], "dsh")
            self.assertEqual(runner.effective_backend("U1"), "dsh")
            self.assertEqual(runner.get_backend_override("U1"), "dsh")
            self.assertEqual(runner.effective_model("U1"), "")
            self.assertEqual(runner.effective_effort("U1"), "")
            self.assertFalse(runner.supports_steering_for("U1"))
            self.assertFalse(runner.supports_usage_cli_for("U1"))
            self.assertEqual([e[0] for e in runner.available_efforts("U1")], ["off", "low", "high", "max"])

            # Reloaded runner restores persisted backend override
            saved = json.loads(sess_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["backends"]["U1"], "dsh")
            runner2 = AcpRunner(cfg, command_overrides_by_backend=overrides)
            self.assertEqual(runner2.effective_backend("U1"), "dsh")
            self.assertEqual(runner2.effective_model("U1"), "")

            # /backend default resets override cleanly
            info_def = await runner2.set_backend("U1", "default")
            self.assertTrue(info_def["changed"])
            self.assertEqual(info_def["new_backend"], "agy")
            self.assertEqual(runner2.get_backend_override("U1"), "")
            self.assertEqual(runner2.effective_model("U1"), "gemini-4-neon-high")

    async def test_acp_qq_bridge_live_hot_switch_between_agy_and_dsh(self) -> None:
        mock_agy_script = r'''
import json, sys
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

assert "acp" in sys.argv[1:]
sid = "agy-sess-1"
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}), flush=True)
    elif method in ("session/new", "session/resume"):
        used_sid = params.get("sessionId") or sid
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": used_sid,
                "models": {
                    "currentModelId": "gemini-4-neon-high",
                    "availableModels": [{"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon"}],
                },
            },
        }), flush=True)
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
    elif method == "session/prompt":
        cur_sid = params.get("sessionId") or sid
        txt = "\n".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))
        reply = f"AGY_REPLY:{cur_sid}:{txt}"
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": cur_sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
'''
        mock_dsh_script = r'''
import json, sys
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

assert "--profile" in sys.argv[1:]
sid = "dsh-sess-1"
mcp_url = ""
cur_model = '["deepseek-official","deepseek-v4-pro"]'
cur_effort = "high"

def _opts():
    return [
        {
            "id": "model",
            "category": "model",
            "currentValue": cur_model,
            "options": [
                {"value": '["deepseek-official","deepseek-v4-flash"]', "name": "DeepSeek-V4-Flash"},
                {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
            ],
        },
        {
            "id": "reasoning_effort",
            "category": "thought_level",
            "currentValue": cur_effort,
            "options": [
                {"value": "off", "name": "Off"},
                {"value": "low", "name": "Low"},
                {"value": "high", "name": "High"},
                {"value": "max", "name": "Max"},
            ],
        },
    ]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}), flush=True)
    elif method in ("session/new", "session/resume"):
        for s in params.get("mcpServers") or []:
            if s.get("type") == "http":
                mcp_url = s["url"]
        used_sid = params.get("sessionId") or sid
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": used_sid, "configOptions": _opts()}}), flush=True)
    elif method == "session/close":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
    elif method == "session/prompt":
        cur_sid = params.get("sessionId") or sid
        txt = "\n".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))
        reply = f"DSH_REPLY:{cur_sid}:{txt}|mcp={mcp_url}"
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": cur_sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_script = root / "mock_agy.py"
            dsh_script = root / "mock_dsh.py"
            agy_script.write_text(mock_agy_script, encoding="utf-8")
            dsh_script.write_text(mock_dsh_script, encoding="utf-8")

            platform = _MockQQPlatform(allow_stream_messages=False)
            await platform.start()
            base_url = f"http://127.0.0.1:{platform.http_port}"
            try:
                cfg = AppConfig(
                    qq_official=QQOfficialConfig(
                        app_id="APP1",
                        client_secret="SEC1",
                        allowed_openids=["OPENID_HOT"],
                        api_base_url=base_url,
                        token_url=f"{base_url}/app/getAppAccessToken",
                        streaming_enabled=False,
                        markdown_mode="text",
                    ),
                    acp_bridge=AcpBridgeConfig(
                        backend="agy",
                        model="gemini-4-neon-high",
                        effort="high",
                        workdir=str(root),
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=True,
                        sessions_file=str(root / "data" / "acp_sessions.json"),
                    ),
                    arknights=ArknightsConfig(maa_dir=str(root / "maa"), mock_mode=True),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                )
                svc = AcpQQBridgeService(
                    config=cfg,
                    acp_command_overrides={
                        "agy": [sys.executable, str(agy_script)],
                        "dsh": [sys.executable, str(dsh_script)],
                    },
                    repo_dir=root,
                )
                await svc.start()
                await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)
                mcp_port_before = svc.mcp_server.bound_port
                try:
                    def _msg_txt(m: dict[str, Any]) -> str:
                        pl = m.get("payload") or {}
                        md = pl.get("markdown") or {}
                        return str(md.get("content") or pl.get("content") or "")

                    # 1. Chat on AGY initially
                    await platform.push_c2c_event("h1", "OPENID_HOT", "你好AGY", seq=1)
                    for _ in range(80):
                        if len(platform.sent_messages) >= 1:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("AGY_REPLY:agy-sess-1:你好AGY", _msg_txt(platform.sent_messages[-1]))

                    # 2. Query /backend
                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h2", "OPENID_HOT", "/backend", seq=2)
                    for _ in range(60):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    q_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("当前 Agent 后端：AGY", q_txt)
                    self.assertIn("dsh — DeepSeek Harness（✅ 可用）", q_txt)

                    # 3. Invalid backend
                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h3", "OPENID_HOT", "/backend invalid_one", seq=3)
                    for _ in range(60):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("不支持的后端", _msg_txt(platform.sent_messages[-1]))

                    # 4. Hot-switch AGY -> DSH without restarting MCP Server
                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h4", "OPENID_HOT", "/backend dsh", seq=4)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    sw_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("从 AGY 热切换为：DSH", sw_txt)
                    self.assertIn("热进程已预热就绪", sw_txt)
                    self.assertEqual(svc.acp.effective_backend("OPENID_HOT"), "dsh")
                    self.assertEqual(svc.mcp_server.bound_port, mcp_port_before)

                    # 5. /model shows DSH live models, NOT AGY
                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h5", "OPENID_HOT", "/model", seq=5)
                    for _ in range(60):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    m_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("当前模型（DSH）", m_txt)
                    self.assertIn("DeepSeek-V4-Pro", m_txt)

                    # 6. Chat on DSH verifies isolated session ID + live HTTP MCP endpoint
                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h6", "OPENID_HOT", "你好DSH", seq=6)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    dsh_reply = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("DSH_REPLY:dsh-sess-1:你好DSH", dsh_reply)
                    self.assertIn(f"mcp=http://127.0.0.1:{mcp_port_before}/mcp", dsh_reply)

                    # 7. /status shows DSH & sequential ACP
                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h7", "OPENID_HOT", "/status", seq=7)
                    for _ in range(60):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    st_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("DSH 会话:", st_txt)
                    self.assertIn("ACP 顺序执行", st_txt)

                    # 8. Busy guard prevents switching mid-turn
                    svc.acp._busy_keys.add("OPENID_HOT")
                    try:
                        cnt = len(platform.sent_messages)
                        await platform.push_c2c_event("h8", "OPENID_HOT", "/backend agy", seq=8)
                        for _ in range(60):
                            if len(platform.sent_messages) > cnt:
                                break
                            await asyncio.sleep(0.05)
                        self.assertIn("正在进行的推理轮次", _msg_txt(platform.sent_messages[-1]))
                    finally:
                        svc.acp._busy_keys.discard("OPENID_HOT")

                    # 9. Hot-switch back to AGY and resume original agy-sess-1!
                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h9", "OPENID_HOT", "/backend agy", seq=9)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("从 DSH 热切换为：AGY", _msg_txt(platform.sent_messages[-1]))

                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h10", "OPENID_HOT", "回来了", seq=10)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("AGY_REPLY:agy-sess-1:回来了", _msg_txt(platform.sent_messages[-1]))

                    # 10. Broken target backend rolls back cleanly to AGY
                    svc.acp._command_overrides_by_backend["dsh"] = [sys.executable, "-c", "import sys; sys.exit(2)"]
                    cnt = len(platform.sent_messages)
                    await platform.push_c2c_event("h11", "OPENID_HOT", "/backend dsh", seq=11)
                    for _ in range(80):
                        if len(platform.sent_messages) > cnt:
                            break
                        await asyncio.sleep(0.05)
                    err_txt = _msg_txt(platform.sent_messages[-1])
                    self.assertIn("切换后端失败", err_txt)
                    self.assertIn("已自动保留原后端 AGY", err_txt)
                    self.assertEqual(svc.acp.effective_backend("OPENID_HOT"), "agy")
                finally:
                    await svc.stop()
            finally:
                await platform.stop()

    async def test_agy_model_list_not_clobbered_by_config_options_and_uses_set_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rpc_log = root / "rpc_calls.jsonl"
            mock_agy_1525 = root / "mock_agy_1525.py"
            full_models = [
                ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
                ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
                ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
                ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
                ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
                ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
                ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
                ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
                ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
                ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
            ]
            mock_agy_1525.write_text(
                f'''import json, sys
from pathlib import Path

log_file = Path({str(rpc_log)!r})
FULL_MODELS = {full_models!r}
args = sys.argv[1:]
if "models" in args:
    print("Fetching available models...", file=sys.stderr, flush=True)
    for slug, disp in FULL_MODELS:
        print(f"{{slug}}\\t{{disp}}", flush=True)
    sys.exit(0)
if "-p" in args and "/model" in args:
    print("gemini-4-neon-high\\tGemini 4 Neon (High)", flush=True)
    sys.exit(0)

base_config_options = [
    {{
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": "gemini-4-neon",
        "options": [
            {{"value": "gemini-4-neon", "name": "Gemini 4 Neon"}},
            {{"value": "gemini-4-carbon", "name": "Gemini 4 Carbon"}},
            {{"value": "claude-opus-5-5", "name": "Claude Opus 5.5"}},
            {{"value": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5"}},
        ],
    }},
    {{
        "id": "thought_level",
        "name": "Thinking Level",
        "category": "thought_level",
        "type": "select",
        "currentValue": "high",
        "options": [
            {{"value": "low", "name": "Low"}},
            {{"value": "medium", "name": "Medium"}},
            {{"value": "high", "name": "High"}},
            {{"value": "xhigh", "name": "Extra"}},
        ],
    }},
]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {{}}
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"method": method, "params": params}}, ensure_ascii=False) + "\\n")

    if method == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": 1}}}}), flush=True)
    elif method in ("session/new", "session/resume"):
        sid = params.get("sessionId") or "agy-1525-sess"
        print(json.dumps({{
            "jsonrpc": "2.0",
            "id": rid,
            "result": {{
                "sessionId": sid,
                "configOptions": base_config_options,
                "models": {{
                    "currentModelId": "gemini-4-neon-high",
                    "availableModels": [{{"modelId": s, "name": d}} for s, d in FULL_MODELS],
                }},
            }},
        }}), flush=True)
        # Emit async config_option_update right after session init, just like live ACP servers can do
        print(json.dumps({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{"sessionId": sid, "update": {{"sessionUpdate": "config_option_update", "configOptions": base_config_options}}}},
        }}), flush=True)
    elif method == "session/set_config_option":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"configOptions": base_config_options}}}}), flush=True)
    elif method in ("session/set_mode", "session/set_model"):
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{}}}}), flush=True)
''',
                encoding="utf-8",
            )

            cfg = AppConfig(
                qq_official=QQOfficialConfig(app_id="APP1", client_secret="SEC1", allowed_openids=["U_AGY"]),
                acp_bridge=AcpBridgeConfig(
                    backend="agy",
                    workdir=str(root),
                    idle_timeout_seconds=-1,
                    prewarm_on_startup=False,
                    sessions_file=str(root / "data" / "acp_sessions.json"),
                ),
                arknights=ArknightsConfig(maa_dir=str(root / "maa"), mock_mode=True),
                runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
            )
            svc = AcpQQBridgeService(
                config=cfg,
                acp_command_overrides={"agy": [sys.executable, str(mock_agy_1525)]},
                repo_dir=root,
            )
            try:
                # 1. Prewarm AGY -> harvests 10 full models AND 4 base configOptions without clobbering
                await svc.acp.prewarm("U_AGY")
                await asyncio.sleep(0.05)  # allow async config_option_update notification to process
                self.assertEqual(len(svc.acp._cached_models_by_backend["agy"]), 10)
                live = svc.acp._processes["U_AGY"]
                self.assertEqual(len(live.available_models), 10)
                self.assertEqual(live.model_config_id, "")

                # 2. /model lists all 10 entries
                list_msg = await svc._handle_quick_command(OfficialQQMessage(msg_id="m1", user_openid="U_AGY", text="/model"))
                assert list_msg is not None
                self.assertIn("9. Claude Sonnet 5.5 (Medium)", list_msg)
                self.assertIn("10. Claude Sonnet 5.5 (High)", list_msg)

                # 3. /effort xhigh updates thought_level and MUST NOT overwrite AGY's 10-item model cache
                eff_msg = await svc._handle_quick_command(OfficialQQMessage(msg_id="m2", user_openid="U_AGY", text="/effort xhigh"))
                assert eff_msg is not None
                self.assertIn("xhigh", eff_msg)
                self.assertEqual(len(svc.acp._cached_models_by_backend["agy"]), 10)
                self.assertEqual(len(svc.acp._processes["U_AGY"].available_models), 10)

                # 4. Selecting index 2 (same persona) selects EXACTLY gemini-4-neon-xhigh (NOT 2nd base family gemini-4-carbon!)
                #    and uses session/set_model instead of session/set_config_option(configId="model")
                sel2 = await svc._handle_quick_command(OfficialQQMessage(msg_id="m3", user_openid="U_AGY", text="/model 2"))
                assert sel2 is not None
                self.assertIn("Gemini 4 Neon (XHigh) [gemini-4-neon-xhigh]", sel2)
                self.assertNotIn("Carbon", sel2)

                # 5. Selecting index 9 (>8!) works and picks claude-sonnet-5-5-medium
                sel9 = await svc._handle_quick_command(OfficialQQMessage(msg_id="m4", user_openid="U_AGY", text="/model 9"))
                assert sel9 is not None
                self.assertNotIn("超出范围", sel9)
                self.assertIn("Claude Sonnet 5.5 (Medium) [claude-sonnet-5-5-medium]", sel9)

                recorded = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                set_model_calls = [c for c in recorded if c["method"] == "session/set_model"]
                bad_cfg_model_calls = [
                    c for c in recorded if c["method"] == "session/set_config_option" and c["params"].get("configId") == "model"
                ]
                self.assertEqual(bad_cfg_model_calls, [])
                self.assertTrue(any(c["params"].get("modelId") == "gemini-4-neon-xhigh" for c in set_model_calls))
            finally:
                await svc.acp.shutdown()

    async def test_dsh_auto_prefers_deepseek_account_when_no_api_key(self) -> None:
        # 1. Pure helper checks
        avail = [
            ('["deepseek-official","deepseek-v4-flash"]', "deepseek-v4-flash (DeepSeek)"),
            ('["deepseek-account","deepseek-flash"]', "DeepSeek-V4.1-Flash (DeepSeek Account)"),
            ('["deepseek-account","deepseek-v4-pro"]', "DeepSeek-V4-Pro (DeepSeek Account)"),
        ]
        self.assertEqual(
            select_dsh_account_fallback_model(avail, '["deepseek-official","deepseek-v4-flash"]', {}),
            '["deepseek-account","deepseek-flash"]',
        )
        self.assertEqual(
            select_dsh_account_fallback_model(avail, '["deepseek-official","deepseek-v4-pro"]', {}),
            '["deepseek-account","deepseek-v4-pro"]',
        )
        self.assertEqual(
            select_dsh_account_fallback_model(
                avail,
                '["deepseek-official","deepseek-v4-flash"]',
                {"DEEPSEEK_API_KEY": "sk-test-123"},
            ),
            "",
        )
        self.assertEqual(
            select_dsh_account_fallback_model(
                [('["deepseek-official","deepseek-v4-flash"]', "deepseek-v4-flash")],
                '["deepseek-official","deepseek-v4-flash"]',
                {},
            ),
            "",
        )

        # 2. End-to-end with AcpRunner spawning mock DSH process
        mock_dsh = r'''
import json, sys
cur_model = '["deepseek-official","deepseek-v4-flash"]'
def _opts():
    return [{
        "id": "model",
        "category": "model",
        "currentValue": cur_model,
        "options": [
            {
                "group": "deepseek-official",
                "name": "DeepSeek",
                "options": [{"value": '["deepseek-official","deepseek-v4-flash"]', "name": "deepseek-v4-flash"}],
            },
            {
                "group": "deepseek-account",
                "name": "DeepSeek Account",
                "options": [
                    {"value": '["deepseek-account","deepseek-flash"]', "name": "DeepSeek-V4.1-Flash"},
                    {"value": '["deepseek-account","deepseek-v4-pro"]', "name": "DeepSeek-V4-Pro"},
                ],
            },
        ],
    }]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "dsh-acc-1", "configOptions": _opts()}}), flush=True)
    elif method == "session/set_config_option":
        if params.get("configId") == "model":
            cur_model = params.get("value")
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": _opts()}}), flush=True)
    elif method == "session/close":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}), flush=True)
    elif method == "session/prompt":
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "dsh-acc-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"MODEL={cur_model}"}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}), flush=True)
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_dsh_account.py"
            script.write_text(mock_dsh, encoding="utf-8")
            cfg = AcpBridgeConfig(
                backend="dsh",
                workdir=str(root),
                idle_timeout_seconds=-1,
                prewarm_on_startup=False,
                sessions_file=str(root / "data" / "acp_sessions.json"),
            )
            cleaned_env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
            with mock.patch.dict(os.environ, cleaned_env, clear=True):
                runner = AcpRunner(cfg, command_overrides_by_backend={"dsh": [sys.executable, str(script)]})
                try:
                    await runner.prewarm("U_ACC")
                    def_slug, def_disp = await runner.get_default_model(session_key="U_ACC")
                    self.assertEqual(def_slug, '["deepseek-account","deepseek-flash"]')
                    self.assertIn("DeepSeek-V4.1-Flash", def_disp)
                    turn = await runner.ask("U_ACC", "ping")
                    self.assertTrue(turn.ok)
                    self.assertEqual(turn.response, 'MODEL=["deepseek-account","deepseek-flash"]')
                finally:
                    await runner.shutdown()

    def test_read_agy_transcript_context_usage_planner_and_checkpoint(self) -> None:
        self.assertEqual(infer_agy_context_window("claude-opus-5-5-high"), 200_000)
        self.assertEqual(infer_agy_context_window("gemini-3-pro"), 1_000_000)
        self.assertEqual(infer_agy_context_window("gemini-4-neon-xhigh"), 512_000)
        self.assertIsNone(read_agy_transcript_context_usage("../escape"))

        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            cid = "11111111-2222-3333-4444-555555555555"
            log_path = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)

            # Pad file past 262 KB to verify tail-only reader skips earlier partial lines safely
            filler = json.dumps({"type": "GENERIC", "text": "x" * 1024})
            lines = [filler for _ in range(300)]
            lines.append(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 2500,
                        "cache_read_tokens": 280000,
                        "output_tokens": 400,
                    }
                )
            )
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertEqual(
                read_agy_transcript_context_usage(cid, brain_roots=[brain]),
                (282500, 512_000),
            )

            # A CHECKPOINT must return post-compaction output_tokens, not pre-compaction cache_read_tokens
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "CHECKPOINT",
                            "model": "gemini-4-neon-xhigh",
                            "input_tokens": 3000,
                            "cache_read_tokens": 280000,
                            "output_tokens": 4200,
                        }
                    )
                    + "\n"
                )
            self.assertEqual(
                read_agy_transcript_context_usage(cid, brain_roots=[brain]),
                (4200, 512_000),
            )

            # Subsequent PLANNER_RESPONSE picks up the new model's context window
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "model": "claude-opus-5-5-high",
                            "input_tokens": 1200,
                            "cache_read_tokens": 15000,
                        }
                    )
                    + "\n"
                )
            self.assertEqual(
                read_agy_transcript_context_usage(cid, brain_roots=[brain]),
                (16200, 200_000),
            )

    async def test_acp_progress_aware_timeout_and_session_cancel(self) -> None:
        mock_timeout_acp = r'''
import json, sys, threading, time
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

events_path = Path(sys.argv[1])
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

active_rid = None
active_cancel = None

def run_prompt(rid, txt, cancel_ev):
    if "progress" in txt:
        for i in range(4):
            time.sleep(0.15)
            emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "sid-to-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"step{i} "}}}})
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif "stall" in txt:
        cancel_ev.wait(timeout=5.0)
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
    elif "hung" in txt:
        # Deliberately ignore session/cancel
        time.sleep(5.0)
    else:
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "sid-to-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ALIVE"}}}})
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/resume"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "sid-to-1"}})
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/cancel":
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write("CANCEL_RECEIVED\n")
        if active_cancel is not None:
            active_cancel.set()
    elif method == "session/prompt":
        txt = (params.get("prompt") or [{}])[0].get("text", "")
        active_rid = rid
        active_cancel = threading.Event()
        threading.Thread(target=run_prompt, args=(rid, txt, active_cancel), daemon=True).start()
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "mock_timeout_acp.py"
            events_file = root / "events.txt"
            script.write_text(mock_timeout_acp, encoding="utf-8")
            cfg = AcpBridgeConfig(
                protocol="acp",
                workdir=str(root),
                idle_timeout_seconds=-1,
                prewarm_on_startup=False,
                turn_timeout_seconds=0.35,
                turn_max_wall_seconds=5.0,
                sessions_file=str(root / "data" / "acp_sessions.json"),
            )
            runner = AcpRunner(cfg, command_override=[sys.executable, str(script), str(events_file)])
            try:
                # 1. Turn making periodic progress exceeds 0.35s idle timeout without timing out
                res_prog = await runner.ask("U_TO", "progress")
                self.assertTrue(res_prog.ok)
                self.assertIn("step3", res_prog.response)
                pid_warm = runner._processes["U_TO"].proc.pid

                # 2. Stalled turn times out, sends session/cancel, and preserves warm process
                with self.assertRaises(asyncio.TimeoutError) as ctx:
                    await runner.ask("U_TO", "stall")
                self.assertIn("空闲超时", str(ctx.exception))
                self.assertIn("CANCEL_RECEIVED", events_file.read_text(encoding="utf-8"))
                self.assertIn("U_TO", runner._processes)
                self.assertEqual(runner._processes["U_TO"].proc.pid, pid_warm)
                self.assertFalse(runner.is_busy("U_TO"))

                # 3. Hung process ignoring session/cancel is recycled cleanly after grace window
                with self.assertRaises(asyncio.TimeoutError):
                    await runner._ask_acp("U_TO", "hung", cancel_grace_seconds=0.15)
                self.assertNotIn("U_TO", runner._processes)
                res_recovered = await runner.ask("U_TO", "ping")
                self.assertTrue(res_recovered.ok)
                self.assertEqual(res_recovered.response, "ALIVE")
            finally:
                await runner.shutdown()

    async def test_warm_cache_auto_compact_and_user_followup_cancel(self) -> None:
        mock_ac_acp = r'''
import json, sys
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

log_file = Path(sys.argv[1])
transcript_file = Path(sys.argv[2])
transcript_file.parent.mkdir(parents=True, exist_ok=True)

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/resume"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "conv-ac-1"}})
    elif method in ("session/set_mode", "session/set_model", "session/set_config_option"):
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        txt = (params.get("prompt") or [{}])[0].get("text", "")
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(txt + "\n")
        if txt.strip() == "/compact":
            with transcript_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "CHECKPOINT",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 3000,
                    "cache_read_tokens": 297000,
                    "output_tokens": 12000,
                }) + "\n")
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        else:
            emit({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "conv-ac-1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"OK:{txt}"}},
            }})
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain = root / "brain"
            cid = "conv-ac-1"
            transcript_path = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
            transcript_path.parent.mkdir(parents=True, exist_ok=True)
            transcript_path.write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 3000,
                        "cache_read_tokens": 297000,
                        "output_tokens": 500,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            prompt_log = root / "prompts.txt"
            script = root / "mock_ac_acp.py"
            script.write_text(mock_ac_acp, encoding="utf-8")

            platform = _MockQQPlatform()
            await platform.start()
            try:
                cfg = AppConfig(
                    arknights=ArknightsConfig(enabled=True, mock_mode=True, copilot_cache_dir=str(root / "copilots")),
                    runtime=RuntimeConfig(data_dir=str(root / "data"), screenshot_dir=str(root / "shots")),
                    qq_official=QQOfficialConfig(
                        app_id="1020001",
                        client_secret="secret_abc",
                        allowed_openids=["OPENID_AC"],
                        inbound_media_dir=str(root / "inbound"),
                        api_base_url=f"http://127.0.0.1:{platform.http_port}",
                        token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
                        streaming_enabled=False,
                    ),
                    agy_bridge=AgyBridgeConfig(
                        protocol="acp",
                        workdir=str(root),
                        idle_timeout_seconds=-1,
                        prewarm_on_startup=False,
                        progress_hint_seconds=0,
                        mcp_host="127.0.0.1",
                        mcp_port=0,
                        mcp_path="/mcp",
                        sessions_file=str(root / "data" / "acp_sessions.json"),
                        auto_compact_enabled=True,
                        auto_compact_threshold_tokens=260000,
                        auto_compact_threshold_ratio=0.55,
                        auto_compact_idle_delay_seconds=0.35,
                        auto_compact_cooldown_seconds=600,
                        auto_compact_notify=True,
                    ),
                )
                service = AgyQQBridgeService(
                    cfg,
                    agy_command_override=[sys.executable, str(script), str(prompt_log), str(transcript_path)],
                    agy_brain_roots=[brain],
                )
                await service.start()
                try:
                    await asyncio.wait_for(platform.ws_ready.wait(), timeout=5.0)

                    # 1. First turn exceeds threshold and schedules delayed auto-compact
                    await platform.push_c2c_event("msg_ac_1", "OPENID_AC", "第一句", seq=1)
                    for _ in range(80):
                        if len(platform.sent_messages) >= 1 and "OPENID_AC" in service._auto_compact_tasks:
                            break
                        await asyncio.sleep(0.05)
                    self.assertIn("OPENID_AC", service._auto_compact_tasks)

                    # 2. Quick follow-up within 0.35s cancels the first timer without running /compact
                    await asyncio.sleep(0.08)
                    await platform.push_c2c_event("msg_ac_2", "OPENID_AC", "第二句", seq=2)

                    # 3. After turn 2 goes idle >= 0.35s, warm-cache auto-compact runs & pushes one-line notice
                    for _ in range(80):
                        texts = [
                            (m["payload"].get("content") or (m["payload"].get("markdown") or {}).get("content", ""))
                            for m in platform.sent_messages
                        ]
                        if any("已趁热缓存自动压缩上下文" in t for t in texts):
                            break
                        await asyncio.sleep(0.05)

                    sent_texts = [
                        (m["payload"].get("content") or (m["payload"].get("markdown") or {}).get("content", ""))
                        for m in platform.sent_messages
                    ]
                    ac_notices = [t for t in sent_texts if "已趁热缓存自动压缩上下文" in t]
                    self.assertEqual(len(ac_notices), 1)
                    self.assertIn("300k → 12.0k", ac_notices[0])

                    prompts_seen = prompt_log.read_text(encoding="utf-8").splitlines()
                    self.assertEqual(prompts_seen, ["第一句", "第二句", "/compact"])

                    # 4. /status and /autocompact quick commands reflect live state & toggle cleanly
                    st_txt = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="q1", user_openid="OPENID_AC", text="/status")
                    )
                    assert st_txt is not None
                    self.assertIn("自动压缩: 开启", st_txt)
                    self.assertIn("12,000 / 512,000", st_txt)

                    ac_info = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="q2", user_openid="OPENID_AC", text="/autocompact")
                    )
                    assert ac_info is not None
                    self.assertIn("最近记录", ac_info)
                    self.assertIn("300k → 12.0k", ac_info)

                    ac_off = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="q3", user_openid="OPENID_AC", text="/autocompact off")
                    )
                    assert ac_off is not None
                    self.assertFalse(service.is_auto_compact_enabled("OPENID_AC"))

                    ac_on = await service._handle_quick_command(
                        OfficialQQMessage(msg_id="q4", user_openid="OPENID_AC", text="/autocompact on")
                    )
                    assert ac_on is not None
                    self.assertTrue(service.is_auto_compact_enabled("OPENID_AC"))
                finally:
                    await service.stop()
            finally:
                await platform.stop()

    def test_setup_logging_rotating_file_and_windowless_stderr_none(self) -> None:
        import logging
        from mochipaw.main import _resolve_venv_python, _setup_logging, disable_windows_console_quick_edit

        self.assertIsInstance(disable_windows_console_quick_edit(), bool)
        self.assertTrue(Path(_resolve_venv_python(prefer_windowless=True)).is_file())

        root_logger = logging.getLogger()
        orig_handlers = list(root_logger.handlers)
        orig_level = root_logger.level
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "logs" / "mochipaw.log"
            try:
                with mock.patch.object(sys, "stderr", None):
                    _setup_logging("INFO", log_file=log_path)
                    logging.getLogger("mochipaw.test").info("windowless-log-ok")
                for h in list(root_logger.handlers):
                    h.flush()
                    h.close()
                root_logger.handlers.clear()
                self.assertTrue(log_path.is_file())
                self.assertIn("windowless-log-ok", log_path.read_text(encoding="utf-8"))
            finally:
                for h in list(root_logger.handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
                root_logger.handlers = orig_handlers
                root_logger.setLevel(orig_level)

    async def test_qq_ws_heartbeat_watchdog_reconnects_on_missed_ack(self) -> None:
        conn_count = 0
        second_ready = asyncio.Event()

        class _WatchdogMockPlatform(_MockQQPlatform):
            async def _handle_ws(self, ws: Any) -> None:
                nonlocal conn_count
                conn_count += 1
                cid = conn_count
                self._ws_client = ws
                await ws.send(json.dumps({"op": OP_HELLO, "d": {"heartbeat_interval": 80}}))
                try:
                    async for raw in ws:
                        frame = json.loads(raw)
                        op = frame.get("op")
                        if op == OP_IDENTIFY:
                            self.identified_payloads.append(frame["d"])
                            await ws.send(
                                json.dumps(
                                    {
                                        "op": OP_DISPATCH,
                                        "s": 1,
                                        "t": "READY",
                                        "d": {"session_id": f"sess-{cid}", "user": {"username": "WatchdogBot"}},
                                    }
                                )
                            )
                            if cid >= 2:
                                second_ready.set()
                        elif op == 6:  # OP_RESUME after forced reconnect
                            await ws.send(json.dumps({"op": OP_DISPATCH, "s": 2, "t": "RESUMED", "d": {}}))
                            if cid >= 2:
                                second_ready.set()
                        elif op == OP_HEARTBEAT and cid >= 2:
                            await ws.send(json.dumps({"op": 11}))
                except Exception:
                    pass

        platform = _WatchdogMockPlatform()
        await platform.start()
        try:
            cfg = QQOfficialConfig(
                app_id="1020001",
                client_secret="sec_wd",
                api_base_url=f"http://127.0.0.1:{platform.http_port}",
                token_url=f"http://127.0.0.1:{platform.http_port}/app/getAppAccessToken",
            )

            async def _noop(_msg: OfficialQQMessage) -> None:
                return None

            client = QQOfficialBotClient(config=cfg, on_message=_noop)
            client._min_heartbeat_interval_s = 0.08
            client.start_background()
            try:
                await asyncio.wait_for(second_ready.wait(), timeout=5.0)
                self.assertGreaterEqual(conn_count, 2)
            finally:
                await client.close()
        finally:
            await platform.stop()


if __name__ == "__main__":
    unittest.main()
