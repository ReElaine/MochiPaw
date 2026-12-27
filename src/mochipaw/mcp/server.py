from __future__ import annotations

import asyncio
import hmac
import json
import logging
import sys
import uuid
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from mochipaw import __version__
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.types import ImageAttachment, SessionContext

logger = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
_MAX_HTTP_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB cap against malformed/oversized local requests


class MCPProtocolHandler:
    """JSON-RPC 2.0 handler implementing the Model Context Protocol (MCP) tools surface."""

    def __init__(
        self,
        registry: ToolRegistry,
        server_name: str = "mochipaw",
        server_version: str = __version__,
        session_context: SessionContext | None = None,
        on_user_images: Callable[[list[ImageAttachment]], Awaitable[None]] | None = None,
    ) -> None:
        self.registry = registry
        self.server_name = server_name
        self.server_version = server_version
        self._ctx = session_context or SessionContext(session_id="mcp:default")
        self._on_user_images = on_user_images

    def _error(self, req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}

    def _result(self, req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    async def handle_raw_json(
        self,
        raw: str,
        *,
        session_context: SessionContext | None = None,
        on_user_images: Callable[[list[ImageAttachment]], Awaitable[None]] | None = None,
    ) -> str | None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            return json.dumps(self._error(None, -32700, f"Parse error: {exc}"), ensure_ascii=False)

        if isinstance(payload, list):
            if not payload:
                return json.dumps(self._error(None, -32600, "Invalid Request: empty batch"), ensure_ascii=False)
            responses = []
            for item in payload:
                resp = await self.handle_message(
                    item,
                    session_context=session_context,
                    on_user_images=on_user_images,
                )
                if resp is not None:
                    responses.append(resp)
            if not responses:
                return None
            return json.dumps(responses, ensure_ascii=False)

        if not isinstance(payload, dict):
            return json.dumps(self._error(None, -32600, "Invalid Request"), ensure_ascii=False)

        resp = await self.handle_message(
            payload,
            session_context=session_context,
            on_user_images=on_user_images,
        )
        if resp is None:
            return None
        return json.dumps(resp, ensure_ascii=False)

    async def handle_message(
        self,
        msg: Any,
        *,
        session_context: SessionContext | None = None,
        on_user_images: Callable[[list[ImageAttachment]], Awaitable[None]] | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return self._error(None, -32600, "Invalid Request")

        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if not isinstance(method, str):
            return self._error(req_id, -32600, "Invalid Request: missing method") if has_id else None

        # Notifications do not receive a JSON-RPC response
        if not has_id or method.startswith("notifications/"):
            logger.debug("Received MCP notification: %s", method)
            return None

        try:
            if method == "initialize":
                return self._handle_initialize(req_id, params)
            if method == "ping":
                return self._result(req_id, {})
            if method == "tools/list":
                return self._handle_tools_list(req_id)
            if method == "tools/call":
                return await self._handle_tools_call(
                    req_id,
                    params,
                    session_context=session_context,
                    on_user_images=on_user_images,
                )
            if method == "resources/list":
                return self._result(req_id, {"resources": []})
            if method == "resources/templates/list":
                return self._result(req_id, {"resourceTemplates": []})
            if method == "prompts/list":
                return self._result(req_id, {"prompts": []})
            return self._error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            logger.exception("Unhandled error in MCP method '%s'", method)
            return self._error(req_id, -32603, f"Internal error: {exc}")

    def _handle_initialize(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        requested = str(params.get("protocolVersion") or "")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        instructions = self.registry.combined_plugin_prompt()
        result: dict[str, Any] = {
            "protocolVersion": version,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {
                "name": self.server_name,
                "version": self.server_version,
            },
        }
        if instructions:
            result["instructions"] = instructions
        return self._result(req_id, result)

    def _handle_tools_list(self, req_id: Any) -> dict[str, Any]:
        tools = []
        for schema in self.registry.to_openai_tools():
            fn = schema["function"]
            tools.append(
                {
                    "name": fn["name"],
                    "description": fn["description"],
                    "inputSchema": fn["parameters"],
                }
            )
        return self._result(req_id, {"tools": tools})

    async def _handle_tools_call(
        self,
        req_id: Any,
        params: dict[str, Any],
        *,
        session_context: SessionContext | None = None,
        on_user_images: Callable[[list[ImageAttachment]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(params, dict):
            return self._error(req_id, -32602, "Invalid params: object expected")

        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not name:
            return self._error(req_id, -32602, "Invalid params: missing tool name")
        if not isinstance(arguments, dict):
            return self._error(req_id, -32602, "Invalid params: arguments must be an object")

        eff_ctx = session_context if session_context is not None else self._ctx
        eff_img_cb = on_user_images if on_user_images is not None else self._on_user_images
        tool_result = await self.registry.execute(name, arguments, eff_ctx)
        if tool_result.images_for_user and eff_img_cb is not None:
            try:
                await eff_img_cb(tool_result.images_for_user)
            except Exception as exc:
                logger.warning("Failed to forward images_for_user from MCP tool '%s': %s", name, exc)
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": tool_result.output_text(),
            }
        ]
        # Attach vision/game screenshots as native MCP ImageContent blocks
        for img in tool_result.images_for_llm:
            content.append(
                {
                    "type": "image",
                    "data": img.to_base64(),
                    "mimeType": img.mime_type,
                }
            )
        return self._result(
            req_id,
            {
                "content": content,
                "isError": bool(tool_result.is_error),
            },
        )


async def run_stdio_server(handler: MCPProtocolHandler) -> None:
    """Serve MCP over newline-delimited JSON-RPC on stdin/stdout (safe on Windows)."""
    write_lock = asyncio.Lock()
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer

    logger.info("MochiPaw MCP Server ready on stdio.")
    while True:
        raw_bytes = await asyncio.to_thread(stdin_buf.readline)
        if not raw_bytes:
            logger.info("MCP stdio EOF received; exiting.")
            break
        line = raw_bytes.decode("utf-8", errors="replace").strip()
        if not line:
            continue

        resp_text = await handler.handle_raw_json(line)
        if resp_text is not None:
            encoded = (resp_text + "\n").encode("utf-8")
            async with write_lock:
                stdout_buf.write(encoded)
                stdout_buf.flush()


class StreamableHTTPMCPServer:
    """Pure-asyncio MCP Streamable HTTP server (POST /mcp, GET /healthz, optional Bearer auth)."""

    def __init__(
        self,
        handler: MCPProtocolHandler,
        host: str = "127.0.0.1",
        port: int = 8765,
        path: str = "/mcp",
        auth_token: str = "",
    ) -> None:
        self.handler = handler
        self.host = host
        self.port = port
        self.path = path.rstrip("/") or "/mcp"
        self.auth_token = auth_token.strip()
        self._server: asyncio.AbstractServer | None = None
        self.bound_port: int = port
        self._session_id = uuid.uuid4().hex

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sockets = self._server.sockets or []
        if sockets:
            self.bound_port = sockets[0].getsockname()[1]
        logger.info("MochiPaw MCP Streamable HTTP listening on http://%s:%d%s", self.host, self.bound_port, self.path)
        if not self.auth_token:
            logger.warning(
                "MCP HTTP server on http://%s:%d%s has no Bearer token configured; cross-origin browser requests are blocked, "
                "but configuring a random token is strongly recommended.",
                self.host,
                self.bound_port,
                self.path,
            )

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        body: bytes = b"",
        content_type: str = "application/json; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "X-Content-Type-Options": "nosniff",
            "Connection": "close",
        }
        if extra_headers:
            headers.update(extra_headers)
        head = f"HTTP/1.1 {status} {reason}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        writer.write(head.encode("ascii") + body)
        await writer.drain()

    def _healthz_payload(self) -> dict[str, Any]:
        return {"status": "ok", "server": self.handler.server_name}

    def _build_mcp_request_hooks(
        self,
        headers: dict[str, str],
    ) -> tuple[SessionContext | None, Callable[[list[ImageAttachment]], Awaitable[None]] | None]:
        del headers
        return None, None

    async def _handle_extra_route(
        self,
        method: str,
        req_path: str,
        query: str,
        headers: dict[str, str],
        body_bytes: bytes,
    ) -> tuple[int, str, bytes] | None:
        del method, req_path, query, headers, body_bytes
        return None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            lines = raw_head.decode("iso-8859-1", errors="replace").split("\r\n")
            if not lines or len(lines[0].split(" ")) < 2:
                await self._send_response(writer, 400, "Bad Request", b'{"error":"invalid request"}')
                return

            method, raw_target = lines[0].split(" ")[:2]
            parsed_url = urlsplit(raw_target)
            req_path = parsed_url.path.rstrip("/") or "/"
            query = parsed_url.query
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if headers.get("origin"):
                await self._send_response(
                    writer,
                    403,
                    "Forbidden",
                    b'{"error":"cross-origin requests are forbidden"}',
                )
                return

            if method == "OPTIONS":
                await self._send_response(writer, 405, "Method Not Allowed", b'{"error":"OPTIONS not supported"}')
                return

            if req_path == "/healthz" and method == "GET":
                body = json.dumps(self._healthz_payload(), ensure_ascii=False).encode("utf-8")
                await self._send_response(writer, 200, "OK", body)
                return

            if self.auth_token:
                auth = headers.get("authorization", "")
                provided = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not provided or not hmac.compare_digest(provided, self.auth_token):
                    await self._send_response(writer, 401, "Unauthorized", b'{"error":"invalid bearer token"}')
                    return

            raw_clen = headers.get("content-length", "0").strip() or "0"
            try:
                content_len = int(raw_clen)
            except ValueError:
                await self._send_response(writer, 400, "Bad Request", b'{"error":"invalid content-length"}')
                return
            if content_len < 0 or content_len > _MAX_HTTP_BODY_BYTES:
                await self._send_response(writer, 413, "Payload Too Large", b'{"error":"payload too large"}')
                return
            body_bytes = await asyncio.wait_for(reader.readexactly(content_len), timeout=30.0) if content_len > 0 else b""

            if req_path != self.path:
                extra_resp = await self._handle_extra_route(method, req_path, query, headers, body_bytes)
                if extra_resp is not None:
                    st, reason, body = extra_resp
                    await self._send_response(writer, st, reason, body)
                    return
                await self._send_response(writer, 404, "Not Found", b'{"error":"not found"}')
                return

            if method == "DELETE":
                await self._send_response(writer, 200, "OK", b'{"closed":true}')
                return

            if method != "POST":
                await self._send_response(writer, 405, "Method Not Allowed", b'{"error":"use POST"}')
                return

            raw_text = body_bytes.decode("utf-8", errors="replace")
            req_ctx, req_img_cb = self._build_mcp_request_hooks(headers)
            resp_text = await self.handler.handle_raw_json(
                raw_text,
                session_context=req_ctx,
                on_user_images=req_img_cb,
            )
            if resp_text is None:
                await self._send_response(
                    writer,
                    202,
                    "Accepted",
                    b"",
                    extra_headers={"Mcp-Session-Id": self._session_id},
                )
            else:
                await self._send_response(
                    writer,
                    200,
                    "OK",
                    resp_text.encode("utf-8"),
                    extra_headers={"Mcp-Session-Id": self._session_id},
                )
        except Exception as exc:
            logger.debug("MCP HTTP client error: %s", exc)
            try:
                await self._send_response(writer, 500, "Internal Server Error", json.dumps({"error": str(exc)}).encode("utf-8"))
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
