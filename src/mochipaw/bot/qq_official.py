from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import io
import json
import logging
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit

import httpx
import websockets
from PIL import Image

from mochipaw.bot.qq_markdown import (
    has_rich_markdown,
    markdown_to_clean_text,
    render_markdown_card_png,
    sanitize_for_qq_markdown,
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

# Official QQ C2C Stream Message constants (per @tencent-connect/qqbot-nodejs)
STREAM_INPUT_MODE_REPLACE = "replace"
STREAM_INPUT_STATE_GENERATING = 1
STREAM_INPUT_STATE_DONE = 10
STREAM_CONTENT_TYPE_MARKDOWN = "markdown"
MIN_STREAM_THROTTLE_MS = 300
MAX_STREAM_FLUSH_RETRIES = 3

# Inbound attachment download allowlist & safety bounds
DEFAULT_INBOUND_MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB

# Outbound rich-media file sending (QQ OpenAPI v2 file_type=4)
QQ_FILE_TYPE_FILE = 4
DEFAULT_OUTBOUND_MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MB
QQ_DIRECT_UPLOAD_MAX_BYTES = 5 * 1024 * 1024  # base64 file_data path limit
QQ_MD5_10M_BYTES = 10002432  # `md5_10m` covers only the first 10002432 bytes
QQ_UPLOAD_ATTEMPTS = 3
QQ_RETRYABLE_UPLOAD_CODES: tuple[str, ...] = ("40093001", "850027")
_SENSITIVE_DIR_NAMES: frozenset[str] = frozenset({".ssh", ".git", ".gnupg", ".aws", ".azure", ".kube"})
_SENSITIVE_FILE_NAMES: frozenset[str] = frozenset({
    "config.yaml",
    "config.yml",
    "acp_sessions.json",
    "agy_sessions.json",
    "known_hosts",
    "authorized_keys",
    "administrators_authorized_keys",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
})
_SENSITIVE_SUFFIXES: frozenset[str] = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx", ".ppk", ".keystore", ".jks"})
_SENSITIVE_NAME_PREFIXES: tuple[str, ...] = (".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
_SENSITIVE_NAME_KEYWORDS: tuple[str, ...] = ("credential", "secret", "private_key", "privatekey")

IMAGE_EXTENSIONS: frozenset[str] = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
})
DEFAULT_ALLOWED_FILE_EXTENSIONS: frozenset[str] = frozenset({
    ".json",
    ".jsonc",
    ".txt",
    ".md",
    ".markdown",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".csv",
    ".tsv",
    ".log",
    ".xml",
    ".pdf",
    ".zip",
})
IMAGE_MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}
FILE_MIME_TO_EXT: dict[str, str] = {
    "application/json": ".json",
    "text/json": ".json",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/x-markdown": ".md",
    "application/yaml": ".yaml",
    "application/x-yaml": ".yaml",
    "text/yaml": ".yaml",
    "text/x-yaml": ".yaml",
    "application/toml": ".toml",
    "text/toml": ".toml",
    "text/csv": ".csv",
    "text/tab-separated-values": ".tsv",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
}
_GENERIC_CONTENT_TYPES: frozenset[str] = frozenset({
    "",
    "file",
    "application/octet-stream",
    "binary/octet-stream",
})
_WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')
_VALID_EXT_RE = re.compile(r"^\.[a-z0-9]{1,12}$")


def normalize_content_type(raw_ctype: str) -> str:
    return (raw_ctype or "").split(";", 1)[0].strip().lower()


def format_file_size(size_bytes: int) -> str:
    size = max(0, int(size_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


def extract_content_disposition_filename(header_value: str) -> str:
    """Extract filename from HTTP Content-Disposition (supports RFC 5987 filename* and filename)."""
    raw = (header_value or "").strip()
    if not raw:
        return ""
    m_star = re.search(r"filename\*\s*=\s*(?:utf-8|UTF-8)''([^;\r\n]+)", raw)
    if m_star:
        return unquote(m_star.group(1).strip().strip('"'))
    m_quoted = re.search(r'filename\s*=\s*"([^"]+)"', raw, flags=re.IGNORECASE)
    if m_quoted:
        return m_quoted.group(1).strip()
    m_bare = re.search(r"filename\s*=\s*([^;\r\n]+)", raw, flags=re.IGNORECASE)
    if m_bare:
        return m_bare.group(1).strip().strip("'\"")
    return ""


def sanitize_inbound_filename(raw_name: str, *, fallback_stem: str = "") -> tuple[str, str]:
    """Sanitize an untrusted inbound filename against path traversal and Windows reserved chars/names.

    Returns `(safe_stem, normalized_ext)` where `normalized_ext` is lowercased with leading dot or `""`.
    """
    text = (raw_name or "").replace("\x00", "").strip()
    if not text:
        return fallback_stem, ""

    # Strip any POSIX/Windows directory prefixes; reject pure "." / ".." traversal tokens.
    parts = [seg for seg in re.split(r"[/\\]+", text) if seg]
    leaf = parts[-1].strip() if parts else ""
    if not leaf or leaf in (".", ".."):
        return fallback_stem, ""

    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", leaf).strip()
    # Avoid dotfiles like ".env" being misinterpreted as an extension-only name
    cleaned = cleaned.lstrip(".")
    if not cleaned:
        return fallback_stem, ""

    p = Path(cleaned)
    raw_ext = p.suffix.lower()
    if raw_ext and _VALID_EXT_RE.match(raw_ext):
        stem = p.stem
        ext = raw_ext
    else:
        stem = cleaned
        ext = ""

    stem = re.sub(r"\s+", " ", stem).strip(" .")
    stem = re.sub(r"_+", "_", stem).strip("_ .")
    if len(stem) > 80:
        stem = stem[:80].rstrip(" ._")
    if not stem:
        stem = fallback_stem
    if stem and stem.upper() in _WINDOWS_RESERVED_STEMS:
        stem = f"_{stem}"
    return stem, ext


def classify_inbound_attachment(
    ext: str,
    content_type: str,
    allowed_file_exts: frozenset[str] = DEFAULT_ALLOWED_FILE_EXTENSIONS,
) -> tuple[str | None, str]:
    """Classify an inbound attachment as `('image', ext)`, `('file', ext)`, or `(None, ext)`.

    When an explicit file extension is present, it is always checked against the allowlists so
    disallowed executables/binaries cannot bypass validation via spoofed MIME types.
    """
    ctype = normalize_content_type(content_type)
    norm_ext = ext.lower() if ext else ""

    if norm_ext:
        if norm_ext in IMAGE_EXTENSIONS:
            return "image", norm_ext
        if norm_ext in allowed_file_exts:
            return "file", norm_ext
        return None, norm_ext

    if ctype in IMAGE_MIME_TO_EXT:
        return "image", IMAGE_MIME_TO_EXT[ctype]
    if ctype.startswith("image/"):
        return "image", ".jpg"
    if ctype in FILE_MIME_TO_EXT:
        inferred = FILE_MIME_TO_EXT[ctype]
        if inferred in allowed_file_exts:
            return "file", inferred
    return None, ""


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


class OutboundFileError(ValueError):
    """Raised when a local file is not allowed to be sent to QQ (missing, oversized, sensitive, or outside roots)."""


def is_sensitive_outbound_path(path: Path) -> bool:
    """Return True for credentials, private keys, env files and other secrets that must never leave the host."""
    name = path.name.lower()
    if any(part.lower() in _SENSITIVE_DIR_NAMES for part in path.parts[:-1]):
        return True
    if name in _SENSITIVE_FILE_NAMES:
        return True
    if path.suffix.lower() in _SENSITIVE_SUFFIXES:
        return True
    if any(name.startswith(prefix) for prefix in _SENSITIVE_NAME_PREFIXES):
        return True
    return any(kw in name for kw in _SENSITIVE_NAME_KEYWORDS)


def resolve_outbound_file(
    file_path: str | Path,
    allowed_roots: list[Path] | list[str],
    max_bytes: int = DEFAULT_OUTBOUND_MAX_FILE_BYTES,
) -> Path:
    """Validate a local file for outbound QQ sending and return its resolved absolute path.

    Enforces: existence, regular file, allowed root directories (after resolving symlinks / `..`),
    sensitive-file blocklist, and non-empty size within `max_bytes`.
    """
    raw = str(file_path or "").strip().strip('"')
    if not raw:
        raise OutboundFileError("未提供要发送的文件路径。")
    try:
        resolved = Path(raw).expanduser().resolve(strict=True)
    except (FileNotFoundError, OSError):
        raise OutboundFileError(f"文件不存在: {raw}") from None
    if not resolved.is_file():
        raise OutboundFileError(f"不是普通文件，无法发送: {resolved}")

    if is_sensitive_outbound_path(resolved):
        raise OutboundFileError(f"出于安全保护，禁止发送敏感文件（凭据/密钥/配置）: {resolved.name}")

    roots: list[Path] = []
    for r in allowed_roots or []:
        r_text = str(r or "").strip()
        if not r_text:
            continue
        try:
            roots.append(Path(r_text).expanduser().resolve())
        except OSError:
            continue
    if not roots:
        raise OutboundFileError("未配置允许外发文件的目录（qq_official.outbound_allowed_roots）。")
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        roots_str = "; ".join(str(r) for r in roots)
        raise OutboundFileError(f"文件不在允许外发的目录内（{roots_str}），已拦截: {resolved}")

    size = resolved.stat().st_size
    if size <= 0:
        raise OutboundFileError(f"文件为空，无法发送: {resolved.name}")
    limit = max(1024, int(max_bytes or DEFAULT_OUTBOUND_MAX_FILE_BYTES))
    if size > limit:
        raise OutboundFileError(
            f"文件过大（{format_file_size(size)}，上限 {format_file_size(limit)}），已拦截: {resolved.name}"
        )
    return resolved


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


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
class InboundAttachment:
    path: str
    kind: str  # "image" | "file"
    filename: str
    content_type: str = ""
    size_bytes: int = 0


@dataclass
class OfficialQQMessage:
    msg_id: str
    user_openid: str
    text: str
    event_id: str = ""
    chat_type: str = "c2c"  # "c2c" or "group"
    group_openid: str | None = None
    attachment_paths: list[str] = field(default_factory=list)
    attachments: list[InboundAttachment] = field(default_factory=list)
    skipped_attachments: list[str] = field(default_factory=list)
    raw_attachments: list[dict[str, Any]] = field(default_factory=list)
    received_at: float = field(default_factory=time.monotonic)


OfficialMessageHandler = Callable[[OfficialQQMessage], Awaitable[None]]


def _longest_common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


class C2CStreamSession:
    """QQ Open Platform native C2C streaming session (`POST /v2/users/{openid}/stream_messages`).

    Mirrors `@tencent-connect/qqbot-nodejs` `StreamSession` + `StreamingController`:
    - Uses `input_mode="replace"` + `content_type="markdown"` for live in-place typewriter Markdown.
    - Keeps a single `msg_seq` across all frames of one stream while monotonically incrementing `index` (0, 1, 2...).
    - Preserves already-sent prefix on replace frames as required by QQ's protocol.
    - Throttles intermediate updates (default 500ms, min 300ms) and retries rate-limits (429 / 50002).
    - Sends a terminal `input_state=10` (DONE) frame on `complete()`.
    """

    def __init__(
        self,
        client: QQOfficialBotClient,
        user_openid: str,
        *,
        msg_id: str,
        event_id: str = "",
        throttle_ms: int = 500,
    ) -> None:
        self.client = client
        self.user_openid = user_openid
        self.msg_id = msg_id
        self.event_id = event_id or msg_id
        self.throttle_s = max(MIN_STREAM_THROTTLE_MS, int(throttle_ms)) / 1000.0

        self.stream_msg_id: str = ""
        self.msg_seq: int | None = None
        self.index: int = 0
        self.sent_chunk_count: int = 0
        self.last_sent_text: str = ""
        self.pending_text: str = ""
        self.failed: bool = False
        self.completed: bool = False

        self._last_flush_at: float = 0.0
        self._flush_lock = asyncio.Lock()
        self._timer_task: asyncio.Task[None] | None = None

    @property
    def has_sent_chunks(self) -> bool:
        return self.sent_chunk_count > 0

    def _align_prefix(self, incoming: str) -> str:
        """Preserve already-sent prefix as required by QQ replace-mode stream_messages."""
        if not self.last_sent_text:
            return incoming
        if incoming.startswith(self.last_sent_text):
            return incoming
        lcp = _longest_common_prefix_len(self.last_sent_text, incoming)
        extra = incoming[lcp:]
        return self.last_sent_text + extra

    async def update(self, full_text: str) -> None:
        """Feed latest cumulative text for live streaming. First non-empty chunk flushes immediately."""
        if self.completed or self.failed:
            return
        candidate = (full_text or "").lstrip()
        if not candidate:
            return
        # Guard against out-of-order async callbacks shrinking already queued cumulative text
        if self.pending_text and len(candidate) < len(self.pending_text) and self.pending_text.startswith(candidate):
            return
        self.pending_text = candidate

        if self._flush_lock.locked():
            return

        now = time.monotonic()
        elapsed = now - self._last_flush_at
        if self.sent_chunk_count == 0 or elapsed >= self.throttle_s:
            self._cancel_timer()
            await self._flush(STREAM_INPUT_STATE_GENERATING)
            return

        if self._timer_task is None or self._timer_task.done():
            wait = max(0.05, self.throttle_s - elapsed)

            async def _deferred_flush() -> None:
                try:
                    await asyncio.sleep(wait)
                    if not self.completed and not self.failed:
                        await self._flush(STREAM_INPUT_STATE_GENERATING)
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.debug("QQ stream deferred flush failed: %s", exc)

            self._timer_task = asyncio.create_task(_deferred_flush(), name=f"qq:stream_flush:{self.user_openid[:8]}")

    async def complete(self, final_text: str | None = None) -> bool:
        """Finalize stream with `input_state=10` (DONE). Returns True if content was delivered via stream."""
        if self.completed:
            return self.sent_chunk_count > 0
        self.completed = True
        self._cancel_timer()

        # Wait for any in-flight GENERATING HTTP flush to finish so sent_chunk_count is exact
        async with self._flush_lock:
            pass

        if final_text and final_text.strip() and not self.failed:
            cleaned = final_text.strip()
            if self.sent_chunk_count > 0:
                self.pending_text = self._align_prefix(cleaned)
            elif not self.pending_text:
                self.pending_text = cleaned

        if self.failed:
            return self.sent_chunk_count > 0
        if self.sent_chunk_count == 0:
            # Never opened a bubble on QQ — let caller use normal static/markdown delivery
            return False

        try:
            await self._flush(STREAM_INPUT_STATE_DONE)
        except Exception as exc:
            logger.warning("QQ stream finalize (DONE) failed for openid=%s: %s", self.user_openid, exc)
        return self.sent_chunk_count > 0

    def cancel(self) -> None:
        self.completed = True
        self._cancel_timer()

    def _cancel_timer(self) -> None:
        if self._timer_task is not None and not self._timer_task.done():
            self._timer_task.cancel()
        self._timer_task = None

    @staticmethod
    def _is_rate_limit_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return "429" in msg or "50002" in msg or "rate limit" in msg

    @staticmethod
    def _is_permanent_unsupported_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        markers = (
            "(403)",
            "(404)",
            "11253",
            "privilege",
            "permission",
            "not support",
            "not found",
            "无权限",
            "权限",
        )
        return any(m in msg for m in markers)

    async def _flush(self, state: int) -> None:
        async with self._flush_lock:
            if self.failed:
                return
            text = self._align_prefix(self.pending_text) if self.pending_text else self.last_sent_text
            if not text:
                return
            if text == self.last_sent_text and state != STREAM_INPUT_STATE_DONE:
                return

            if self.msg_seq is None:
                self.msg_seq = self.client._next_msg_seq(self.msg_id)

            path = f"/v2/users/{self.user_openid}/stream_messages"
            req: dict[str, Any] = {
                "input_mode": STREAM_INPUT_MODE_REPLACE,
                "input_state": state,
                "content_type": STREAM_CONTENT_TYPE_MARKDOWN,
                "content_raw": text,
                "event_id": self.event_id,
                "msg_id": self.msg_id,
                "msg_seq": self.msg_seq,
                "index": self.index,
            }
            self.index += 1
            if self.stream_msg_id:
                req["stream_msg_id"] = self.stream_msg_id

            last_exc: Exception | None = None
            for attempt in range(MAX_STREAM_FLUSH_RETRIES + 1):
                try:
                    resp = await self.client._post_api(path, req)
                    if isinstance(resp, dict) and resp.get("id") and not self.stream_msg_id:
                        self.stream_msg_id = str(resp["id"])
                    self.last_sent_text = text
                    self.sent_chunk_count += 1
                    self._last_flush_at = time.monotonic()
                    self.client._stream_messages_supported = True
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if self._is_rate_limit_error(exc) and attempt < MAX_STREAM_FLUSH_RETRIES:
                        delay = 1.0 * (2**attempt)
                        logger.debug("QQ stream rate limited; retry %d/%d in %.1fs", attempt + 1, MAX_STREAM_FLUSH_RETRIES, delay)
                        await asyncio.sleep(delay)
                        req["index"] = self.index
                        self.index += 1
                        continue
                    break

            if last_exc is not None:
                self.failed = True
                if self.sent_chunk_count == 0 and self._is_permanent_unsupported_error(last_exc):
                    self.client._stream_messages_supported = False
                    logger.info(
                        "QQ native C2C stream_messages unavailable on this bot (%s); falling back to static replies.",
                        last_exc,
                    )
                else:
                    logger.warning("QQ stream_messages flush failed (state=%d): %s", state, last_exc)
                return

        # Trailing flush if newer text arrived while this HTTP flush was in flight
        if (
            not self.failed
            and not self.completed
            and state != STREAM_INPUT_STATE_DONE
            and self.pending_text
            and self.pending_text != self.last_sent_text
            and (self._timer_task is None or self._timer_task.done())
        ):
            now = time.monotonic()
            if (now - self._last_flush_at) >= self.throttle_s:
                await self._flush(STREAM_INPUT_STATE_GENERATING)
            else:
                await self.update(self.pending_text)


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
        self._upload_retry_delay: float = 1.0
        self._logged_openids: set[str] = set()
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

    def can_stream_c2c(self, user_openid: str, reply_msg_id: str | None = None) -> bool:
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
    ) -> C2CStreamSession | None:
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
    ) -> str:
        """Upload bytes as C2C rich media and return the `file_info` handle (nothing is delivered yet).

        Primary path: upload_prepare -> PUT each presigned part -> upload_part_finish -> merge via /files.
        Fallback: when chunked prepare is rejected and the file is <= 5 MiB, use base64 `file_data` on /files.
        """
        base = f"/v2/users/{user_openid}"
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
    ) -> dict[str, Any]:
        """Send arbitrary file bytes (PDF / Markdown / zip ...) to a C2C chat as a downloadable QQ file card."""
        if not data:
            raise ValueError("文件内容为空，无法发送。")
        safe_name = (filename or "").strip() or "file.bin"
        file_info = await self._upload_c2c_rich_media(user_openid, data, safe_name, QQ_FILE_TYPE_FILE)
        result = await self._post_c2c_message(
            user_openid,
            {"msg_type": 7, "media": {"file_info": file_info}},
            reply_msg_id=reply_msg_id,
        )
        if caption.strip():
            try:
                await self.send_c2c_text(user_openid, caption.strip(), reply_msg_id=reply_msg_id)
            except Exception as exc:
                logger.warning("File sent but caption delivery failed for openid=%s: %s", user_openid, exc)
        return result

    async def send_c2c_local_file(
        self,
        user_openid: str,
        file_path: str | Path,
        filename: str = "",
        caption: str = "",
        reply_msg_id: str | None = None,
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

                safe_stem = stem or ("image" if kind == "image" else "file")
                display_filename = f"{safe_stem}{resolved_ext}"
                ts_tag = f"qq_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
                disk_name = f"{ts_tag}_{safe_stem}{resolved_ext}" if stem else f"{ts_tag}{resolved_ext}"
                out_path = (save_dir_resolved / disk_name).resolve()
                # Defense-in-depth: guarantee final write stays strictly inside inbound_media_dir
                out_path.relative_to(save_dir_resolved)
                out_path.write_bytes(bytes(buf))

                effective_ctype = ctype if ctype not in _GENERIC_CONTENT_TYPES else (resp_ctype or ctype)
                saved.append(
                    InboundAttachment(
                        path=str(out_path),
                        kind=kind,
                        filename=display_filename,
                        content_type=effective_ctype,
                        size_bytes=len(buf),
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

    async def _handle_dispatch(self, event_type: str, data: dict[str, Any], event_id: str = "") -> None:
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
        downloaded_atts, skipped_atts = await self._download_inbound_attachments(raw_atts)

        msg = OfficialQQMessage(
            msg_id=msg_id,
            user_openid=user_openid,
            text=text,
            event_id=event_id or msg_id,
            chat_type="c2c",
            attachment_paths=[a.path for a in downloaded_atts],
            attachments=downloaded_atts,
            skipped_attachments=skipped_atts,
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
