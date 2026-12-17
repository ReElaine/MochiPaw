from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mochipaw.bot.qq_official import QQOfficialBotClient

logger = logging.getLogger(__name__)

# Official QQ C2C Stream Message constants (per @tencent-connect/qqbot-nodejs)
STREAM_INPUT_MODE_REPLACE = "replace"
STREAM_INPUT_STATE_GENERATING = 1
STREAM_INPUT_STATE_DONE = 10
STREAM_CONTENT_TYPE_MARKDOWN = "markdown"
MIN_STREAM_THROTTLE_MS = 300
MAX_STREAM_FLUSH_RETRIES = 3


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
        trimmed = incoming.strip()
        if trimmed and self.last_sent_text.rstrip().endswith(trimmed):
            return self.last_sent_text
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

        async with self._flush_lock:
            pass

        if final_text and final_text.strip() and not self.failed:
            cleaned = final_text.strip()
            if self.sent_chunk_count > 0:
                buffered = self._align_prefix(self.pending_text) if self.pending_text else self.last_sent_text
                if buffered.rstrip().endswith(cleaned) and not cleaned.startswith(self.last_sent_text):
                    self.pending_text = buffered
                else:
                    self.pending_text = self._align_prefix(cleaned)
            elif not self.pending_text:
                self.pending_text = cleaned

        if self.failed:
            return self.sent_chunk_count > 0
        if self.sent_chunk_count == 0:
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
