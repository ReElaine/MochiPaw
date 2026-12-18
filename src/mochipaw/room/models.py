from __future__ import annotations

import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

_ROOM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MEMBER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def validate_room_id(raw: str) -> str:
    """Validate a logical room identifier (safe as a JSONL filename stem on all platforms)."""
    rid = str(raw or "").strip()
    if not _ROOM_ID_RE.fullmatch(rid):
        raise ValueError(f"Invalid room_id {raw!r} (allowed: 1-64 chars of letters, digits, '_', '-').")
    return rid


def validate_member_id(raw: str) -> str:
    """Validate a room member identifier."""
    mid = str(raw or "").strip()
    if not _MEMBER_ID_RE.fullmatch(mid):
        raise ValueError(f"Invalid member_id {raw!r} (allowed: 1-64 chars of letters, digits, '_', '-', '.').")
    return mid


def utf8_truncate(text: str, max_bytes: int, suffix: str = "…") -> str:
    """Truncate `text` so its UTF-8 encoding fits within `max_bytes` without splitting characters."""
    if max_bytes <= 0:
        return ""
    raw = (text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return text or ""
    suffix_bytes = suffix.encode("utf-8")
    if len(suffix_bytes) >= max_bytes:
        return suffix_bytes[:max_bytes].decode("utf-8", errors="ignore")
    keep = max_bytes - len(suffix_bytes)
    cut = raw[:keep].decode("utf-8", errors="ignore")
    return cut + suffix


@dataclass
class RoomEvent:
    room_id: str
    kind: str  # "user" | "reply" | "system" | "notice" | "lead_changed" | "delegation"
    speaker_id: str
    speaker_name: str
    role: str  # "user" | "lead" | "member" | "system"
    text: str
    seq: int = 0
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    turn_id: str = ""
    mentions: list[str] = field(default_factory=list)
    ts: float = field(default_factory=time.time)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoomEvent:
        return cls(
            seq=int(data.get("seq") or 0),
            event_id=str(data.get("event_id") or uuid.uuid4().hex),
            room_id=str(data.get("room_id") or ""),
            turn_id=str(data.get("turn_id") or ""),
            kind=str(data.get("kind") or "system"),
            speaker_id=str(data.get("speaker_id") or ""),
            speaker_name=str(data.get("speaker_name") or ""),
            role=str(data.get("role") or "system"),
            text=str(data.get("text") or ""),
            mentions=[str(x) for x in (data.get("mentions") or []) if str(x)],
            ts=float(data.get("ts") or 0.0),
            meta=dict(data.get("meta") or {}) if isinstance(data.get("meta"), dict) else {},
        )


@dataclass
class RoomMember:
    member_id: str
    display_name: str
    role: str = "member"  # "lead" | "member" (initial configured role; lead_changed overrides at runtime)
    aliases: list[str] = field(default_factory=list)
    relay_mode: str = "summary"  # "summary" | "relay" | "off"
    group_openid: str = ""
    bot_user_id: str = ""
    allow_active_fallback: bool = False
    last_seen_seq: int = 0
    registered_at: float = field(default_factory=time.time)
    last_heartbeat_at: float = field(default_factory=time.time)
    online: bool = True

    def all_names(self) -> list[str]:
        names: list[str] = []
        for candidate in [self.display_name, *self.aliases, self.member_id]:
            clean = str(candidate or "").strip()
            if clean and clean not in names:
                names.append(clean)
        return names

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TurnTicket:
    member_id: str
    msg_id: str
    group_openid: str = ""
    sender_openid: str = ""
    event_id: str = ""
    issued_at: float = field(default_factory=time.monotonic)
    expires_at: float = 0.0
    uses_left: int = 5

    def is_valid(self, now: float | None = None) -> bool:
        if not self.msg_id or self.uses_left <= 0:
            return False
        if self.expires_at > 0.0:
            cur = time.monotonic() if now is None else now
            if cur >= self.expires_at:
                return False
        return True

    def consume(self) -> bool:
        if not self.is_valid():
            return False
        self.uses_left -= 1
        return True


@dataclass
class DispatchJob:
    job_id: str
    room_id: str
    turn_id: str
    member_id: str
    kind: str  # "user" | "assign" | "report" | "relay"
    prompt: str = ""
    user_text: str = ""
    sender_name: str = ""
    sender_openid: str = ""
    context_text: str = ""
    context_upto_seq: int = 0
    group_openid: str = ""
    reply_msg_id: str = ""
    reply_event_id: str = ""
    may_skip: bool = False
    is_lead: bool = False
    delegation_round: int = 0
    delegation_limit: int = 3
    relay_from_name: str = ""
    relay_text: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DispatchJob:
        return cls(
            job_id=str(data.get("job_id") or ""),
            room_id=str(data.get("room_id") or ""),
            turn_id=str(data.get("turn_id") or ""),
            member_id=str(data.get("member_id") or ""),
            kind=str(data.get("kind") or "user"),
            prompt=str(data.get("prompt") or ""),
            user_text=str(data.get("user_text") or ""),
            sender_name=str(data.get("sender_name") or ""),
            sender_openid=str(data.get("sender_openid") or ""),
            context_text=str(data.get("context_text") or ""),
            context_upto_seq=int(data.get("context_upto_seq") or 0),
            group_openid=str(data.get("group_openid") or ""),
            reply_msg_id=str(data.get("reply_msg_id") or ""),
            reply_event_id=str(data.get("reply_event_id") or ""),
            may_skip=bool(data.get("may_skip", False)),
            is_lead=bool(data.get("is_lead", False)),
            delegation_round=int(data.get("delegation_round") or 0),
            delegation_limit=int(data.get("delegation_limit") or 3),
            relay_from_name=str(data.get("relay_from_name") or ""),
            relay_text=str(data.get("relay_text") or ""),
            meta=dict(data.get("meta") or {}) if isinstance(data.get("meta"), dict) else {},
        )
