from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from mochipaw.room.models import validate_member_id, validate_room_id

if TYPE_CHECKING:
    from mochipaw.room.hub import RoomHub

logger = logging.getLogger(__name__)

_MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
_ROOM_ROUTE_RE = re.compile(r"^/v1/rooms/([^/]+)/([a-z]+)$")


class RoomHTTPServer:
    """Pure-asyncio HTTP server exposing `RoomHub` (long-polling, zero extra dependencies)."""

    def __init__(
        self,
        hub: RoomHub,
        *,
        host: str = "127.0.0.1",
        port: int = 8770,
        auth_token: str = "",
        on_restart_requested: Callable[[], None] | None = None,
        startup_commit: str = "",
    ) -> None:
        self.hub = hub
        self.host = host
        self.port = int(port)
        self.auth_token = (auth_token or "").strip()
        self._on_restart_requested = on_restart_requested
        self.startup_commit = (startup_commit or "").strip()
        self.restart_requested: bool = False
        self._server: asyncio.AbstractServer | None = None
        self.bound_port: int = self.port
        self._client_writers: set[asyncio.StreamWriter] = set()
        self._election_ticker_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sockets = self._server.sockets or []
        if sockets:
            self.bound_port = sockets[0].getsockname()[1]
        if self.hub.election_enabled and self.hub.election_interval_hours > 0.0:
            async def _ticker() -> None:
                while not self.hub._shutdown:
                    try:
                        await asyncio.sleep(60.0)
                    except asyncio.CancelledError:
                        break
                    if self.hub._shutdown:
                        break
                    try:
                        self.hub.check_scheduled_elections()
                    except Exception as exc:
                        logger.warning("Scheduled election check failed: %s", exc)

            self._election_ticker_task = asyncio.create_task(_ticker(), name="room:election_ticker")
        logger.info("MochiPaw Room HTTP Hub listening on http://%s:%d", self.host, self.bound_port)
        if not self.auth_token:
            logger.warning(
                "Room HTTP Hub on http://%s:%d has no Bearer token configured; cross-origin browser requests are blocked, "
                "but configuring room.token is strongly recommended.",
                self.host,
                self.bound_port,
            )

    async def stop(self) -> None:
        self.hub.shutdown()
        if self._election_ticker_task is not None and not self._election_ticker_task.done():
            self._election_ticker_task.cancel()
            try:
                await self._election_ticker_task
            except (asyncio.CancelledError, Exception):
                pass
            self._election_ticker_task = None
        for writer in list(self._client_writers):
            try:
                writer.close()
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=3.0)
            except asyncio.TimeoutError:
                pass
            self._server = None
        logger.info("MochiPaw Room HTTP Hub stopped.")

    async def _send_json(self, writer: asyncio.StreamWriter, status: int, reason: str, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "X-Content-Type-Options: nosniff\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(head + body)
        await writer.drain()

    def _is_authorized(self, headers: dict[str, str]) -> bool:
        if not self.auth_token:
            return True
        auth = headers.get("authorization", "")
        provided = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        return bool(provided) and hmac.compare_digest(provided, self.auth_token)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._client_writers.add(writer)
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            lines = raw_head.decode("iso-8859-1", errors="replace").split("\r\n")
            if not lines or len(lines[0].split(" ")) < 2:
                await self._send_json(writer, 400, "Bad Request", {"error": "invalid request"})
                return

            method, raw_target = lines[0].split(" ")[:2]
            method = method.upper()
            parsed = urlsplit(raw_target)
            req_path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query, keep_blank_values=False)

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if headers.get("origin"):
                await self._send_json(writer, 403, "Forbidden", {"error": "cross-origin requests are forbidden"})
                return

            if method == "OPTIONS":
                await self._send_json(writer, 405, "Method Not Allowed", {"error": "OPTIONS not supported"})
                return

            if req_path == "/healthz" and method == "GET":
                await self._send_json(
                    writer,
                    200,
                    "OK",
                    {
                        "status": "ok",
                        "service": "mochipaw-room",
                        "rooms": self.hub.store.list_rooms(),
                        "commit": self.startup_commit,
                        "restart_supported": self._on_restart_requested is not None,
                    },
                )
                return

            if not self._is_authorized(headers):
                await self._send_json(writer, 401, "Unauthorized", {"error": "invalid bearer token"})
                return

            if req_path == "/v1/admin/restart":
                if method != "POST":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use POST"})
                    return
                try:
                    content_len = int(headers.get("content-length", "0"))
                except ValueError:
                    await self._send_json(writer, 400, "Bad Request", {"error": "invalid content-length"})
                    return
                if content_len < 0 or content_len > _MAX_HTTP_BODY_BYTES:
                    await self._send_json(writer, 413, "Payload Too Large", {"error": "payload too large"})
                    return
                raw_body = await asyncio.wait_for(reader.readexactly(content_len), timeout=15.0) if content_len > 0 else b""
                body_obj_r: dict[str, Any] = {}
                if raw_body:
                    try:
                        loaded_r = json.loads(raw_body.decode("utf-8"))
                        if isinstance(loaded_r, dict):
                            body_obj_r = loaded_r
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        await self._send_json(writer, 400, "Bad Request", {"error": f"invalid json: {exc}"})
                        return
                if self._on_restart_requested is None:
                    await self._send_json(writer, 501, "Not Implemented", {"ok": False, "error": "restart not enabled"})
                    return
                force = bool(body_obj_r.get("force", False))
                if not force:
                    blocker = self.hub.find_restart_blocker()
                    if blocker:
                        await self._send_json(
                            writer,
                            409,
                            "Conflict",
                            {"ok": False, "blocked": True, "reason": blocker},
                        )
                        return
                if not self.restart_requested:
                    self.restart_requested = True
                    cb = self._on_restart_requested
                    asyncio.get_running_loop().call_later(0.15, cb)
                await self._send_json(
                    writer,
                    200,
                    "OK",
                    {
                        "ok": True,
                        "restarting": True,
                        "commit": self.startup_commit,
                        "message": "RoomHub 正在优雅重启",
                    },
                )
                return

            match = _ROOM_ROUTE_RE.fullmatch(req_path)
            if not match:
                await self._send_json(writer, 404, "Not Found", {"error": "not found"})
                return
            room_id = unquote(match.group(1))
            action = match.group(2)

            body_obj: dict[str, Any] = {}
            if method == "POST":
                try:
                    content_len = int(headers.get("content-length", "0"))
                except ValueError:
                    await self._send_json(writer, 400, "Bad Request", {"error": "invalid content-length"})
                    return
                if content_len < 0 or content_len > _MAX_HTTP_BODY_BYTES:
                    await self._send_json(writer, 413, "Payload Too Large", {"error": "payload too large"})
                    return
                raw_body = await asyncio.wait_for(reader.readexactly(content_len), timeout=30.0) if content_len > 0 else b""
                if raw_body:
                    try:
                        loaded = json.loads(raw_body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        await self._send_json(writer, 400, "Bad Request", {"error": f"invalid json: {exc}"})
                        return
                    if not isinstance(loaded, dict):
                        await self._send_json(writer, 400, "Bad Request", {"error": "json body must be an object"})
                        return
                    body_obj = loaded

            if action == "register":
                if method != "POST":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use POST"})
                    return
                res = self.hub.register(
                    room_id,
                    member_id=str(body_obj.get("member_id") or ""),
                    display_name=str(body_obj.get("display_name") or ""),
                    role=str(body_obj.get("role") or "member"),
                    aliases=body_obj.get("aliases") if isinstance(body_obj.get("aliases"), list) else None,
                    relay_mode=str(body_obj.get("relay_mode") or "summary"),
                    group_openid=str(body_obj.get("group_openid") or ""),
                    bot_user_id=str(body_obj.get("bot_user_id") or ""),
                    allow_active_fallback=(
                        bool(body_obj.get("allow_active_fallback"))
                        if body_obj.get("allow_active_fallback") is not None
                        else None
                    ),
                    last_seen_seq=body_obj.get("last_seen_seq"),
                )
                await self._send_json(writer, 200, "OK", res)
                return

            if action == "unregister":
                if method != "POST":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use POST"})
                    return
                res = self.hub.unregister(room_id, member_id=str(body_obj.get("member_id") or ""))
                await self._send_json(writer, 200, "OK", res)
                return

            if action == "ingest":
                if method != "POST":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use POST"})
                    return
                res = self.hub.ingest(
                    room_id,
                    member_id=str(body_obj.get("member_id") or ""),
                    text=str(body_obj.get("text") or ""),
                    raw_text=str(body_obj.get("raw_text") or ""),
                    msg_id=str(body_obj.get("msg_id") or ""),
                    msg_idx=str(body_obj.get("msg_idx") or ""),
                    ref_msg_id=str(body_obj.get("ref_msg_id") or ""),
                    ref_msg_idx=str(body_obj.get("ref_msg_idx") or ""),
                    ref_content=str(body_obj.get("ref_content") or ""),
                    ref_author=str(body_obj.get("ref_author") or ""),
                    event_id=str(body_obj.get("event_id") or ""),
                    group_openid=str(body_obj.get("group_openid") or ""),
                    sender_openid=str(body_obj.get("sender_openid") or ""),
                    sender_name=str(body_obj.get("sender_name") or ""),
                    is_mention_me=bool(body_obj.get("is_mention_me", False)),
                    mentions=body_obj.get("mentions") if isinstance(body_obj.get("mentions"), list) else None,
                    attachments=body_obj.get("attachments") if isinstance(body_obj.get("attachments"), list) else None,
                    attachment_notes=body_obj.get("attachment_notes") if isinstance(body_obj.get("attachment_notes"), list) else None,
                )
                await self._send_json(writer, 200, "OK", res)
                return

            if action == "poll":
                if method != "GET":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use GET"})
                    return
                member_id = (query.get("member_id") or [""])[0]
                timeout_s = float((query.get("timeout") or ["25"])[0])
                rid = validate_room_id(room_id)
                st = self.hub._state(rid)
                mid = validate_member_id(member_id)
                is_reg = mid in st.members and st.members[mid].online
                jobs = await self.hub.poll(rid, member_id=mid, timeout=timeout_s) if is_reg else []
                await self._send_json(
                    writer,
                    200,
                    "OK",
                    {
                        "ok": True,
                        "room_id": rid,
                        "registered": is_reg,
                        "lead_id": self.hub.resolve_lead_id(rid),
                        "jobs": jobs,
                    },
                )
                return

            if action == "reply":
                if method != "POST":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use POST"})
                    return
                raw_seen_supp = body_obj.get("seen_supplement_seq")
                seen_supp_val = int(raw_seen_supp) if raw_seen_supp is not None else None
                res = await self.hub.submit_reply(
                    room_id,
                    member_id=str(body_obj.get("member_id") or ""),
                    job_id=str(body_obj.get("job_id") or ""),
                    turn_id=str(body_obj.get("turn_id") or ""),
                    ok=bool(body_obj.get("ok", True)),
                    text=str(body_obj.get("text") or ""),
                    error=str(body_obj.get("error") or ""),
                    seen_supplement_seq=seen_supp_val,
                )
                await self._send_json(writer, 200, "OK", res)
                return

            if action == "events":
                if method != "GET":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use GET"})
                    return
                limit = int((query.get("limit") or ["20"])[0])
                after_raw = (query.get("after_seq") or [""])[0]
                after_seq = int(after_raw) if after_raw else None
                res = self.hub.events(room_id, limit=limit, after_seq=after_seq)
                await self._send_json(writer, 200, "OK", res)
                return

            if action == "status":
                if method != "GET":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use GET"})
                    return
                res = self.hub.status(room_id)
                await self._send_json(writer, 200, "OK", res)
                return

            if action == "control":
                if method != "POST":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use POST"})
                    return
                raw_live = body_obj.get("live")
                live_val = None if raw_live is None else bool(raw_live)
                res = self.hub.control(
                    room_id,
                    action=str(body_obj.get("action") or ""),
                    member_id=str(body_obj.get("member_id") or ""),
                    force=bool(body_obj.get("force", False)),
                    target=str(body_obj.get("target") or ""),
                    live=live_val,
                    msg_id=str(body_obj.get("msg_id") or ""),
                    group_openid=str(body_obj.get("group_openid") or ""),
                    sender_openid=str(body_obj.get("sender_openid") or ""),
                    event_id=str(body_obj.get("event_id") or ""),
                    uses_left=int(body_obj.get("uses_left") or 5),
                    seq=int(body_obj.get("seq") or 0),
                    qq_msg_id=str(body_obj.get("qq_msg_id") or ""),
                    qq_msg_idx=str(body_obj.get("qq_msg_idx") or ""),
                )
                await self._send_json(writer, 200, "OK", res)
                return

            await self._send_json(writer, 404, "Not Found", {"error": "not found"})
        except ValueError as exc:
            try:
                await self._send_json(writer, 400, "Bad Request", {"error": str(exc)})
            except Exception:
                pass
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            logger.debug("Room HTTP client error: %s", exc)
            try:
                await self._send_json(writer, 500, "Internal Server Error", {"error": str(exc)})
            except Exception:
                pass
        finally:
            self._client_writers.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
