from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import struct
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlsplit

logger = logging.getLogger(__name__)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketClosed(Exception):
    """Raised when a WebSocket connection closes cleanly or unexpectedly."""


@dataclass
class WSRequestInfo:
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    remote_addr: str


class WSConnection:
    """Unified async WebSocket connection interface."""

    def __init__(self, info: WSRequestInfo) -> None:
        self.info = info

    async def recv_text(self) -> str:
        raise NotImplementedError

    async def send_text(self, text: str) -> None:
        raise NotImplementedError

    async def close(self, code: int = 1000, reason: str = "") -> None:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Pure-asyncio RFC 6455 fallback server/client (zero external WS dependency)
# ---------------------------------------------------------------------------

def _unmask(data: bytes, mask: bytes) -> bytes:
    out = bytearray(data)
    for i in range(len(out)):
        out[i] ^= mask[i & 3]
    return bytes(out)


def _encode_frame(opcode: int, payload: bytes, masked: bool = False) -> bytes:
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    mask_bit = 0x80 if masked else 0x00

    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))

    if masked:
        mask = os.urandom(4)
        header.extend(mask)
        header.extend(_unmask(payload, mask))
    else:
        header.extend(payload)
    return bytes(header)


class PureAsyncWSConnection(WSConnection):
    """RFC 6455 WebSocket connection implemented directly over asyncio streams."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        info: WSRequestInfo,
        is_client: bool = False,
        max_message_bytes: int = 32 * 1024 * 1024,
    ) -> None:
        super().__init__(info)
        self._reader = reader
        self._writer = writer
        self._is_client = is_client
        self._max_message_bytes = max_message_bytes
        self._send_lock = asyncio.Lock()
        self._closed = False

    async def _read_frame(self) -> tuple[bool, int, bytes]:
        try:
            head = await self._reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError) as exc:
            raise WebSocketClosed("EOF reading WebSocket frame header") from exc

        b1, b2 = head[0], head[1]
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F

        if length == 126:
            ext = await self._reader.readexactly(2)
            length = struct.unpack("!H", ext)[0]
        elif length == 127:
            ext = await self._reader.readexactly(8)
            length = struct.unpack("!Q", ext)[0]

        if length > self._max_message_bytes:
            await self.close(1009, "Message too big")
            raise WebSocketClosed(f"Message exceeded limit ({length} > {self._max_message_bytes})")

        mask_key = await self._reader.readexactly(4) if masked else b""
        payload = await self._reader.readexactly(length) if length > 0 else b""
        if masked:
            payload = _unmask(payload, mask_key)
        return fin, opcode, payload

    async def recv_text(self) -> str:
        fragments: list[bytes] = []
        assembling_opcode: int | None = None

        while True:
            fin, opcode, payload = await self._read_frame()
            if opcode == 0x8:  # Close
                await self.close(1000, "")
                raise WebSocketClosed("Peer sent close frame")
            if opcode == 0x9:  # Ping -> Pong
                async with self._send_lock:
                    if not self._closed:
                        self._writer.write(_encode_frame(0xA, payload, masked=self._is_client))
                        await self._writer.drain()
                continue
            if opcode == 0xA:  # Pong
                continue

            if opcode in (0x1, 0x2):
                assembling_opcode = opcode
                fragments = [payload]
            elif opcode == 0x0 and assembling_opcode is not None:
                fragments.append(payload)
            else:
                continue

            if fin and assembling_opcode is not None:
                raw = b"".join(fragments)
                return raw.decode("utf-8", errors="replace")

    async def send_text(self, text: str) -> None:
        if self._closed:
            raise WebSocketClosed("Connection already closed")
        frame = _encode_frame(0x1, text.encode("utf-8"), masked=self._is_client)
        async with self._send_lock:
            if self._closed:
                raise WebSocketClosed("Connection already closed")
            self._writer.write(frame)
            await self._writer.drain()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        try:
            payload = struct.pack("!H", code) + reason.encode("utf-8")[:100]
            async with self._send_lock:
                self._writer.write(_encode_frame(0x8, payload, masked=self._is_client))
                await self._writer.drain()
        except Exception:
            pass
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:
            pass


AuthChecker = Callable[[WSRequestInfo], tuple[int, str] | None]
ConnectionHandler = Callable[[WSConnection], Awaitable[None]]


async def _send_http_error(writer: asyncio.StreamWriter, status_code: int, message: str) -> None:
    reason = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found"}.get(status_code, "Error")
    body = message.encode("utf-8")
    resp = (
        f"HTTP/1.1 {status_code} {reason}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + body
    writer.write(resp)
    await writer.drain()
    writer.close()
    await writer.wait_closed()


class WebSocketServer:
    """Async WebSocket server: prefers the 'websockets' library when installed, with a pure-asyncio RFC 6455 fallback."""

    def __init__(
        self,
        host: str,
        port: int,
        handler: ConnectionHandler,
        auth_checker: AuthChecker | None = None,
        prefer_stdlib: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.handler = handler
        self.auth_checker = auth_checker
        self.prefer_stdlib = prefer_stdlib
        self._server: Any = None
        self._using_websockets_lib = False
        self.bound_port: int = port

    async def start(self) -> None:
        if not self.prefer_stdlib:
            try:
                await self._start_with_websockets_lib()
                return
            except ImportError:
                logger.info("Package 'websockets' not installed; using built-in RFC 6455 asyncio server.")
        await self._start_pure_asyncio()

    async def _start_with_websockets_lib(self) -> None:
        import websockets.asyncio.server as ws_server  # type: ignore[import-not-found]
        from websockets.datastructures import Headers  # type: ignore[import-not-found]
        from websockets.http11 import Response  # type: ignore[import-not-found]

        def _process_request(connection: Any, request: Any) -> Any:
            if self.auth_checker is None:
                return None
            parsed = urlsplit(request.path)
            headers_lower = {k.lower(): v for k, v in request.headers.items()}
            remote = str(getattr(connection, "remote_address", ""))
            info = WSRequestInfo(
                path=parsed.path,
                query=parse_qs(parsed.query),
                headers=headers_lower,
                remote_addr=remote,
            )
            rejected = self.auth_checker(info)
            if rejected is not None:
                code, msg = rejected
                return Response(code, msg, Headers({"Content-Type": "text/plain"}), msg.encode("utf-8"))
            return None

        async def _ws_handler(ws: Any) -> None:
            raw_path = getattr(ws.request, "path", "/")
            parsed = urlsplit(raw_path)
            headers_lower = {k.lower(): v for k, v in ws.request.headers.items()}
            info = WSRequestInfo(
                path=parsed.path,
                query=parse_qs(parsed.query),
                headers=headers_lower,
                remote_addr=str(ws.remote_address),
            )
            adapter = _WebsocketsLibAdapter(ws, info)
            await self.handler(adapter)

        self._server = await ws_server.serve(
            _ws_handler,
            self.host,
            self.port,
            process_request=_process_request,
            max_size=32 * 1024 * 1024,
        )
        self._using_websockets_lib = True
        sockets = getattr(self._server, "sockets", None) or []
        if sockets:
            self.bound_port = sockets[0].getsockname()[1]

    async def _start_pure_asyncio(self) -> None:
        async def _accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            peer = writer.get_extra_info("peername")
            remote = f"{peer[0]}:{peer[1]}" if peer else "unknown"
            try:
                raw_req = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            except Exception:
                writer.close()
                return

            lines = raw_req.decode("iso-8859-1", errors="replace").split("\r\n")
            if not lines or len(lines[0].split(" ")) < 2:
                await _send_http_error(writer, 400, "Invalid HTTP request")
                return

            raw_target = lines[0].split(" ")[1]
            parsed = urlsplit(raw_target)
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            ws_key = headers.get("sec-websocket-key")
            if not ws_key or headers.get("upgrade", "").lower() != "websocket":
                await _send_http_error(writer, 400, "Expected WebSocket Upgrade")
                return

            info = WSRequestInfo(
                path=parsed.path,
                query=parse_qs(parsed.query),
                headers=headers,
                remote_addr=remote,
            )
            if self.auth_checker is not None:
                rejected = self.auth_checker(info)
                if rejected is not None:
                    code, msg = rejected
                    await _send_http_error(writer, code, msg)
                    return

            accept_val = base64.b64encode(hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
            handshake = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept_val}\r\n\r\n"
            ).encode("ascii")
            writer.write(handshake)
            await writer.drain()

            conn = PureAsyncWSConnection(reader, writer, info, is_client=False)
            try:
                await self.handler(conn)
            finally:
                await conn.close()

        self._server = await asyncio.start_server(_accept, self.host, self.port)
        self._using_websockets_lib = False
        sockets = self._server.sockets or []
        if sockets:
            self.bound_port = sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


class _WebsocketsLibAdapter(WSConnection):
    def __init__(self, ws: Any, info: WSRequestInfo) -> None:
        super().__init__(info)
        self._ws = ws

    async def recv_text(self) -> str:
        try:
            msg = await self._ws.recv()
        except Exception as exc:
            raise WebSocketClosed(str(exc)) from exc
        if isinstance(msg, bytes):
            return msg.decode("utf-8", errors="replace")
        return str(msg)

    async def send_text(self, text: str) -> None:
        await self._ws.send(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        try:
            await self._ws.close(code=code, reason=reason)
        except Exception:
            pass


async def open_ws_client(
    host: str,
    port: int,
    path: str = "/",
    headers: dict[str, str] | None = None,
) -> PureAsyncWSConnection:
    """Lightweight RFC 6455 WebSocket client helper (useful for integration tests and diagnostics)."""
    reader, writer = await asyncio.open_connection(host, port)
    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    req_headers = {
        "Host": f"{host}:{port}",
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Key": ws_key,
        "Sec-WebSocket-Version": "13",
    }
    if headers:
        req_headers.update(headers)

    req_lines = [f"GET {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in req_headers.items()]
    writer.write(("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii"))
    await writer.drain()

    raw_resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
    status_line = raw_resp.decode("iso-8859-1", errors="replace").split("\r\n")[0]
    if " 101 " not in status_line:
        writer.close()
        await writer.wait_closed()
        raise ConnectionRefusedError(f"WebSocket handshake failed: {status_line}")

    parsed = urlsplit(path)
    info = WSRequestInfo(
        path=parsed.path,
        query=parse_qs(parsed.query),
        headers={k.lower(): v for k, v in req_headers.items()},
        remote_addr=f"{host}:{port}",
    )
    return PureAsyncWSConnection(reader, writer, info, is_client=True)
