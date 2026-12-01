from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from autoarkknights.bot.ws_transport import WSConnection, WSRequestInfo, WebSocketClosed, WebSocketServer
from autoarkknights.config import OneBotConfig
from autoarkknights.core.types import ImageAttachment

logger = logging.getLogger(__name__)

_CQ_TAG_RE = re.compile(r"\[CQ:([a-zA-Z0-9_.-]+)(?:,([^\]]*))?\]")


@dataclass
class IncomingQQMessage:
    message_type: str  # "private" | "group"
    user_id: int
    group_id: int | None
    self_id: int
    text: str
    mentioned_self: bool = False
    image_urls: list[str] = field(default_factory=list)
    raw_event: dict[str, Any] = field(default_factory=dict)

    @property
    def session_id(self) -> str:
        if self.message_type == "group" and self.group_id is not None:
            return f"group:{self.group_id}"
        return f"private:{self.user_id}"


def parse_onebot_message(event: dict[str, Any], self_id: int) -> tuple[str, bool, list[str]]:
    """Parse OneBot v11 message payload supporting both segment array and CQ-code string formats."""
    msg = event.get("message")
    text_parts: list[str] = []
    mentioned_self = False
    image_urls: list[str] = []

    if isinstance(msg, list):
        for seg in msg:
            if not isinstance(seg, dict):
                continue
            stype = seg.get("type")
            data = seg.get("data") or {}
            if stype == "text":
                text_parts.append(str(data.get("text", "")))
            elif stype == "at":
                qq = str(data.get("qq", ""))
                if qq == str(self_id) or qq == "all":
                    mentioned_self = True
            elif stype == "image":
                url = data.get("url") or data.get("file")
                if isinstance(url, str) and (url.startswith("http://") or url.startswith("https://")):
                    image_urls.append(url)
    else:
        raw = str(msg if msg is not None else event.get("raw_message", ""))
        pos = 0
        for m in _CQ_TAG_RE.finditer(raw):
            if m.start() > pos:
                text_parts.append(html.unescape(raw[pos : m.start()]))
            cq_type = m.group(1)
            params_str = m.group(2) or ""
            params: dict[str, str] = {}
            for kv in params_str.split(","):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    params[k.strip()] = html.unescape(v.strip())
            if cq_type == "at" and params.get("qq") in (str(self_id), "all"):
                mentioned_self = True
            elif cq_type == "image":
                url = params.get("url") or params.get("file") or ""
                if url.startswith("http://") or url.startswith("https://"):
                    image_urls.append(url)
            pos = m.end()
        if pos < len(raw):
            text_parts.append(html.unescape(raw[pos:]))

    cleaned_text = "".join(text_parts).strip()
    return cleaned_text, mentioned_self, image_urls


def build_onebot_segments(text: str, images: list[ImageAttachment] | None = None) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    if text:
        segments.append({"type": "text", "data": {"text": text}})
    for img in images or []:
        segments.append({"type": "image", "data": {"file": f"base64://{img.to_base64()}"}})
    return segments


async def download_qq_images(urls: list[str], max_images: int = 2) -> list[ImageAttachment]:
    """Download incoming QQ images so the multimodal LLM can inspect them."""
    results: list[ImageAttachment] = []
    if not urls:
        return results
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for url in urls[:max_images]:
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                ctype = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                if not ctype.startswith("image/"):
                    ctype = "image/jpeg"
                results.append(ImageAttachment(data=resp.content, mime_type=ctype, label="qq_user_image"))
            except Exception as exc:
                logger.warning("Failed to download QQ image %s: %s", url, exc)
    return results


MessageHandler = Callable[[IncomingQQMessage], Awaitable[None]]


class OneBotV11Server:
    """OneBot v11 Reverse WebSocket server compatible with NapCatQQ, Lagrange.Core, and LLOneBot."""

    def __init__(
        self,
        config: OneBotConfig,
        on_message: MessageHandler,
        prefer_stdlib_ws: bool = False,
    ) -> None:
        self.config = config
        self.on_message = on_message
        self._ws_server = WebSocketServer(
            host=config.host,
            port=config.port,
            handler=self._handle_connection,
            auth_checker=self._check_auth,
            prefer_stdlib=prefer_stdlib_ws,
        )
        self._connections: dict[int, WSConnection] = {}
        self._pending_echoes: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()

    @property
    def bound_port(self) -> int:
        return self._ws_server.bound_port

    @property
    def connected_bots(self) -> list[int]:
        return list(self._connections.keys())

    def _check_auth(self, info: WSRequestInfo) -> tuple[int, str] | None:
        expected_path = self.config.ws_path.rstrip("/") or "/"
        actual_path = info.path.rstrip("/") or "/"
        if expected_path != "/" and actual_path != expected_path:
            return 404, f"WebSocket path mismatch (expected {self.config.ws_path})"

        token = self.config.access_token.strip()
        if not token:
            return None

        auth_header = info.headers.get("authorization", "").strip()
        header_token = ""
        if auth_header.lower().startswith("bearer "):
            header_token = auth_header[7:].strip()
        elif auth_header.lower().startswith("token "):
            header_token = auth_header[6:].strip()

        query_tokens = info.query.get("access_token") or []
        query_token = query_tokens[0] if query_tokens else ""

        if header_token == token or query_token == token:
            return None
        logger.warning("Rejected OneBot WS connection from %s: invalid access token", info.remote_addr)
        return 401, "Invalid access_token"

    async def start(self) -> None:
        await self._ws_server.start()
        logger.info(
            "OneBot v11 Reverse WS listening on ws://%s:%d%s",
            self.config.host,
            self.bound_port,
            self.config.ws_path,
        )
        if not self.config.allowed_users:
            logger.warning(
                "onebot.allowed_users is empty! All QQ messages will be ignored until you add your QQ number."
            )

    async def stop(self) -> None:
        for task in list(self._bg_tasks):
            task.cancel()
        for conn in list(self._connections.values()):
            await conn.close()
        self._connections.clear()
        await self._ws_server.stop()

    async def _handle_connection(self, conn: WSConnection) -> None:
        raw_self = conn.info.headers.get("x-self-id", "0")
        try:
            bot_id = int(raw_self)
        except ValueError:
            bot_id = 0

        self._connections[bot_id] = conn
        logger.info("OneBot client connected from %s (self_id=%s)", conn.info.remote_addr, bot_id)

        try:
            while True:
                raw_text = await conn.recv_text()
                try:
                    data = json.loads(raw_text)
                except json.JSONDecodeError:
                    logger.warning("Ignoring non-JSON OneBot payload: %s", raw_text[:120])
                    continue

                if not isinstance(data, dict):
                    continue

                # Handle API call response matched by echo
                echo = data.get("echo")
                if echo and str(echo) in self._pending_echoes:
                    fut = self._pending_echoes.pop(str(echo))
                    if not fut.done():
                        fut.set_result(data)
                    continue

                # Update bot_id dynamically if X-Self-ID header wasn't set
                evt_self_id = data.get("self_id")
                if evt_self_id and bot_id == 0:
                    new_id = int(evt_self_id)
                    self._connections.pop(0, None)
                    bot_id = new_id
                    self._connections[bot_id] = conn

                post_type = data.get("post_type")
                if post_type == "meta_event":
                    continue
                if post_type == "message":
                    self._dispatch_message_event(data, bot_id)
        except WebSocketClosed:
            logger.info("OneBot client disconnected (self_id=%s)", bot_id)
        except Exception:
            logger.exception("Unexpected error in OneBot connection loop (self_id=%s)", bot_id)
        finally:
            if self._connections.get(bot_id) is conn:
                self._connections.pop(bot_id, None)

    def _is_authorized_message(self, msg_type: str, user_id: int, group_id: int | None) -> bool:
        if user_id not in self.config.allowed_users:
            return False
        if msg_type == "private":
            return True
        if msg_type == "group":
            return group_id is not None and group_id in self.config.allowed_groups
        return False

    def _dispatch_message_event(self, event: dict[str, Any], bot_id: int) -> None:
        msg_type = str(event.get("message_type") or "")
        user_id = int(event.get("user_id") or 0)
        group_id = int(event["group_id"]) if event.get("group_id") is not None else None
        self_id = int(event.get("self_id") or bot_id)

        if user_id == self_id or user_id == 0:
            return
        if not self._is_authorized_message(msg_type, user_id, group_id):
            logger.debug("Ignored unauthorized message from user=%s group=%s type=%s", user_id, group_id, msg_type)
            return

        text, mentioned_self, image_urls = parse_onebot_message(event, self_id)
        if msg_type == "group" and self.config.group_require_at:
            has_prefix = any(text.startswith(p) for p in self.config.command_prefixes)
            if not mentioned_self and not has_prefix:
                return

        if not text and not image_urls:
            return

        incoming = IncomingQQMessage(
            message_type=msg_type,
            user_id=user_id,
            group_id=group_id,
            self_id=self_id,
            text=text,
            mentioned_self=mentioned_self,
            image_urls=image_urls,
            raw_event=event,
        )
        task = asyncio.create_task(self._run_message_handler(incoming))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _run_message_handler(self, msg: IncomingQQMessage) -> None:
        try:
            await self.on_message(msg)
        except Exception:
            logger.exception("Error handling incoming QQ message from %s", msg.session_id)

    def _get_connection(self, self_id: int | None = None) -> WSConnection:
        if self_id is not None and self_id in self._connections:
            return self._connections[self_id]
        if self._connections:
            return next(iter(self._connections.values()))
        raise RuntimeError("No OneBot client is currently connected.")

    async def call_action(
        self,
        action: str,
        params: dict[str, Any],
        self_id: int | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        conn = self._get_connection(self_id)
        echo = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_echoes[echo] = fut

        payload = {"action": action, "params": params, "echo": echo}
        try:
            await conn.send_text(json.dumps(payload, ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending_echoes.pop(echo, None)
            logger.warning("OneBot action '%s' timed out waiting for echo", action)
            return {"status": "timeout", "retcode": -1}
        except Exception:
            self._pending_echoes.pop(echo, None)
            raise

    async def send_private_msg(
        self,
        user_id: int,
        text: str,
        images: list[ImageAttachment] | None = None,
        self_id: int | None = None,
    ) -> dict[str, Any]:
        segments = build_onebot_segments(text, images)
        if not segments:
            return {"status": "skipped"}
        return await self.call_action(
            "send_private_msg",
            {"user_id": int(user_id), "message": segments},
            self_id=self_id,
        )

    async def send_group_msg(
        self,
        group_id: int,
        text: str,
        images: list[ImageAttachment] | None = None,
        self_id: int | None = None,
    ) -> dict[str, Any]:
        segments = build_onebot_segments(text, images)
        if not segments:
            return {"status": "skipped"}
        return await self.call_action(
            "send_group_msg",
            {"group_id": int(group_id), "message": segments},
            self_id=self_id,
        )

    async def send_reply(
        self,
        target: IncomingQQMessage,
        text: str,
        images: list[ImageAttachment] | None = None,
    ) -> dict[str, Any]:
        if target.message_type == "group" and target.group_id is not None:
            return await self.send_group_msg(target.group_id, text, images=images, self_id=target.self_id)
        return await self.send_private_msg(target.user_id, text, images=images, self_id=target.self_id)
