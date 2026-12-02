from __future__ import annotations

import asyncio
import base64
import inspect
import io
import json
import logging
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx
import websockets
from PIL import Image

from autoarkknights.bot.qq_markdown import (
    has_rich_markdown,
    markdown_to_clean_text,
    render_markdown_card_png,
    sanitize_for_qq_markdown,
)
from autoarkknights.config import QQOfficialConfig

logger = logging.getLogger(__name__)

# Official QQ Bot Gateway Opcodes
OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11

# Official QQ Bot Intent: GROUP_AND_C2C_EVENT (1 << 25 = 33554432)
INTENT_GROUP_AND_C2C_EVENT = 1 << 25


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _split_text_chunks(text: str, max_len: int = 1800) -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    if len(clean) <= max_len:
        return [clean]
    chunks: list[str] = []
    remaining = clean
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, max_len)
        if cut < max_len // 2:
            cut = max_len
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return [c for c in chunks if c]


def _ensure_qq_image_size(image_bytes: bytes, max_bytes: int = 4_200_000) -> tuple[bytes, str]:
    """Ensure image stays well under QQ Bot's 5MB base64 file_data limit."""
    if len(image_bytes) <= max_bytes:
        ext = "png" if image_bytes.startswith(b"\x89PNG") else "jpg"
        return image_bytes, ext
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    for quality in (82, 70, 55):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        out = buf.getvalue()
        if len(out) <= max_bytes:
            return out, "jpg"
    img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=65, optimize=True)
    return buf.getvalue(), "jpg"


@dataclass
class OfficialQQMessage:
    msg_id: str
    user_openid: str
    text: str
    chat_type: str = "c2c"  # "c2c" or "group"
    group_openid: str | None = None
    attachment_paths: list[str] = field(default_factory=list)
    raw_attachments: list[dict[str, Any]] = field(default_factory=list)
    received_at: float = field(default_factory=time.monotonic)


OfficialMessageHandler = Callable[[OfficialQQMessage], Awaitable[None]]


class QQOfficialBotClient:
    """Official QQ Open Platform v2 WebSocket Bot client (C2C private chat + rich media base64 upload)."""

    def __init__(
        self,
        config: QQOfficialConfig,
        on_message: OfficialMessageHandler,
        intents: int = INTENT_GROUP_AND_C2C_EVENT,
    ) -> None:
        self.config = config
        self.on_message = on_message
        self.intents = intents

        self._access_token: str = ""
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

        self._session_id: str | None = None
        self._last_seq: int | None = None
        self._stop_event = asyncio.Event()
        self._runner_task: asyncio.Task[None] | None = None
        self._active_ws: Any = None

        self._seen_msg_ids: OrderedDict[str, float] = OrderedDict()
        self._last_inbound_msg: dict[str, tuple[str, float]] = {}
        self._msg_seq_counters: dict[str, int] = {}
        self._logged_openids: set[str] = set()
        self._native_markdown_supported: bool | None = None
        self._markdown_mode_override: str | None = None

        self._http_client: httpx.AsyncClient | None = None

    @property
    def effective_markdown_mode(self) -> str:
        mode = (self._markdown_mode_override or self.config.markdown_mode or "auto").strip().lower()
        return mode if mode in ("auto", "native", "image", "text") else "auto"

    @property
    def native_markdown_supported(self) -> bool | None:
        return self._native_markdown_supported

    def set_markdown_mode(self, mode: str) -> str:
        clean = mode.strip().lower()
        if clean not in ("auto", "native", "image", "text"):
            raise ValueError(f"Unsupported markdown_mode: {mode}")
        self._markdown_mode_override = clean
        if clean in ("auto", "native"):
            # Allow re-testing native markdown if user explicitly switches back
            self._native_markdown_supported = None
        return clean

    @property
    def api_base_url(self) -> str:
        if self.config.api_base_url:
            return self.config.api_base_url.rstrip("/")
        if self.config.sandbox:
            return "https://sandbox.api.sgroup.qq.com"
        return "https://api.sgroup.qq.com"

    def _get_http(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            trust_env = not (_is_loopback_url(self.api_base_url) or _is_loopback_url(self.config.token_url))
            self._http_client = httpx.AsyncClient(timeout=30.0, follow_redirects=True, trust_env=trust_env)
        return self._http_client

    async def close(self) -> None:
        self._stop_event.set()
        if self._active_ws is not None:
            try:
                await self._active_ws.close()
            except Exception:
                pass
        if self._runner_task is not None and not self._runner_task.done():
            self._runner_task.cancel()
            try:
                await self._runner_task
            except (asyncio.CancelledError, Exception):
                pass
        self._runner_task = None
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    async def get_access_token(self, force_refresh: bool = False) -> str:
        async with self._token_lock:
            now = time.monotonic()
            if not force_refresh and self._access_token and now < (self._token_expires_at - 60.0):
                return self._access_token

            if not self.config.app_id or not self.config.client_secret:
                raise RuntimeError("qq_official.app_id / client_secret 未配置，无法获取 QQ 官方机器人 AccessToken。")

            client = self._get_http()
            resp = await client.post(
                self.config.token_url,
                json={
                    "appId": self.config.app_id,
                    "clientSecret": self.config.client_secret,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            token = str(data.get("access_token") or "").strip()
            if not token:
                raise RuntimeError(f"获取 QQ Bot AccessToken 失败: {data}")
            expires_in = int(data.get("expires_in") or 7200)
            self._access_token = token
            self._token_expires_at = time.monotonic() + max(120, expires_in)
            logger.info("Refreshed QQ Official Bot access_token (expires_in=%ds).", expires_in)
            return token

    async def _auth_headers(self, force_refresh: bool = False) -> dict[str, str]:
        token = await self.get_access_token(force_refresh=force_refresh)
        return {
            "Authorization": f"QQBot {token}",
            "Content-Type": "application/json; charset=utf-8",
        }

    async def get_gateway_url(self) -> str:
        client = self._get_http()
        headers = await self._auth_headers()
        resp = await client.get(f"{self.api_base_url}/gateway", headers=headers)
        if resp.status_code == 401:
            headers = await self._auth_headers(force_refresh=True)
            resp = await client.get(f"{self.api_base_url}/gateway", headers=headers)
        resp.raise_for_status()
        data = resp.json()
        url = str(data.get("url") or "").strip()
        if not url:
            raise RuntimeError(f"QQ Bot /gateway 未返回有效的 WebSocket URL: {data}")
        return url

    def _next_msg_seq(self, msg_id: str) -> int:
        seq = self._msg_seq_counters.get(msg_id, 0) + 1
        self._msg_seq_counters[msg_id] = seq
        if len(self._msg_seq_counters) > 256:
            oldest = next(iter(self._msg_seq_counters))
            self._msg_seq_counters.pop(oldest, None)
        return seq

    def _resolve_passive_msg_id(self, user_openid: str, explicit_msg_id: str | None = None) -> str | None:
        if explicit_msg_id:
            return explicit_msg_id
        rec = self._last_inbound_msg.get(user_openid)
        if rec is None:
            return None
        msg_id, ts = rec
        if (time.monotonic() - ts) <= max(10, int(self.config.passive_reply_window_seconds)):
            return msg_id
        return None

    async def _post_api(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        client = self._get_http()
        headers = await self._auth_headers()
        url = f"{self.api_base_url}{path}"
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code == 401:
            headers = await self._auth_headers(force_refresh=True)
            resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"QQ API {path} failed ({resp.status_code}): {resp.text[:300]}",
                request=resp.request,
                response=resp,
            )
        return resp.json() if resp.content else {}

    async def _post_c2c_message(
        self,
        user_openid: str,
        base_payload: dict[str, Any],
        reply_msg_id: str | None = None,
    ) -> dict[str, Any]:
        path = f"/v2/users/{user_openid}/messages"
        passive_id = self._resolve_passive_msg_id(user_openid, reply_msg_id)
        if passive_id:
            payload = dict(base_payload)
            payload["msg_id"] = passive_id
            payload["msg_seq"] = self._next_msg_seq(passive_id)
            try:
                return await self._post_api(path, payload)
            except httpx.HTTPStatusError as exc:
                logger.warning(
                    "Passive C2C reply failed for openid=%s (msg_id=%s): %s; retrying as active message.",
                    user_openid,
                    passive_id,
                    exc,
                )
        # Fallback to active C2C message (no msg_id)
        return await self._post_api(path, dict(base_payload))

    async def send_c2c_text(
        self,
        user_openid: str,
        text: str,
        reply_msg_id: str | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for chunk in _split_text_chunks(text):
            res = await self._post_c2c_message(
                user_openid,
                {"content": chunk, "msg_type": 0},
                reply_msg_id=reply_msg_id,
            )
            results.append(res)
        return results

    @staticmethod
    def _is_markdown_permission_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        markers = (
            "11253",
            "privilege",
            "permission",
            "markdown",
            "not support",
            "无权限",
            "权限",
            "模板",
        )
        return any(m in msg for m in markers)

    async def send_c2c_markdown(
        self,
        user_openid: str,
        text: str,
        reply_msg_id: str | None = None,
        mode_override: str | None = None,
    ) -> str:
        """Send a Markdown-formatted C2C message using the configured rendering mode.

        Returns the actual delivery format used: ``"native"``, ``"image"``, or ``"text"``.
        """
        raw = (text or "").strip()
        if not raw:
            return "text"

        mode = (mode_override or self.effective_markdown_mode).strip().lower()
        if mode not in ("auto", "native", "image", "text"):
            mode = "auto"

        if mode == "text":
            await self.send_c2c_text(user_openid, markdown_to_clean_text(raw), reply_msg_id=reply_msg_id)
            return "text"

        if mode == "image":
            if has_rich_markdown(raw):
                try:
                    png_bytes = render_markdown_card_png(raw)
                    await self.send_c2c_image(
                        user_openid,
                        png_bytes,
                        filename="reply.png",
                        reply_msg_id=reply_msg_id,
                    )
                    return "image"
                except Exception as exc:
                    logger.warning("Markdown card image render/send failed; falling back to clean text: %s", exc)
            await self.send_c2c_text(user_openid, markdown_to_clean_text(raw), reply_msg_id=reply_msg_id)
            return "text"

        # mode in ("auto", "native"): try native QQ msg_type=2 Markdown first unless already known unsupported
        if self._native_markdown_supported is not False:
            md_safe = sanitize_for_qq_markdown(raw)
            chunks = _split_text_chunks(md_safe, max_len=1800)
            try:
                for chunk in chunks:
                    await self._post_c2c_message(
                        user_openid,
                        {"msg_type": 2, "markdown": {"content": chunk}},
                        reply_msg_id=reply_msg_id,
                    )
                self._native_markdown_supported = True
                return "native"
            except httpx.HTTPStatusError as exc:
                if self._is_markdown_permission_error(exc):
                    self._native_markdown_supported = False
                    logger.info(
                        "QQ native Markdown (msg_type=2) unavailable on this bot (%s); switching to automatic fallback.",
                        exc,
                    )
                else:
                    logger.warning("QQ native Markdown send failed (%s); falling back.", exc)
            except Exception as exc:
                logger.warning("QQ native Markdown send error (%s); falling back.", exc)

        # Fallback when native msg_type=2 is unavailable:
        # In "auto" mode, render rich Markdown (headings/tables/code/lists) as a crisp PNG card;
        # keep short casual replies as clean Markdown-stripped plain text.
        if mode == "auto" and has_rich_markdown(raw):
            try:
                png_bytes = render_markdown_card_png(raw)
                await self.send_c2c_image(
                    user_openid,
                    png_bytes,
                    filename="reply.png",
                    reply_msg_id=reply_msg_id,
                )
                return "image"
            except Exception as exc:
                logger.warning("Fallback Markdown card send failed; falling back to clean text: %s", exc)

        await self.send_c2c_text(user_openid, markdown_to_clean_text(raw), reply_msg_id=reply_msg_id)
        return "text"

    async def send_c2c_image(
        self,
        user_openid: str,
        image_bytes: bytes,
        filename: str = "screenshot.jpg",
        caption: str = "",
        reply_msg_id: str | None = None,
    ) -> dict[str, Any]:
        safe_bytes, ext = _ensure_qq_image_size(image_bytes)
        safe_name = filename if "." in filename else f"{filename}.{ext}"
        b64 = base64.b64encode(safe_bytes).decode("ascii")

        upload_resp = await self._post_api(
            f"/v2/users/{user_openid}/files",
            {
                "file_type": 1,
                "file_data": b64,
                "file_name": safe_name,
                "srv_send_msg": False,
            },
        )
        file_info = upload_resp.get("file_info")
        if not file_info:
            raise RuntimeError(f"QQ /files 上传成功但未返回 file_info: {upload_resp}")

        msg_payload: dict[str, Any] = {
            "msg_type": 7,
            "media": {"file_info": file_info},
        }
        if caption.strip():
            msg_payload["content"] = caption.strip()
        return await self._post_c2c_message(user_openid, msg_payload, reply_msg_id=reply_msg_id)

    async def send_c2c_image_file(
        self,
        user_openid: str,
        file_path: str | Path,
        caption: str = "",
        reply_msg_id: str | None = None,
    ) -> dict[str, Any]:
        p = Path(file_path)
        if not p.is_file():
            raise FileNotFoundError(f"Screenshot file not found: {p}")
        return await self.send_c2c_image(
            user_openid=user_openid,
            image_bytes=p.read_bytes(),
            filename=p.name,
            caption=caption,
            reply_msg_id=reply_msg_id,
        )

    async def _download_inbound_attachments(self, attachments: list[dict[str, Any]]) -> list[str]:
        if not attachments:
            return []
        save_dir = Path(self.config.inbound_media_dir)
        save_dir.mkdir(parents=True, exist_ok=True)
        client = self._get_http()
        saved: list[str] = []
        for att in attachments:
            if not isinstance(att, dict):
                continue
            url = str(att.get("url") or "").strip()
            if not url:
                continue
            if url.startswith("//"):
                url = "https:" + url
            ctype = str(att.get("content_type") or "").lower()
            if ctype and not ctype.startswith("image/"):
                continue
            ext = ".png" if "png" in ctype else ".jpg"
            fname = f"qq_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}{ext}"
            out_path = save_dir / fname
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                out_path.write_bytes(resp.content)
                saved.append(str(out_path.resolve()))
            except Exception as exc:
                logger.warning("Failed to download QQ inbound attachment %s: %s", url, exc)
        return saved

    def _is_duplicate_msg(self, msg_id: str) -> bool:
        if not msg_id:
            return False
        if msg_id in self._seen_msg_ids:
            return True
        self._seen_msg_ids[msg_id] = time.monotonic()
        while len(self._seen_msg_ids) > 512:
            self._seen_msg_ids.popitem(last=False)
        return False

    async def _handle_dispatch(self, event_type: str, data: dict[str, Any]) -> None:
        if event_type == "READY":
            self._session_id = str(data.get("session_id") or "") or None
            bot_name = (data.get("user") or {}).get("username") or self.config.app_id
            logger.info("QQ Official Bot READY as '%s' (session_id=%s).", bot_name, self._session_id)
            return
        if event_type == "RESUMED":
            logger.info("QQ Official Bot session RESUMED.")
            return
        if event_type != "C2C_MESSAGE_CREATE":
            logger.debug("Ignoring non-C2C QQ event: %s", event_type)
            return

        msg_id = str(data.get("id") or "").strip()
        if self._is_duplicate_msg(msg_id):
            logger.debug("Skipping duplicate C2C msg_id=%s", msg_id)
            return

        author = data.get("author") or {}
        user_openid = str(author.get("user_openid") or author.get("id") or "").strip()
        if not user_openid:
            logger.warning("Received C2C_MESSAGE_CREATE without user_openid: %s", data)
            return

        if user_openid not in self._logged_openids:
            self._logged_openids.add(user_openid)
            logger.info("QQ C2C sender openid=%s (you may add this to qq_official.allowed_openids)", user_openid)

        if self.config.allowed_openids and user_openid not in self.config.allowed_openids:
            logger.warning("Blocked unauthorized QQ C2C openid=%s", user_openid)
            return

        if msg_id:
            self._last_inbound_msg[user_openid] = (msg_id, time.monotonic())

        text = str(data.get("content") or "").strip()
        raw_atts = [a for a in (data.get("attachments") or []) if isinstance(a, dict)]
        att_paths = await self._download_inbound_attachments(raw_atts)

        msg = OfficialQQMessage(
            msg_id=msg_id,
            user_openid=user_openid,
            text=text,
            chat_type="c2c",
            attachment_paths=att_paths,
            raw_attachments=raw_atts,
        )
        asyncio.create_task(self._dispatch_user_message(msg), name=f"qq:c2c:{msg_id[:8]}")

    async def _dispatch_user_message(self, msg: OfficialQQMessage) -> None:
        try:
            await self.on_message(msg)
        except Exception:
            logger.exception("Unhandled error while handling QQ C2C message %s", msg.msg_id)

    async def _run_single_ws_session(self, gateway_url: str) -> None:
        connect_kwargs: dict[str, Any] = {"ping_interval": None}
        if _is_loopback_url(gateway_url):
            sig = inspect.signature(websockets.connect)
            if "proxy" in sig.parameters:
                connect_kwargs["proxy"] = None

        heartbeat_task: asyncio.Task[None] | None = None
        async with websockets.connect(gateway_url, **connect_kwargs) as ws:
            self._active_ws = ws
            try:
                async for raw in ws:
                    if self._stop_event.is_set():
                        break
                    try:
                        frame = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    op = frame.get("op")
                    seq = frame.get("s")
                    if seq is not None:
                        self._last_seq = int(seq)

                    if op == OP_HELLO:
                        interval_ms = int((frame.get("d") or {}).get("heartbeat_interval") or 30000)
                        interval_s = max(1.0, interval_ms / 1000.0)
                        if heartbeat_task is not None and not heartbeat_task.done():
                            heartbeat_task.cancel()

                        async def _heartbeat_loop() -> None:
                            while not self._stop_event.is_set():
                                await asyncio.sleep(interval_s)
                                await ws.send(json.dumps({"op": OP_HEARTBEAT, "d": self._last_seq}))

                        heartbeat_task = asyncio.create_task(_heartbeat_loop(), name="qq:heartbeat")
                        token = await self.get_access_token()
                        if self._session_id and self._last_seq is not None:
                            await ws.send(
                                json.dumps(
                                    {
                                        "op": OP_RESUME,
                                        "d": {
                                            "token": f"QQBot {token}",
                                            "session_id": self._session_id,
                                            "seq": self._last_seq,
                                        },
                                    }
                                )
                            )
                        else:
                            await ws.send(
                                json.dumps(
                                    {
                                        "op": OP_IDENTIFY,
                                        "d": {
                                            "token": f"QQBot {token}",
                                            "intents": self.intents,
                                            "shard": [0, 1],
                                            "properties": {
                                                "$os": "windows",
                                                "$browser": "autoarkknights",
                                                "$device": "autoarkknights",
                                            },
                                        },
                                    }
                                )
                            )
                    elif op == OP_DISPATCH:
                        event_type = str(frame.get("t") or "")
                        data = frame.get("d") or {}
                        if isinstance(data, dict):
                            await self._handle_dispatch(event_type, data)
                    elif op == OP_RECONNECT:
                        logger.info("QQ Gateway requested RECONNECT (op=7).")
                        break
                    elif op == OP_INVALID_SESSION:
                        logger.warning("QQ Gateway sent INVALID_SESSION (op=9); resetting session_id.")
                        self._session_id = None
                        self._last_seq = None
                        break
                    elif op == OP_HEARTBEAT_ACK:
                        logger.debug("QQ Gateway heartbeat ACK.")
            finally:
                self._active_ws = None
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except (asyncio.CancelledError, Exception):
                        pass

    async def run_forever(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                gw_url = await self.get_gateway_url()
                logger.info("Connecting to QQ Official Bot WebSocket gateway: %s", gw_url)
                backoff = 1.0
                await self._run_single_ws_session(gw_url)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("QQ WebSocket connection error: %s (retrying in %.1fs)", exc, backoff)
            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(30.0, backoff * 2.0)

    def start_background(self) -> asyncio.Task[None]:
        self._stop_event.clear()
        self._runner_task = asyncio.create_task(self.run_forever(), name="qq:official_ws")
        return self._runner_task
