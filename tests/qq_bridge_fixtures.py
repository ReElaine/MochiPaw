from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import urlsplit

import websockets

from mochipaw.bot.qq_official import (
    OP_DISPATCH,
    OP_HELLO,
    OP_IDENTIFY,
)

MOCK_ACP_BASIC_SCRIPT = r"""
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

mcp_url = ""
if "--mock-mcp-url" in args:
    idx = args.index("--mock-mcp-url")
    if idx + 1 < len(args):
        mcp_url = args[idx + 1]

conv_id = "conv-new-001"
cur_model = "gemini-4-neon-high"
cur_effort = ""
turn = 0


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
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": {"resume": {}}}},
        })
    elif method in ("session/new", "session/resume"):
        sid = str(params.get("sessionId") or conv_id)
        conv_id = sid
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": sid,
                "models": {
                    "currentModelId": cur_model,
                    "availableModels": [
                        {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                        {"modelId": "claude-sonnet-5-5-high", "name": "Claude Sonnet 5.5 (High)"},
                    ],
                },
            },
        })
    elif method == "session/set_mode":
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_model":
        cur_model = str(params.get("modelId") or cur_model)
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_config_option":
        if params.get("configId") in ("thought_level", "reasoning_effort"):
            cur_effort = str(params.get("value") or cur_effort)
        elif params.get("configId") == "model":
            cur_model = str(params.get("value") or cur_model)
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/prompt":
        turn += 1
        blocks = params.get("prompt") or []
        content = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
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
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": conv_id, "update": {"sessionUpdate": "tool_call", "title": "screen_capture", "status": "completed"}},
            })
            reply = f"已通过MCP截屏完成（turn={turn}, conv={conv_id}）"
        elif "[系统后台任务完成回调]" in content:
            has_shot = "结算截图路径:" in content
            reply = f"已收到后台回调并验图（has_shot={has_shot}, conv={conv_id}）"
        else:
            reply = f"AGY回复: {content} (turn={turn}, conv={conv_id}, model={cur_model}, effort={cur_effort})"
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": conv_id, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}},
        })
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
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
