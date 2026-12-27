from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import os
import re
import tempfile
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit

import httpx
import websockets

from mochipaw.bot.qq_markdown import (
    has_rich_markdown,
    markdown_to_clean_text,
    render_markdown_card_png,
    sanitize_for_qq_markdown,
)
from mochipaw.bot.qq_media import (
    DEFAULT_ALLOWED_FILE_EXTENSIONS,
    DEFAULT_INBOUND_MAX_FILE_BYTES,
    DEFAULT_OUTBOUND_MAX_FILE_BYTES,
    FILE_MIME_TO_EXT,
    IMAGE_EXTENSIONS,
    IMAGE_MIME_TO_EXT,
    QQ_DIRECT_UPLOAD_MAX_BYTES,
    QQ_FILE_TYPE_FILE,
    QQ_MD5_10M_BYTES,
    QQ_RETRYABLE_UPLOAD_CODES,
    QQ_UPLOAD_ATTEMPTS,
    InboundAttachment,
    OutboundFileError,
    _GENERIC_CONTENT_TYPES,
    _VALID_EXT_RE,
    _as_int,
    _ensure_qq_image_size,
    _is_loopback_url,
    _split_text_chunks,
    classify_inbound_attachment,
    detect_image_magic,
    extract_content_disposition_filename,
    format_file_size,
    is_sensitive_outbound_path,
    normalize_content_type,
    resolve_outbound_file,
    sanitize_inbound_filename,
)
from mochipaw.bot.qq_stream import (
    MAX_STREAM_FLUSH_RETRIES,
    MIN_STREAM_THROTTLE_MS,
    STREAM_CONTENT_TYPE_MARKDOWN,
    STREAM_INPUT_MODE_REPLACE,
    STREAM_INPUT_STATE_DONE,
    STREAM_INPUT_STATE_GENERATING,
    C2CStreamSession,
)
from mochipaw.config import QQOfficialConfig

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

_LEADING_QQ_MENTION_RE = re.compile(r"^(?:\s*<@!?[^>]+>)+\s*")


class GroupPassiveReplyExpiredError(RuntimeError):
    """Raised when a QQ group reply lacks a valid passive msg_id and active fallback is disabled."""


def _strip_qq_mention_tags(raw_text: str) -> str:
    return _LEADING_QQ_MENTION_RE.sub("", raw_text or "").strip()


def _is_truthy_bot_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def _extract_qq_quote_meta(data: dict[str, Any]) -> dict[str, str]:
    """Extract reliable QQ Bot v2 quote/reference metadata without guessing."""
    msg_idx = ""
    ref_msg_id = ""
    ref_msg_idx = ""
    ref_content = ""
    ref_author = ""

    scene = data.get("message_scene")
    if isinstance(scene, dict):
        ext_list = scene.get("ext")
        if isinstance(ext_list, list):
            for entry in ext_list:
                if not isinstance(entry, str) or "=" not in entry:
                    continue
                k, v = entry.split("=", 1)
                k_clean = k.strip().lower()
                v_clean = v.strip()
                if not v_clean:
                    continue
                if k_clean == "msg_idx" and not msg_idx:
                    msg_idx = v_clean
                elif k_clean == "ref_msg_idx" and not ref_msg_idx:
                    ref_msg_idx = v_clean

    msg_ref = data.get("message_reference")
    if isinstance(msg_ref, dict):
        ref_msg_id = str(msg_ref.get("message_id") or msg_ref.get("id") or "").strip()

    for ref_key in ("referenced_message", "reply"):
        ref_obj = data.get(ref_key)
        if not isinstance(ref_obj, dict):
            continue
        if not ref_msg_id:
            ref_msg_id = str(ref_obj.get("id") or ref_obj.get("message_id") or "").strip()
        if not ref_content:
            ref_content = str(ref_obj.get("content") or ref_obj.get("text") or "").strip()
        if not ref_author:
            ra = ref_obj.get("author")
            if isinstance(ra, dict):
                ref_author = str(
                    ra.get("member_nickname") or ra.get("username") or ra.get("nickname") or ra.get("nick") or ""
                ).strip()
            elif isinstance(ra, str):
                ref_author = ra.strip()

    return {
        "msg_idx": msg_idx,
        "ref_msg_id": ref_msg_id,
        "ref_msg_idx": ref_msg_idx,
        "ref_content": ref_content,
        "ref_author": ref_author,
    }


@dataclass
class OfficialQQMessage:
    msg_id: str
    user_openid: str
    text: str
    event_id: str = ""
    chat_type: str = "c2c"  # "c2c" or "group"
    group_openid: str | None = None
    is_mention_me: bool = False
    mentions: list[dict[str, Any]] = field(default_factory=list)
    sender_name: str = ""
    sender_role: str = ""
    timestamp: str = ""
    raw_text: str = ""
    msg_idx: str = ""
    ref_msg_id: str = ""
    ref_msg_idx: str = ""
    ref_content: str = ""
    ref_author: str = ""
    attachment_paths: list[str] = field(default_factory=list)
    attachments: list[InboundAttachment] = field(default_factory=list)
    skipped_attachments: list[str] = field(default_factory=list)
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
        on_ready: Callable[[], Awaitable[None]] | None = None,
        msg_seq_store_path: Path | str | None = None,
    ) -> None:
        self.config = config
        self.on_message = on_message
        self.intents = intents
        self.on_ready = on_ready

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
        self._msg_seq_store_path: Path | None = Path(msg_seq_store_path) if msg_seq_store_path else None
        self._msg_seq_counters: OrderedDict[str, int] = OrderedDict()
        self._load_msg_seq_store()
        self._last_sent_msg_meta: dict[str, str] = {}
        self._upload_retry_delay: float = 1.0
        self._logged_openids: set[str] = set()
        self._logged_groups: set[str] = set()
        self._unconfigured_notified_openids: set[str] = set()
        self._bot_user_id: str = ""
        self._bot_username: str = ""
        self._native_markdown_supported: bool | None = None
        self._markdown_mode_override: str | None = None
        self._stream_messages_supported: bool | None = None
        self._streaming_override: bool | None = None

        self._http_client: httpx.AsyncClient | None = None
        self._min_heartbeat_interval_s: float = 1.0

    @property
    def effective_markdown_mode(self) -> str:
        mode = (self._markdown_mode_override or self.config.markdown_mode or "auto").strip().lower()
        return mode if mode in ("auto", "native", "image", "text") else "auto"

    @property
    def native_markdown_supported(self) -> bool | None:
        return self._native_markdown_supported

    @property
    def effective_streaming_enabled(self) -> bool:
        if self._streaming_override is not None:
            return self._streaming_override
        return bool(self.config.streaming_enabled)

    @property
    def stream_messages_supported(self) -> bool | None:
        return self._stream_messages_supported

    def set_streaming_enabled(self, enabled: bool) -> bool:
        self._streaming_override = bool(enabled)
        if enabled:
            # Allow re-probing stream_messages when explicitly re-enabled
            self._stream_messages_supported = None
        return self._streaming_override

    def can_stream_c2c(
        self,
        user_openid: str,
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
    ) -> bool:
        if group_openid:
            # QQ Official Bot group chats do not support /stream_messages.
            return False
        if not self.effective_streaming_enabled:
            return False
        if self._stream_messages_supported is False:
            return False
        if self.effective_markdown_mode not in ("auto", "native"):
            return False
        return bool(self._resolve_passive_msg_id(user_openid, reply_msg_id))

    def open_c2c_stream(
        self,
        user_openid: str,
        *,
        reply_msg_id: str | None = None,
        event_id: str = "",
        group_openid: str | None = None,
    ) -> C2CStreamSession | None:
        if group_openid:
            return None
        passive_id = self._resolve_passive_msg_id(user_openid, reply_msg_id)
        if not passive_id:
            return None
        return C2CStreamSession(
            self,
            user_openid,
            msg_id=passive_id,
            event_id=event_id or passive_id,
            throttle_ms=int(self.config.stream_throttle_ms or 500),
        )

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

    _MSG_SEQ_MAX_ENTRIES: int = 1024
    _MSG_SEQ_MAX_VALUE: int = 2_000_000_000

    def _load_msg_seq_store(self) -> None:
        if self._msg_seq_store_path is None or not self._msg_seq_store_path.is_file():
            return
        try:
            raw = json.loads(self._msg_seq_store_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            logger.debug("Skipping unreadable msg_seq store %s: %s", self._msg_seq_store_path, exc)
            return
        if not isinstance(raw, dict):
            return
        items = raw.get("counters") if isinstance(raw.get("counters"), dict) else raw
        if not isinstance(items, dict):
            return
        for k, v in items.items():
            mid = str(k or "").strip()
            if not mid:
                continue
            try:
                ival = int(v)
            except (TypeError, ValueError):
                continue
            if ival > 0:
                self._msg_seq_counters[mid] = min(ival, self._MSG_SEQ_MAX_VALUE)
        while len(self._msg_seq_counters) > self._MSG_SEQ_MAX_ENTRIES:
            self._msg_seq_counters.popitem(last=False)

    def _save_msg_seq_store(self) -> None:
        if self._msg_seq_store_path is None:
            return
        try:
            self._msg_seq_store_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"counters": dict(self._msg_seq_counters)}, ensure_ascii=False)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".qq_msg_seq_",
                suffix=".tmp",
                dir=str(self._msg_seq_store_path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                os.replace(tmp_name, self._msg_seq_store_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except Exception as exc:
            logger.debug("Failed to persist msg_seq store %s: %s", self._msg_seq_store_path, exc)

    def _next_msg_seq(self, msg_id: str) -> int:
        seq = self._msg_seq_counters.get(msg_id, 0) + 1
        if seq > self._MSG_SEQ_MAX_VALUE:
            seq = 1
        self._msg_seq_counters[msg_id] = seq
        self._msg_seq_counters.move_to_end(msg_id)
        while len(self._msg_seq_counters) > self._MSG_SEQ_MAX_ENTRIES:
            self._msg_seq_counters.popitem(last=False)
        self._save_msg_seq_store()
        return seq

    def _advance_msg_seq_after_dedup(self, msg_id: str) -> int:
        """Advance msg_seq monotonically past a QQ 40054005 msgseq dedup collision."""
        cur = self._msg_seq_counters.get(msg_id, 0)
        time_jump = (int(time.time() * 10) % 1_000_000) + 100
        nxt = max(cur + 1, time_jump)
        if nxt > self._MSG_SEQ_MAX_VALUE:
            nxt = cur + 1
        self._msg_seq_counters[msg_id] = nxt
        self._msg_seq_counters.move_to_end(msg_id)
        while len(self._msg_seq_counters) > self._MSG_SEQ_MAX_ENTRIES:
            self._msg_seq_counters.popitem(last=False)
        self._save_msg_seq_store()
        return nxt

    @property
    def last_sent_msg_meta(self) -> dict[str, str]:
        return dict(self._last_sent_msg_meta)

    def _record_sent_msg_meta(self, resp: Any) -> None:
        if not isinstance(resp, dict):
            return
        sent_id = str(resp.get("id") or "").strip()
        sent_idx = ""
        ext_info = resp.get("ext_info")
        if isinstance(ext_info, dict):
            sent_idx = str(ext_info.get("ref_idx") or ext_info.get("msg_idx") or "").strip()
        if not sent_idx:
            sent_idx = str(resp.get("msg_idx") or resp.get("ref_idx") or "").strip()
        if sent_id or sent_idx:
            self._last_sent_msg_meta = {"id": sent_id, "msg_idx": sent_idx}

    @staticmethod
    def _api_target_base(user_openid: str, group_openid: str | None = None) -> str:
        if group_openid:
            return f"/v2/groups/{group_openid}"
        return f"/v2/users/{user_openid}"

    def _allow_active_fallback(self, group_openid: str | None, override: bool | None) -> bool:
        if override is not None:
            return bool(override)
        if group_openid:
            return bool(self.config.group_allow_active_fallback)
        return True

    def _resolve_passive_msg_id(
        self,
        user_openid: str,
        explicit_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
    ) -> str | None:
        now = time.monotonic()
        if group_openid:
            window = max(10, int(self.config.group_passive_reply_window_seconds))
            target_key = f"group:{group_openid}"
            if explicit_msg_id:
                rec = self._last_inbound_msg.get(target_key)
                if rec is not None and rec[0] == explicit_msg_id and (now - rec[1]) > window:
                    return None
                seen_ts = self._seen_msg_ids.get(explicit_msg_id)
                if seen_ts is not None and (now - seen_ts) > window:
                    return None
                return explicit_msg_id
            rec = self._last_inbound_msg.get(target_key)
            if rec is None:
                return None
            msg_id, ts = rec
            return msg_id if (now - ts) <= window else None

        if explicit_msg_id:
            return explicit_msg_id
        rec = self._last_inbound_msg.get(user_openid)
        if rec is None:
            return None
        msg_id, ts = rec
        if (now - ts) <= max(10, int(self.config.passive_reply_window_seconds)):
            return msg_id
        return None

    @staticmethod
    def _is_msg_seq_dedup_error(exc: Exception) -> bool:
        """Detect QQ 40054005 msg_seq deduplication rejections (distinct from expired msg_id)."""
        msg = str(exc).lower()
        if "40054005" not in msg:
            return False
        if "expired" in msg or "过期" in msg:
            return False
        return any(m in msg for m in ("msgseq", "msg_seq", "去重", "duplicate"))

    @staticmethod
    def _is_passive_reply_expired_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        markers = (
            "40054005",
            "22009",
            "304023",
            "304045",
            "msg_id",
            "expired",
            "过期",
            "超时",
            "被动",
            "回复次数",
            "reply limit",
        )
        return any(m in msg for m in markers)

    @classmethod
    def _is_delivery_transport_or_permission_error(cls, exc: Exception) -> bool:
        """Errors caused by QQ send permission/quota/dedup/auth rather than Markdown rendering."""
        if cls._is_markdown_permission_error(exc):
            return False
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code if exc.response is not None else 0
            if status in (401, 403, 429):
                return True
        msg = str(exc).lower()
        markers = (
            "40034105",
            "40054005",
            "22009",
            "304023",
            "304045",
            "主动消息",
            "主动在群聊内发言",
            "回复次数",
            "reply limit",
            "msg_id expired",
            "去重",
            "msgseq",
        )
        return any(m in msg for m in markers)

    def _ensure_group_passive_ticket(
        self,
        user_openid: str,
        reply_msg_id: str | None,
        group_openid: str | None,
        allow_active_fallback: bool | None,
    ) -> str | None:
        passive_id = self._resolve_passive_msg_id(user_openid, reply_msg_id, group_openid=group_openid)
        if passive_id:
            return passive_id
        if group_openid and not self._allow_active_fallback(group_openid, allow_active_fallback):
            raise GroupPassiveReplyExpiredError(
                f"QQ 群被动回复票据已过期或缺失（group={group_openid}），且 group_allow_active_fallback=false。"
            )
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
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> dict[str, Any]:
        path = f"{self._api_target_base(user_openid, group_openid)}/messages"
        target_desc = f"group={group_openid}" if group_openid else f"openid={user_openid}"
        can_fallback = self._allow_active_fallback(group_openid, allow_active_fallback)
        passive_id = self._ensure_group_passive_ticket(user_openid, reply_msg_id, group_openid, allow_active_fallback)
        if passive_id:
            seq = self._next_msg_seq(passive_id)
            max_dedup_retries = 2
            last_passive_exc: httpx.HTTPStatusError | None = None
            for attempt in range(max_dedup_retries + 1):
                payload = dict(base_payload)
                payload["msg_id"] = passive_id
                payload["msg_seq"] = seq
                try:
                    resp = await self._post_api(path, payload)
                    self._record_sent_msg_meta(resp)
                    return resp
                except httpx.HTTPStatusError as exc:
                    last_passive_exc = exc
                    if self._is_markdown_permission_error(exc):
                        raise
                    if self._is_msg_seq_dedup_error(exc) and attempt < max_dedup_retries:
                        next_seq = self._advance_msg_seq_after_dedup(passive_id)
                        logger.warning(
                            "[qq:send stage=passive_seq_retry] QQ dedup rejected %s (msg_id=%s, prev_seq=%d -> next_seq=%d, attempt=%d/%d): %s",
                            target_desc,
                            passive_id,
                            seq,
                            next_seq,
                            attempt + 1,
                            max_dedup_retries,
                            exc,
                        )
                        seq = next_seq
                        continue
                    break

            assert last_passive_exc is not None
            exc = last_passive_exc
            if group_openid and not can_fallback:
                if self._is_passive_reply_expired_error(exc):
                    raise GroupPassiveReplyExpiredError(
                        f"QQ 群被动回复票据已失效（group={group_openid}, msg_id={passive_id}），"
                        f"且未开启主动消息回退：{exc}"
                    ) from exc
                raise exc
            if not can_fallback:
                raise exc
            logger.warning(
                "[qq:send stage=passive_failed] Passive QQ reply failed for %s (msg_id=%s, msg_seq=%d): %s; retrying as active message.",
                target_desc,
                passive_id,
                seq,
                exc,
            )
        elif not can_fallback:
            raise RuntimeError(f"QQ passive reply msg_id unavailable for openid={user_openid} and active fallback disabled.")
        # Fallback to active message (no msg_id)
        try:
            resp = await self._post_api(path, dict(base_payload))
            self._record_sent_msg_meta(resp)
            return resp
        except Exception as active_exc:
            logger.warning(
                "[qq:send stage=active_fallback_failed] Active QQ message send failed for %s: %s",
                target_desc,
                active_exc,
            )
            raise

    async def send_c2c_text(
        self,
        user_openid: str,
        text: str,
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for chunk in _split_text_chunks(text):
            res = await self._post_c2c_message(
                user_openid,
                {"content": chunk, "msg_type": 0},
                reply_msg_id=reply_msg_id,
                group_openid=group_openid,
                allow_active_fallback=allow_active_fallback,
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
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> str:
        """Send a Markdown-formatted C2C or group message using the configured rendering mode.

        Returns the actual delivery format used: ``"native"``, ``"image"``, or ``"text"``.
        """
        raw = (text or "").strip()
        if not raw:
            return "text"

        mode = (mode_override or self.effective_markdown_mode).strip().lower()
        if mode not in ("auto", "native", "image", "text"):
            mode = "auto"

        if mode == "text":
            await self.send_c2c_text(
                user_openid,
                markdown_to_clean_text(raw),
                reply_msg_id=reply_msg_id,
                group_openid=group_openid,
                allow_active_fallback=allow_active_fallback,
            )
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
                        group_openid=group_openid,
                        allow_active_fallback=allow_active_fallback,
                    )
                    return "image"
                except GroupPassiveReplyExpiredError:
                    raise
                except Exception as exc:
                    logger.warning("Markdown card image render/send failed; falling back to clean text: %s", exc)
            await self.send_c2c_text(
                user_openid,
                markdown_to_clean_text(raw),
                reply_msg_id=reply_msg_id,
                group_openid=group_openid,
                allow_active_fallback=allow_active_fallback,
            )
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
                        group_openid=group_openid,
                        allow_active_fallback=allow_active_fallback,
                    )
                self._native_markdown_supported = True
                return "native"
            except GroupPassiveReplyExpiredError:
                raise
            except httpx.HTTPStatusError as exc:
                if self._is_markdown_permission_error(exc):
                    self._native_markdown_supported = False
                    logger.info(
                        "[qq:send stage=native_markdown_unsupported] QQ native Markdown (msg_type=2) unavailable on this bot (%s); switching to automatic fallback.",
                        exc,
                    )
                elif self._is_delivery_transport_or_permission_error(exc):
                    logger.warning(
                        "[qq:send stage=native_markdown_delivery_failed] QQ delivery rejected (%s); aborting without image conversion.",
                        exc,
                    )
                    raise
                else:
                    logger.warning(
                        "[qq:send stage=native_markdown_format_fallback] QQ native Markdown send failed (%s); falling back to plain text.",
                        exc,
                    )
                    await self.send_c2c_text(
                        user_openid,
                        markdown_to_clean_text(raw),
                        reply_msg_id=reply_msg_id,
                        group_openid=group_openid,
                        allow_active_fallback=allow_active_fallback,
                    )
                    return "text"
            except Exception as exc:
                logger.warning(
                    "[qq:send stage=native_markdown_error] QQ native Markdown send error (%s); falling back to plain text.",
                    exc,
                )
                await self.send_c2c_text(
                    user_openid,
                    markdown_to_clean_text(raw),
                    reply_msg_id=reply_msg_id,
                    group_openid=group_openid,
                    allow_active_fallback=allow_active_fallback,
                )
                return "text"

        # Fallback when native msg_type=2 is known unsupported (permission denied):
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
                    group_openid=group_openid,
                    allow_active_fallback=allow_active_fallback,
                )
                return "image"
            except GroupPassiveReplyExpiredError:
                raise
            except Exception as exc:
                if self._is_delivery_transport_or_permission_error(exc):
                    logger.warning(
                        "[qq:send stage=markdown_image_delivery_failed] Fallback Markdown card delivery rejected (%s); aborting.",
                        exc,
                    )
                    raise
                logger.warning(
                    "[qq:send stage=markdown_image_fallback_failed] Fallback Markdown card send failed; falling back to clean text: %s",
                    exc,
                )

        await self.send_c2c_text(
            user_openid,
            markdown_to_clean_text(raw),
            reply_msg_id=reply_msg_id,
            group_openid=group_openid,
            allow_active_fallback=allow_active_fallback,
        )
        return "text"

    async def send_c2c_image(
        self,
        user_openid: str,
        image_bytes: bytes,
        filename: str = "screenshot.jpg",
        caption: str = "",
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> dict[str, Any]:
        # Fail fast before uploading image bytes if a group passive ticket is already known expired.
        self._ensure_group_passive_ticket(user_openid, reply_msg_id, group_openid, allow_active_fallback)
        safe_bytes, ext = _ensure_qq_image_size(image_bytes)
        safe_name = filename if "." in filename else f"{filename}.{ext}"
        b64 = base64.b64encode(safe_bytes).decode("ascii")

        upload_resp = await self._post_api(
            f"{self._api_target_base(user_openid, group_openid)}/files",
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
        return await self._post_c2c_message(
            user_openid,
            msg_payload,
            reply_msg_id=reply_msg_id,
            group_openid=group_openid,
            allow_active_fallback=allow_active_fallback,
        )

    async def send_c2c_image_file(
        self,
        user_openid: str,
        file_path: str | Path,
        caption: str = "",
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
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
            group_openid=group_openid,
            allow_active_fallback=allow_active_fallback,
        )

    @staticmethod
    def _is_retryable_upload_error(exc: Exception) -> bool:
        if isinstance(exc, httpx.TransportError):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code if exc.response is not None else 0
            if status >= 500 or status == 429:
                return True
            return any(code in str(exc) for code in QQ_RETRYABLE_UPLOAD_CODES)
        return False

    async def _post_api_with_retry(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(QQ_UPLOAD_ATTEMPTS):
            try:
                return await self._post_api(path, payload)
            except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                last_exc = exc
                if attempt + 1 >= QQ_UPLOAD_ATTEMPTS or not self._is_retryable_upload_error(exc):
                    raise
                logger.warning("QQ API %s retryable failure (attempt %d): %s", path, attempt + 1, exc)
                await asyncio.sleep(self._upload_retry_delay * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    async def _put_upload_part(self, url: str, data: bytes) -> None:
        client = self._get_http()
        for attempt in range(QQ_UPLOAD_ATTEMPTS):
            try:
                # Presigned URLs carry their own signature: never attach the bot token here.
                resp = await client.put(url, content=data, timeout=120.0)
                if resp.status_code < 400:
                    return
                err: Exception = httpx.HTTPStatusError(
                    f"分片上传失败 (HTTP {resp.status_code}): {resp.text[:200]}",
                    request=resp.request,
                    response=resp,
                )
            except httpx.TransportError as exc:
                err = exc
            if attempt + 1 >= QQ_UPLOAD_ATTEMPTS:
                raise err
            logger.warning("QQ upload part PUT failed (attempt %d): %s", attempt + 1, err)
            await asyncio.sleep(self._upload_retry_delay * (attempt + 1))

    async def _upload_c2c_rich_media(
        self,
        user_openid: str,
        data: bytes,
        file_name: str,
        file_type: int = QQ_FILE_TYPE_FILE,
        *,
        group_openid: str | None = None,
    ) -> str:
        """Upload bytes as C2C or group rich media and return the `file_info` handle (nothing is delivered yet).

        Primary path: upload_prepare -> PUT each presigned part -> upload_part_finish -> merge via /files.
        Fallback: when chunked prepare is rejected and the file is <= 5 MiB, use base64 `file_data` on /files.
        """
        base = self._api_target_base(user_openid, group_openid)
        try:
            prepared = await self._post_api_with_retry(
                f"{base}/upload_prepare",
                {
                    "file_type": file_type,
                    "file_size": str(len(data)),
                    "file_name": file_name,
                    "md5": hashlib.md5(data).hexdigest(),
                    "sha1": hashlib.sha1(data).hexdigest(),
                    "md5_10m": hashlib.md5(data[:QQ_MD5_10M_BYTES]).hexdigest(),
                },
            )
        except httpx.HTTPStatusError as exc:
            if len(data) > QQ_DIRECT_UPLOAD_MAX_BYTES:
                raise
            logger.warning("QQ upload_prepare unavailable (%s); falling back to direct base64 /files upload.", exc)
            direct = await self._post_api_with_retry(
                f"{base}/files",
                {
                    "file_type": file_type,
                    "file_data": base64.b64encode(data).decode("ascii"),
                    "file_name": file_name,
                    "srv_send_msg": False,
                },
            )
            direct_info = direct.get("file_info")
            if not direct_info:
                raise RuntimeError(f"QQ /files 直传成功但未返回 file_info: {direct}") from None
            return str(direct_info)

        upload_id = str(prepared.get("upload_id") or "").strip()
        block_size = _as_int(prepared.get("block_size"))
        raw_parts = prepared.get("parts") if isinstance(prepared.get("parts"), list) else []
        parts = [p for p in raw_parts if isinstance(p, dict)]
        if not upload_id or block_size <= 0 or not parts:
            raise RuntimeError(f"QQ upload_prepare 未返回 upload_id / block_size / parts: {prepared}")

        offset = 0
        for part in sorted(parts, key=lambda p: _as_int(p.get("index"))):
            url = str(part.get("url") or part.get("presigned_url") or "").strip()
            length = _as_int(part.get("block_size")) or block_size
            chunk = data[offset : offset + length]
            offset += length
            if not url or not chunk:
                raise RuntimeError("QQ upload_prepare 返回的分片缺少上传地址或与文件大小不匹配。")
            await self._put_upload_part(url, chunk)
            await self._post_api_with_retry(
                f"{base}/upload_part_finish",
                {
                    "upload_id": upload_id,
                    "part_index": _as_int(part.get("index")),
                    "block_size": len(chunk),
                    "md5": hashlib.md5(chunk).hexdigest(),
                },
            )
        if offset < len(data):
            raise RuntimeError(f"QQ upload_prepare 分片仅覆盖 {offset}/{len(data)} 字节，已中止。")

        merged = await self._post_api_with_retry(
            f"{base}/files",
            {
                "upload_id": upload_id,
                "file_type": file_type,
                "file_name": file_name,
                "srv_send_msg": False,
            },
        )
        file_info = merged.get("file_info")
        if not file_info:
            raise RuntimeError(f"QQ /files 合并成功但未返回 file_info: {merged}")
        return str(file_info)

    async def send_c2c_file(
        self,
        user_openid: str,
        data: bytes,
        filename: str,
        caption: str = "",
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> dict[str, Any]:
        """Send arbitrary file bytes (PDF / Markdown / zip ...) to a C2C or group chat as a downloadable QQ file card."""
        if not data:
            raise ValueError("文件内容为空，无法发送。")
        self._ensure_group_passive_ticket(user_openid, reply_msg_id, group_openid, allow_active_fallback)
        safe_name = (filename or "").strip() or "file.bin"
        file_info = await self._upload_c2c_rich_media(
            user_openid,
            data,
            safe_name,
            QQ_FILE_TYPE_FILE,
            group_openid=group_openid,
        )
        result = await self._post_c2c_message(
            user_openid,
            {"msg_type": 7, "media": {"file_info": file_info}},
            reply_msg_id=reply_msg_id,
            group_openid=group_openid,
            allow_active_fallback=allow_active_fallback,
        )
        if caption.strip():
            try:
                await self.send_c2c_text(
                    user_openid,
                    caption.strip(),
                    reply_msg_id=reply_msg_id,
                    group_openid=group_openid,
                    allow_active_fallback=allow_active_fallback,
                )
            except Exception as exc:
                target_desc = f"group={group_openid}" if group_openid else f"openid={user_openid}"
                logger.warning("File sent but caption delivery failed for %s: %s", target_desc, exc)
        return result

    async def send_c2c_local_file(
        self,
        user_openid: str,
        file_path: str | Path,
        filename: str = "",
        caption: str = "",
        reply_msg_id: str | None = None,
        *,
        group_openid: str | None = None,
        allow_active_fallback: bool | None = None,
    ) -> dict[str, Any]:
        p = Path(file_path)
        if not p.is_file():
            raise FileNotFoundError(f"File not found: {p}")
        return await self.send_c2c_file(
            user_openid=user_openid,
            data=p.read_bytes(),
            filename=(filename or "").strip() or p.name,
            caption=caption,
            reply_msg_id=reply_msg_id,
            group_openid=group_openid,
            allow_active_fallback=allow_active_fallback,
        )

    def _effective_allowed_file_extensions(self) -> frozenset[str]:
        custom = getattr(self.config, "inbound_allowed_extensions", None) or []
        if not custom:
            return DEFAULT_ALLOWED_FILE_EXTENSIONS
        normalized: set[str] = set()
        for raw in custom:
            ext = str(raw or "").strip().lower()
            if not ext:
                continue
            if not ext.startswith("."):
                ext = "." + ext
            if _VALID_EXT_RE.match(ext):
                normalized.add(ext)
        return frozenset(normalized) if normalized else DEFAULT_ALLOWED_FILE_EXTENSIONS

    def _effective_inbound_max_bytes(self) -> int:
        raw = getattr(self.config, "inbound_max_file_bytes", None)
        try:
            val = int(raw) if raw else DEFAULT_INBOUND_MAX_FILE_BYTES
        except (TypeError, ValueError):
            val = DEFAULT_INBOUND_MAX_FILE_BYTES
        return max(1024, val)

    async def _download_inbound_attachments(
        self,
        attachments: list[dict[str, Any]],
    ) -> tuple[list[InboundAttachment], list[str]]:
        if not attachments:
            return [], []
        save_dir = Path(self.config.inbound_media_dir)
        save_dir.mkdir(parents=True, exist_ok=True)
        save_dir_resolved = save_dir.resolve()
        client = self._get_http()
        allowed_file_exts = self._effective_allowed_file_extensions()
        max_bytes = self._effective_inbound_max_bytes()

        saved: list[InboundAttachment] = []
        skipped: list[str] = []

        for att in attachments:
            if not isinstance(att, dict):
                continue
            url = str(att.get("url") or "").strip()
            if not url:
                continue
            if url.startswith("//"):
                url = "https:" + url
            parsed_url = urlsplit(url)
            if parsed_url.scheme.lower() not in ("http", "https"):
                logger.warning("Skipping QQ inbound attachment with unsupported URL scheme: %s", parsed_url.scheme)
                continue

            raw_name = str(att.get("filename") or "").strip()
            if not raw_name:
                url_leaf = unquote(Path(parsed_url.path).name)
                if "." in url_leaf:
                    raw_name = url_leaf

            stem, ext = sanitize_inbound_filename(raw_name, fallback_stem="")
            ctype = normalize_content_type(str(att.get("content_type") or ""))
            display_label = f"{stem}{ext}" if stem else (f"attachment{ext}" if ext else "未命名附件")

            declared_size = 0
            try:
                declared_size = int(att.get("size") or 0)
            except (TypeError, ValueError):
                declared_size = 0
            if declared_size > max_bytes:
                reason = f"{display_label}（大小 {format_file_size(declared_size)} 超过上限 {format_file_size(max_bytes)}）"
                logger.warning("Skipped oversized QQ inbound attachment: %s", reason)
                skipped.append(reason)
                continue

            kind, resolved_ext = classify_inbound_attachment(ext, ctype, allowed_file_exts)
            if kind is None and (ext or ctype not in _GENERIC_CONTENT_TYPES):
                type_desc = ext or ctype
                reason = f"{display_label}（不支持的文件类型 {type_desc}）"
                logger.info("Skipped unsupported QQ inbound attachment: %s", reason)
                skipped.append(reason)
                continue

            try:
                async with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    clen_hdr = resp.headers.get("content-length")
                    if clen_hdr:
                        try:
                            clen_val = int(clen_hdr)
                        except ValueError:
                            clen_val = 0
                        if clen_val > max_bytes:
                            reason = f"{display_label}（大小 {format_file_size(clen_val)} 超过上限 {format_file_size(max_bytes)}）"
                            logger.warning("Skipped oversized QQ inbound attachment via Content-Length: %s", reason)
                            skipped.append(reason)
                            continue

                    resp_ctype = normalize_content_type(resp.headers.get("content-type") or "")
                    cd_ext_applied = False
                    if not stem or not ext:
                        cd_name = extract_content_disposition_filename(resp.headers.get("content-disposition") or "")
                        if cd_name:
                            cd_stem, cd_ext = sanitize_inbound_filename(cd_name, fallback_stem="")
                            if not stem and cd_stem:
                                stem = cd_stem
                            if not ext and cd_ext:
                                ext = cd_ext
                                cd_ext_applied = True
                            display_label = f"{stem}{ext}" if stem else (f"attachment{ext}" if ext else display_label)

                    if kind is None or cd_ext_applied:
                        kind, resolved_ext = classify_inbound_attachment(ext, resp_ctype or ctype, allowed_file_exts)
                        if kind is None:
                            type_desc = ext or resp_ctype or ctype or "未知"
                            reason = f"{display_label}（不支持的文件类型 {type_desc}）"
                            logger.info("Skipped unsupported QQ inbound attachment after response headers: %s", reason)
                            skipped.append(reason)
                            continue

                    buf = bytearray()
                    oversized = False
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            oversized = True
                            break
                    if oversized:
                        reason = f"{display_label}（大小超过上限 {format_file_size(max_bytes)}）"
                        logger.warning("Aborted oversized QQ inbound attachment stream: %s", reason)
                        skipped.append(reason)
                        continue

                raw_bytes = bytes(buf)
                effective_ctype = ctype if ctype not in _GENERIC_CONTENT_TYPES else (resp_ctype or ctype)
                if kind == "image":
                    magic = detect_image_magic(raw_bytes[:16])
                    if magic is not None:
                        magic_ext, magic_ctype = magic
                        equiv_jpg = {magic_ext, resolved_ext} <= {".jpg", ".jpeg"}
                        if magic_ext != resolved_ext and not equiv_jpg:
                            logger.info(
                                "Corrected QQ inbound image format by magic bytes: %s -> %s (%s)",
                                resolved_ext or "unknown",
                                magic_ext,
                                display_label,
                            )
                            resolved_ext = magic_ext
                            effective_ctype = magic_ctype

                safe_stem = stem or ("image" if kind == "image" else "file")
                display_filename = f"{safe_stem}{resolved_ext}"

                # Same-directory SHA-256 content dedup (refreshes mtime on hit to avoid premature expiry)
                sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
                short_hash = sha256_hex[:12]
                out_path: Path | None = None
                try:
                    existing_candidates = sorted(
                        save_dir_resolved.glob(f"*_{short_hash}*{resolved_ext}"),
                        key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
                        reverse=True,
                    )
                    if not existing_candidates:
                        # Fallback scan for pre-existing files with matching ext & exact size (capped)
                        checked = 0
                        for cand in save_dir_resolved.iterdir():
                            if checked >= 200:
                                break
                            if cand.is_symlink() or not cand.is_file():
                                continue
                            if cand.suffix.lower() != resolved_ext:
                                continue
                            checked += 1
                            if cand.stat().st_size == len(raw_bytes):
                                existing_candidates.append(cand)
                    for cand in existing_candidates:
                        if cand.is_symlink() or not cand.is_file():
                            continue
                        if cand.stat().st_size != len(raw_bytes):
                            continue
                        if hashlib.sha256(cand.read_bytes()).hexdigest() == sha256_hex:
                            os.utime(cand, None)
                            out_path = cand.resolve()
                            logger.debug("Reused deduplicated QQ inbound attachment: %s", out_path.name)
                            break
                except OSError as exc:
                    logger.debug("Inbound attachment dedup scan skipped: %s", exc)
                    out_path = None

                if out_path is None:
                    ts_tag = f"qq_{time.strftime('%Y%m%d_%H%M%S')}_{short_hash}"
                    disk_name = f"{ts_tag}_{safe_stem}{resolved_ext}" if stem else f"{ts_tag}{resolved_ext}"
                    out_path = (save_dir_resolved / disk_name).resolve()
                    # Defense-in-depth: guarantee final write stays strictly inside inbound_media_dir
                    out_path.relative_to(save_dir_resolved)
                    out_path.write_bytes(raw_bytes)

                saved.append(
                    InboundAttachment(
                        path=str(out_path),
                        kind=kind,
                        filename=display_filename,
                        content_type=effective_ctype,
                        size_bytes=len(raw_bytes),
                    )
                )
            except Exception as exc:
                logger.warning("Failed to download QQ inbound attachment %s (%s): %s", display_label, url, exc)
                skipped.append(f"{display_label}（下载失败）")
        return saved, skipped

    def _is_duplicate_msg(self, msg_id: str) -> bool:
        if not msg_id:
            return False
        if msg_id in self._seen_msg_ids:
            return True
        self._seen_msg_ids[msg_id] = time.monotonic()
        while len(self._seen_msg_ids) > 512:
            self._seen_msg_ids.popitem(last=False)
        return False

    def _message_mentions_me(self, raw_text: str, mentions: list[dict[str, Any]]) -> bool:
        bot_id = self._bot_user_id
        if bot_id and (f"<@!{bot_id}>" in raw_text or f"<@{bot_id}>" in raw_text):
            return True
        for item in mentions:
            # QQ `GROUP_MESSAGE_CREATE` populates `id`/`member_openid` with a per-app hashed openid
            # rather than READY's numeric `user.id`, and provides an explicit boolean `is_you`.
            if "is_you" in item:
                if _is_truthy_bot_flag(item.get("is_you")):
                    return True
                continue
            if bot_id:
                for key in ("id", "member_openid", "user_openid"):
                    val = str(item.get(key) or "").strip()
                    if val and val == bot_id:
                        return True
        return False

    async def _handle_dispatch(self, event_type: str, data: dict[str, Any], event_id: str = "") -> None:
        if event_type == "READY":
            self._session_id = str(data.get("session_id") or "") or None
            user_obj = data.get("user") if isinstance(data.get("user"), dict) else {}
            self._bot_user_id = str(user_obj.get("id") or "").strip()
            self._bot_username = str(user_obj.get("username") or "").strip()
            bot_name = self._bot_username or self.config.app_id
            logger.info(
                "QQ Official Bot READY as '%s' (id=%s, session_id=%s).",
                bot_name,
                self._bot_user_id or "-",
                self._session_id,
            )
            if self.on_ready is not None:
                async def _run_on_ready() -> None:
                    try:
                        assert self.on_ready is not None
                        await self.on_ready()
                    except Exception as exc:
                        logger.warning("QQ Official Bot on_ready callback failed: %s", exc)

                asyncio.create_task(_run_on_ready(), name="qq:on_ready")
            return
        if event_type == "RESUMED":
            logger.info("QQ Official Bot session RESUMED.")
            return
        if event_type in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
            await self._handle_group_dispatch(event_type, data, event_id=event_id)
            return
        if event_type != "C2C_MESSAGE_CREATE":
            logger.debug("Ignoring non-C2C/group QQ event: %s", event_type)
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
            logger.info("QQ C2C sender openid=%s (add this to qq_official.allowed_openids to authorize)", user_openid)

        if not self.config.allowed_openids:
            logger.warning(
                "Blocked QQ C2C openid=%s because qq_official.allowed_openids is empty (fail-closed).",
                user_openid,
            )
            if user_openid not in self._unconfigured_notified_openids:
                self._unconfigured_notified_openids.add(user_openid)
                notice = (
                    "⛔ 当前尚未配置授权白名单（qq_official.allowed_openids），为保护宿主机安全已拒绝本次访问。\n"
                    f"如你是宿主机管理员，请将以下 openid 加入 config.yaml 后重启：\n{user_openid}"
                )

                async def _send_unconfigured_notice() -> None:
                    try:
                        await self.send_c2c_text(user_openid, notice, reply_msg_id=msg_id or None)
                    except Exception as exc:
                        logger.debug("Failed to send unconfigured allowlist notice to %s: %s", user_openid, exc)

                asyncio.create_task(_send_unconfigured_notice(), name=f"qq:c2c_deny:{user_openid[:8]}")
            return

        if user_openid not in self.config.allowed_openids:
            logger.warning("Blocked unauthorized QQ C2C openid=%s", user_openid)
            return

        if msg_id:
            self._last_inbound_msg[user_openid] = (msg_id, time.monotonic())

        raw_text = str(data.get("content") or "")
        text = raw_text.strip()
        raw_atts = [a for a in (data.get("attachments") or []) if isinstance(a, dict)]
        downloaded_atts, skipped_atts = await self._download_inbound_attachments(raw_atts)
        qmeta = _extract_qq_quote_meta(data)

        msg = OfficialQQMessage(
            msg_id=msg_id,
            user_openid=user_openid,
            text=text,
            event_id=event_id or msg_id,
            chat_type="c2c",
            sender_name=str(author.get("username") or author.get("nickname") or author.get("nick") or "").strip(),
            timestamp=str(data.get("timestamp") or "").strip(),
            raw_text=raw_text,
            msg_idx=qmeta["msg_idx"],
            ref_msg_id=qmeta["ref_msg_id"],
            ref_msg_idx=qmeta["ref_msg_idx"],
            ref_content=qmeta["ref_content"],
            ref_author=qmeta["ref_author"],
            attachment_paths=[a.path for a in downloaded_atts],
            attachments=downloaded_atts,
            skipped_attachments=skipped_atts,
            raw_attachments=raw_atts,
        )
        asyncio.create_task(self._dispatch_user_message(msg), name=f"qq:c2c:{msg_id[:8]}")

    async def _handle_group_dispatch(self, event_type: str, data: dict[str, Any], event_id: str = "") -> None:
        if not self.config.group_enabled:
            logger.debug("Ignoring %s because qq_official.group_enabled is false.", event_type)
            return

        author = data.get("author") if isinstance(data.get("author"), dict) else {}
        if _is_truthy_bot_flag(author.get("bot")):
            logger.debug("Ignoring bot-authored group event %s.", event_type)
            return

        group_openid = str(data.get("group_openid") or "").strip()
        member_openid = str(author.get("member_openid") or author.get("id") or "").strip()
        if not group_openid or not member_openid:
            logger.warning("Received %s without group_openid or member_openid: %s", event_type, data)
            return

        if group_openid not in self._logged_groups:
            self._logged_groups.add(group_openid)
            logger.info(
                "QQ GROUP seen group_openid=%s (event=%s; add to qq_official.allowed_group_openids if restricting)",
                group_openid,
                event_type,
            )
        if member_openid not in self._logged_openids:
            self._logged_openids.add(member_openid)
            logger.info(
                "QQ GROUP sender member_openid=%s (group=%s; add to allowed_group_member_openids / allowed_group_admin_openids)",
                member_openid,
                group_openid,
            )

        if not self.config.allowed_group_openids:
            logger.warning(
                "Blocked QQ group_openid=%s because qq_official.allowed_group_openids is empty (fail-closed).",
                group_openid,
            )
            return
        if group_openid not in self.config.allowed_group_openids:
            logger.warning("Blocked unauthorized QQ group_openid=%s", group_openid)
            return
        if self.config.allowed_group_member_openids and member_openid not in self.config.allowed_group_member_openids:
            logger.warning("Blocked unauthorized QQ group member_openid=%s in group=%s", member_openid, group_openid)
            return

        raw_text = str(data.get("content") or "")
        mentions = [m for m in (data.get("mentions") or []) if isinstance(m, dict)]
        if data.get("mention_everyone") and not any(
            str(m.get("scope") or "").strip().lower() == "all"
            or str(m.get("id") or "").strip().lower() in ("all", "everyone")
            or bool(m.get("mention_everyone"))
            for m in mentions
        ):
            mentions.append({"scope": "all", "mention_everyone": True})
        is_mention_me = event_type == "GROUP_AT_MESSAGE_CREATE" or self._message_mentions_me(raw_text, mentions)

        # Check mention gate before recording msg_id so a subsequent GROUP_AT_MESSAGE_CREATE
        # with the same msg_id is still accepted if GROUP_MESSAGE_CREATE arrived first without mention metadata.
        if self.config.group_require_mention and not is_mention_me:
            logger.debug("Ignoring unmentioned group message in group=%s (group_require_mention=true).", group_openid)
            return

        msg_id = str(data.get("id") or "").strip()
        if self._is_duplicate_msg(msg_id):
            logger.debug("Skipping duplicate group msg_id=%s (event=%s)", msg_id, event_type)
            return

        if msg_id:
            self._last_inbound_msg[f"group:{group_openid}"] = (msg_id, time.monotonic())

        text = _strip_qq_mention_tags(raw_text)
        raw_atts = [a for a in (data.get("attachments") or []) if isinstance(a, dict)]
        downloaded_atts, skipped_atts = await self._download_inbound_attachments(raw_atts)
        qmeta = _extract_qq_quote_meta(data)

        msg = OfficialQQMessage(
            msg_id=msg_id,
            user_openid=member_openid,
            text=text,
            event_id=event_id or msg_id,
            chat_type="group",
            group_openid=group_openid,
            is_mention_me=is_mention_me,
            mentions=mentions,
            sender_name=str(author.get("member_nickname") or author.get("username") or "").strip(),
            sender_role=str(author.get("member_role") or "").strip(),
            timestamp=str(data.get("timestamp") or "").strip(),
            raw_text=raw_text,
            msg_idx=qmeta["msg_idx"],
            ref_msg_id=qmeta["ref_msg_id"],
            ref_msg_idx=qmeta["ref_msg_idx"],
            ref_content=qmeta["ref_content"],
            ref_author=qmeta["ref_author"],
            attachment_paths=[a.path for a in downloaded_atts],
            attachments=downloaded_atts,
            skipped_attachments=skipped_atts,
            raw_attachments=raw_atts,
        )
        asyncio.create_task(self._dispatch_user_message(msg), name=f"qq:group:{msg_id[:8]}")

    async def _dispatch_user_message(self, msg: OfficialQQMessage) -> None:
        try:
            await self.on_message(msg)
        except Exception:
            logger.exception("Unhandled error while handling QQ %s message %s", msg.chat_type.upper(), msg.msg_id)

    async def _run_single_ws_session(self, gateway_url: str) -> None:
        connect_kwargs: dict[str, Any] = {"ping_interval": None}
        if _is_loopback_url(gateway_url):
            sig = inspect.signature(websockets.connect)
            if "proxy" in sig.parameters:
                connect_kwargs["proxy"] = None

        heartbeat_task: asyncio.Task[None] | None = None
        hb_state: dict[str, Any] = {
            "awaiting_ack": False,
            "missed_acks": 0,
            "last_sent": 0.0,
            "last_rx": time.monotonic(),
        }
        async with websockets.connect(gateway_url, **connect_kwargs) as ws:
            self._active_ws = ws
            try:
                async for raw in ws:
                    if self._stop_event.is_set():
                        break
                    hb_state["last_rx"] = time.monotonic()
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
                        interval_s = max(self._min_heartbeat_interval_s, interval_ms / 1000.0)
                        if heartbeat_task is not None and not heartbeat_task.done():
                            heartbeat_task.cancel()

                        async def _heartbeat_loop() -> None:
                            while not self._stop_event.is_set():
                                await asyncio.sleep(interval_s)
                                if self._stop_event.is_set():
                                    break
                                if hb_state["awaiting_ack"] and hb_state["last_rx"] < hb_state["last_sent"]:
                                    hb_state["missed_acks"] += 1
                                    if hb_state["missed_acks"] >= 2:
                                        logger.warning(
                                            "QQ Gateway missed %d heartbeat ACKs; forcing WebSocket reconnect.",
                                            hb_state["missed_acks"],
                                        )
                                        try:
                                            await ws.close()
                                        except Exception:
                                            pass
                                        break
                                try:
                                    await asyncio.wait_for(
                                        ws.send(json.dumps({"op": OP_HEARTBEAT, "d": self._last_seq})),
                                        timeout=10.0,
                                    )
                                except Exception as exc:
                                    logger.warning("QQ Gateway heartbeat send failed (%s); closing WebSocket.", exc)
                                    try:
                                        await ws.close()
                                    except Exception:
                                        pass
                                    break
                                hb_state["awaiting_ack"] = True
                                hb_state["last_sent"] = time.monotonic()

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
                                                "$browser": "mochipaw",
                                                "$device": "mochipaw",
                                            },
                                        },
                                    }
                                )
                            )
                    elif op == OP_DISPATCH:
                        event_type = str(frame.get("t") or "")
                        event_id = str(frame.get("id") or "")
                        data = frame.get("d") or {}
                        if isinstance(data, dict):
                            await self._handle_dispatch(event_type, data, event_id=event_id)
                    elif op == OP_RECONNECT:
                        logger.info("QQ Gateway requested RECONNECT (op=7).")
                        break
                    elif op == OP_INVALID_SESSION:
                        logger.warning("QQ Gateway sent INVALID_SESSION (op=9); resetting session_id.")
                        self._session_id = None
                        self._last_seq = None
                        break
                    elif op == OP_HEARTBEAT_ACK:
                        hb_state["awaiting_ack"] = False
                        hb_state["missed_acks"] = 0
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
