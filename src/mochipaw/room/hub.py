from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from mochipaw.room.models import (
    DispatchJob,
    RoomEvent,
    RoomMember,
    TurnTicket,
    utf8_truncate,
    validate_member_id,
    validate_room_id,
)
from mochipaw.room.store import RoomStore

logger = logging.getLogger(__name__)

_MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
_PUBLIC_CONTEXT_KINDS = frozenset({"user", "reply", "lead_changed", "system"})
_ROOM_ROUTE_RE = re.compile(r"^/v1/rooms/([^/]+)/([a-z]+)$")


def _normalize_text_fingerprint(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def compute_ingest_fingerprint(text: str, attachments: list[dict[str, Any]] | None = None) -> str:
    """Compute a soft-dedup fingerprint for cross-bot group message merging."""
    norm = _normalize_text_fingerprint(text)
    if norm:
        return f"t:{norm}"
    items: list[tuple[str, int]] = []
    for att in attachments or []:
        if not isinstance(att, dict):
            continue
        fname = str(att.get("filename") or "").strip().lower()
        try:
            size = int(att.get("size_bytes") if att.get("size_bytes") is not None else (att.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        if fname or size > 0:
            items.append((fname, max(0, size)))
    if not items:
        return ""
    items.sort()
    return "a:" + json.dumps(items, ensure_ascii=False, separators=(",", ":"))


@dataclass
class _IngestRecord:
    fingerprint: str
    turn_id: str
    seq: int
    ts: float
    reporter_member_ids: set[str] = field(default_factory=set)
    reporter_msg_ids: dict[str, str] = field(default_factory=dict)


@dataclass
class _TurnState:
    turn_id: str
    room_id: str
    user_seq: int
    user_text: str
    raw_text: str
    sender_name: str
    sender_openid: str
    created_at: float
    tickets: dict[str, TurnTicket] = field(default_factory=dict)
    explicit_mention_ids: set[str] = field(default_factory=set)
    attachment_notes: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    coalesce_task: asyncio.Task[None] | None = None
    locked: bool = False
    cancelled: bool = False


@dataclass
class _RoomState:
    room_id: str
    members: dict[str, RoomMember] = field(default_factory=dict)
    recent_ingests: list[_IngestRecord] = field(default_factory=list)
    turns: dict[str, _TurnState] = field(default_factory=dict)
    turn_order: deque[str] = field(default_factory=deque)
    pending_jobs: dict[str, deque[DispatchJob]] = field(default_factory=dict)
    poll_waiters: dict[str, list[asyncio.Event]] = field(default_factory=dict)
    active_turn_id: str | None = None
    active_jobs: dict[str, DispatchJob] = field(default_factory=dict)  # job_id -> DispatchJob


class RoomHub:
    """In-memory coordinator backed by append-only `RoomStore` (only history persists; queues/tickets stay in RAM)."""

    def __init__(
        self,
        store: RoomStore,
        *,
        context_max_bytes: int = 12288,
        dedup_window_seconds: float = 4.0,
        coalesce_window_ms: int = 450,
        member_reply_probability: float = 0.5,
        max_delegation_rounds: int = 3,
        max_delegation_hard_cap: int = 12,
        passive_reply_window_seconds: int = 280,
    ) -> None:
        self.store = store
        self.context_max_bytes = max(256, int(context_max_bytes))
        self.dedup_window_seconds = max(0.0, float(dedup_window_seconds))
        self.coalesce_window_ms = max(0, int(coalesce_window_ms))
        self.member_reply_probability = min(1.0, max(0.0, float(member_reply_probability)))
        self.max_delegation_rounds = max(0, int(max_delegation_rounds))
        self.max_delegation_hard_cap = max(self.max_delegation_rounds, int(max_delegation_hard_cap))
        self.passive_reply_window_seconds = max(10, int(passive_reply_window_seconds))
        self._rooms: dict[str, _RoomState] = {}
        self._shutdown = False

    def shutdown(self) -> None:
        """Mark hub shutting down, cancel pending timers, and wake all blocked long-poll waiters."""
        self._shutdown = True
        for state in self._rooms.values():
            for turn in state.turns.values():
                if turn.coalesce_task is not None and not turn.coalesce_task.done():
                    turn.coalesce_task.cancel()
            for waiters in state.poll_waiters.values():
                for ev in list(waiters):
                    ev.set()

    def _state(self, room_id: str) -> _RoomState:
        rid = validate_room_id(room_id)
        st = self._rooms.get(rid)
        if st is None:
            st = _RoomState(room_id=rid)
            self._rooms[rid] = st
        return st

    def _notify_member(self, state: _RoomState, member_id: str) -> None:
        waiters = state.poll_waiters.get(member_id)
        if not waiters:
            return
        for ev in list(waiters):
            ev.set()

    def _enqueue_job(self, state: _RoomState, job: DispatchJob) -> None:
        q = state.pending_jobs.setdefault(job.member_id, deque())
        q.append(job)
        self._notify_member(state, job.member_id)

    def resolve_lead_id(self, room_id: str) -> str | None:
        """Resolve current effective lead: latest persisted `lead_changed` (if online), else configured `role=='lead'`."""
        rid = validate_room_id(room_id)
        state = self._rooms.get(rid)
        online_members = [m for m in (state.members.values() if state else ()) if m.online]
        if not online_members:
            return None
        persisted = self.store.current_lead_id(rid)
        if persisted and any(m.member_id == persisted for m in online_members):
            return persisted
        for m in online_members:
            if m.role == "lead":
                return m.member_id
        return None

    def register(
        self,
        room_id: str,
        *,
        member_id: str,
        display_name: str = "",
        role: str = "member",
        aliases: list[str] | None = None,
        relay_mode: str = "summary",
        group_openid: str = "",
        bot_user_id: str = "",
        last_seen_seq: int | None = None,
    ) -> dict[str, Any]:
        rid = validate_room_id(room_id)
        mid = validate_member_id(member_id)
        state = self._state(rid)
        now = time.time()
        clean_role = (role or "member").strip().lower()
        if clean_role not in ("lead", "member"):
            raise ValueError(f"Unsupported member role: {role!r}")
        clean_relay = (relay_mode or "summary").strip().lower()
        if clean_relay not in ("summary", "relay", "off"):
            raise ValueError(f"Unsupported relay_mode: {relay_mode!r}")
        clean_aliases = [str(a).strip() for a in (aliases or []) if str(a).strip()]

        existing = state.members.get(mid)
        if existing is not None:
            existing.display_name = (display_name or "").strip() or existing.display_name or mid
            existing.role = clean_role
            existing.aliases = clean_aliases
            existing.relay_mode = clean_relay
            if group_openid:
                existing.group_openid = str(group_openid).strip()
            if bot_user_id:
                existing.bot_user_id = str(bot_user_id).strip()
            if last_seen_seq is not None:
                existing.last_seen_seq = max(0, int(last_seen_seq))
            existing.last_heartbeat_at = now
            existing.online = True
            member = existing
        else:
            initial_seq = self.store.last_seq(rid) if last_seen_seq is None else max(0, int(last_seen_seq))
            member = RoomMember(
                member_id=mid,
                display_name=(display_name or "").strip() or mid,
                role=clean_role,
                aliases=clean_aliases,
                relay_mode=clean_relay,
                group_openid=str(group_openid or "").strip(),
                bot_user_id=str(bot_user_id or "").strip(),
                last_seen_seq=initial_seq,
                registered_at=now,
                last_heartbeat_at=now,
                online=True,
            )
            state.members[mid] = member

        return {
            "ok": True,
            "room_id": rid,
            "member": member.to_dict(),
            "lead_id": self.resolve_lead_id(rid),
            "last_seq": self.store.last_seq(rid),
        }

    def unregister(self, room_id: str, *, member_id: str) -> dict[str, Any]:
        rid = validate_room_id(room_id)
        mid = validate_member_id(member_id)
        state = self._state(rid)
        member = state.members.get(mid)
        if member is not None:
            member.online = False
        state.pending_jobs.pop(mid, None)
        self._notify_member(state, mid)
        return {"ok": True, "room_id": rid, "member_id": mid}

    def _prune_recent_ingests(self, state: _RoomState, now: float) -> None:
        if not state.recent_ingests:
            return
        cutoff = now - self.dedup_window_seconds
        state.recent_ingests = [rec for rec in state.recent_ingests if rec.ts >= cutoff]

    def _remember_turn(self, state: _RoomState, turn: _TurnState) -> None:
        state.turns[turn.turn_id] = turn
        state.turn_order.append(turn.turn_id)
        while len(state.turn_order) > 64:
            old_id = state.turn_order.popleft()
            if old_id != state.active_turn_id:
                state.turns.pop(old_id, None)

    def _make_ticket(
        self,
        member_id: str,
        msg_id: str,
        group_openid: str,
        sender_openid: str,
        event_id: str,
        now: float,
    ) -> TurnTicket | None:
        clean_mid = (msg_id or "").strip()
        if not clean_mid:
            return None
        return TurnTicket(
            member_id=member_id,
            msg_id=clean_mid,
            group_openid=(group_openid or "").strip(),
            sender_openid=(sender_openid or "").strip(),
            event_id=(event_id or "").strip(),
            issued_at=now,
            expires_at=now + float(self.passive_reply_window_seconds),
        )

    def ingest(
        self,
        room_id: str,
        *,
        member_id: str,
        text: str = "",
        raw_text: str = "",
        msg_id: str = "",
        event_id: str = "",
        group_openid: str = "",
        sender_openid: str = "",
        sender_name: str = "",
        is_mention_me: bool = False,
        mentions: list[dict[str, Any]] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        attachment_notes: list[str] | None = None,
        now_monotonic: float | None = None,
    ) -> dict[str, Any]:
        rid = validate_room_id(room_id)
        mid = validate_member_id(member_id)
        state = self._state(rid)
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)

        if mid not in state.members:
            self.register(rid, member_id=mid, group_openid=group_openid)
        else:
            m = state.members[mid]
            m.online = True
            m.last_heartbeat_at = time.time()
            if group_openid:
                m.group_openid = str(group_openid).strip()

        clean_msg_id = str(msg_id or "").strip()
        clean_group = str(group_openid or "").strip()
        clean_sender_openid = str(sender_openid or "").strip()
        clean_sender_name = str(sender_name or "").strip() or "群成员"
        clean_text = str(text or "").strip()
        clean_raw = str(raw_text if raw_text is not None else text or "")
        fp = compute_ingest_fingerprint(clean_text, attachments)

        self._prune_recent_ingests(state, now)
        matched: _IngestRecord | None = None
        if fp:
            for rec in reversed(state.recent_ingests):
                if rec.fingerprint != fp:
                    continue
                if mid not in rec.reporter_member_ids:
                    matched = rec
                    break
                # Idempotent retry from the exact same reporter with the exact same msg_id
                if clean_msg_id and rec.reporter_msg_ids.get(mid) == clean_msg_id:
                    matched = rec
                    break

        ticket = self._make_ticket(mid, clean_msg_id, clean_group, clean_sender_openid, str(event_id or ""), now)

        if matched is not None:
            turn = state.turns.get(matched.turn_id)
            is_new_reporter = mid not in matched.reporter_member_ids
            if is_new_reporter:
                matched.reporter_member_ids.add(mid)
            if clean_msg_id:
                matched.reporter_msg_ids[mid] = clean_msg_id
            if turn is not None:
                if ticket is not None:
                    turn.tickets[mid] = ticket
                if is_mention_me:
                    turn.explicit_mention_ids.add(mid)
                if clean_sender_name != "群成员" and turn.sender_name == "群成员":
                    turn.sender_name = clean_sender_name
            return {
                "ok": True,
                "merged": True,
                "room_id": rid,
                "turn_id": matched.turn_id,
                "seq": matched.seq,
            }

        # Brand-new user message -> clear any superseded in-memory pending queue for this room
        self._cancel_active_turn(state, reason="new_user_message")

        turn_id = f"t_{uuid.uuid4().hex[:12]}"
        notes = [str(n) for n in (attachment_notes or []) if str(n).strip()]
        att_meta = [dict(a) for a in (attachments or []) if isinstance(a, dict)]
        ev = self.store.append(
            rid,
            RoomEvent(
                room_id=rid,
                turn_id=turn_id,
                kind="user",
                speaker_id=clean_sender_openid or f"user:{mid}",
                speaker_name=clean_sender_name,
                role="user",
                text=clean_text or (" ".join(notes) if notes else ""),
                meta={
                    "reporter_member_id": mid,
                    "msg_id": clean_msg_id,
                    "raw_text": clean_raw,
                    "attachments": att_meta,
                    "attachment_notes": notes,
                    "mentions": [dict(x) for x in (mentions or []) if isinstance(x, dict)],
                },
            ),
        )
        if fp:
            rec = _IngestRecord(
                fingerprint=fp,
                turn_id=turn_id,
                seq=ev.seq,
                ts=now,
                reporter_member_ids={mid},
                reporter_msg_ids={mid: clean_msg_id} if clean_msg_id else {},
            )
            state.recent_ingests.append(rec)

        turn = _TurnState(
            turn_id=turn_id,
            room_id=rid,
            user_seq=ev.seq,
            user_text=clean_text,
            raw_text=clean_raw,
            sender_name=clean_sender_name,
            sender_openid=clean_sender_openid,
            created_at=now,
            attachment_notes=notes,
            meta={"raw_mentions": [dict(x) for x in (mentions or []) if isinstance(x, dict)]},
        )
        if ticket is not None:
            turn.tickets[mid] = ticket
        if is_mention_me:
            turn.explicit_mention_ids.add(mid)
        self._remember_turn(state, turn)
        state.active_turn_id = turn_id

        self._on_new_turn(state, turn)
        return {
            "ok": True,
            "merged": False,
            "room_id": rid,
            "turn_id": turn_id,
            "seq": ev.seq,
        }

    def _cancel_active_turn(self, state: _RoomState, *, reason: str = "stop") -> int:
        cleared = 0
        for q in state.pending_jobs.values():
            cleared += len(q)
            q.clear()
        if state.active_turn_id:
            prev = state.turns.get(state.active_turn_id)
            if prev is not None:
                prev.cancelled = True
                if prev.coalesce_task is not None and not prev.coalesce_task.done():
                    prev.coalesce_task.cancel()
        state.active_turn_id = None
        state.active_jobs.clear()
        logger.debug("Cleared room=%s active turn (reason=%s, dropped_jobs=%d).", state.room_id, reason, cleared)
        return cleared

    def _on_new_turn(self, state: _RoomState, turn: _TurnState) -> None:
        """Schedule dispatch for a newly ingested turn (overridden/extended by Stage B3 scheduler)."""
        turn.locked = True
        self._dispatch_turn_now(state, turn)

    def _format_context_line(self, ev: RoomEvent) -> str:
        if ev.kind == "lead_changed":
            new_name = str(ev.meta.get("new_lead_name") or ev.meta.get("new_lead_id") or "").strip()
            text = ev.text.strip() or (f"现任主控已变更为 {new_name}" if new_name else "现任主控已变更")
            return f"[系统] {text}"
        if ev.kind == "system":
            return f"[系统] {ev.text.strip()}"
        label = ev.speaker_name.strip() or ev.speaker_id
        return f"[{label}] {ev.text.strip()}"

    def build_incremental_context(
        self,
        room_id: str,
        member_id: str,
        *,
        upto_seq: int | None = None,
        exclude_seq: int | None = None,
        max_bytes: int | None = None,
    ) -> tuple[str, int]:
        """Build public-only incremental context since `member.last_seen_seq` within UTF-8 byte budget."""
        rid = validate_room_id(room_id)
        mid = validate_member_id(member_id)
        state = self._state(rid)
        member = state.members.get(mid)
        after_seq = member.last_seen_seq if member is not None else 0
        budget = max(64, int(max_bytes if max_bytes is not None else self.context_max_bytes))

        events = self.store.since(rid, after_seq)
        max_seen = after_seq
        raw_lines: list[str] = []
        for ev in events:
            if upto_seq is not None and ev.seq > upto_seq:
                break
            if ev.seq > max_seen:
                max_seen = ev.seq
            if exclude_seq is not None and ev.seq == exclude_seq:
                continue
            if ev.kind not in _PUBLIC_CONTEXT_KINDS:
                continue
            if ev.meta.get("silent") or ev.meta.get("internal"):
                continue
            if ev.speaker_id == mid:
                continue
            line = self._format_context_line(ev)
            if line.strip():
                raw_lines.append(line)

        if not raw_lines:
            return "", max_seen

        joined = "\n".join(raw_lines)
        if len(joined.encode("utf-8")) <= budget:
            return joined, max_seen

        # Fair truncation: cap huge single entries first so one verbose message does not evict recent context,
        # then pack from newest backwards within the UTF-8 byte budget.
        per_item_cap = budget if len(raw_lines) == 1 else max(160, budget // 2)
        capped = [utf8_truncate(ln, per_item_cap) for ln in raw_lines]

        kept_rev: list[str] = []
        used = 0
        for ln in reversed(capped):
            ln_bytes = len(ln.encode("utf-8"))
            sep = 1 if kept_rev else 0
            if used + sep + ln_bytes <= budget:
                kept_rev.append(ln)
                used += sep + ln_bytes
            else:
                if not kept_rev:
                    kept_rev.append(utf8_truncate(ln, budget))
                    used = len(kept_rev[-1].encode("utf-8"))
                break

        kept = list(reversed(kept_rev))
        dropped = len(capped) - len(kept)
        if dropped > 0:
            marker = f"…（更早 {dropped} 条动态已省略）"
            marker_bytes = len(marker.encode("utf-8")) + 1
            if used + marker_bytes <= budget:
                kept.insert(0, marker)

        result = "\n".join(kept)
        if len(result.encode("utf-8")) > budget:
            result = utf8_truncate(result, budget)
        return result, max_seen

    def _build_user_dispatch_job(
        self,
        state: _RoomState,
        turn: _TurnState,
        member: RoomMember,
        *,
        is_lead: bool,
        may_skip: bool,
        prompt_suffix: str = "",
        kind: str = "user",
        delegation_round: int = 0,
        delegation_limit: int = 0,
        exclude_user_seq: bool = True,
        meta: dict[str, Any] | None = None,
    ) -> DispatchJob:
        ctx_text, upto_seq = self.build_incremental_context(
            state.room_id,
            member.member_id,
            upto_seq=self.store.last_seq(state.room_id),
            exclude_seq=turn.user_seq if exclude_user_seq else None,
        )
        upto_seq = max(upto_seq, turn.user_seq)
        ticket = turn.tickets.get(member.member_id)
        reply_msg_id = ticket.msg_id if (ticket is not None and ticket.is_valid()) else ""
        reply_event_id = ticket.event_id if (ticket is not None and ticket.is_valid()) else ""
        group_openid = (ticket.group_openid if ticket is not None and ticket.group_openid else member.group_openid)

        body_parts: list[str] = []
        if kind == "user":
            if turn.user_text:
                body_parts.append(f"[{turn.sender_name}] {turn.user_text}")
            if turn.attachment_notes:
                body_parts.extend(turn.attachment_notes)
        if prompt_suffix:
            body_parts.append(prompt_suffix)
        prompt = "\n".join(p for p in body_parts if p).strip()

        return DispatchJob(
            job_id=f"j_{uuid.uuid4().hex[:12]}",
            room_id=state.room_id,
            turn_id=turn.turn_id,
            member_id=member.member_id,
            kind=kind,
            prompt=prompt,
            user_text=turn.user_text,
            sender_name=turn.sender_name,
            sender_openid=turn.sender_openid,
            context_text=ctx_text,
            context_upto_seq=upto_seq,
            group_openid=group_openid,
            reply_msg_id=reply_msg_id,
            reply_event_id=reply_event_id,
            may_skip=may_skip,
            is_lead=is_lead,
            delegation_round=delegation_round,
            delegation_limit=delegation_limit or self.max_delegation_rounds,
            meta=dict(meta or {}),
        )

    def _dispatch_turn_now(self, state: _RoomState, turn: _TurnState) -> None:
        if turn.cancelled:
            return
        online = [m for m in state.members.values() if m.online]
        if not online:
            return
        if turn.explicit_mention_ids:
            targets = [m for m in online if m.member_id in turn.explicit_mention_ids]
        else:
            targets = online
        lead_id = self.resolve_lead_id(state.room_id)
        for member in targets:
            job = self._build_user_dispatch_job(
                state,
                turn,
                member,
                is_lead=(member.member_id == lead_id),
                may_skip=False,
            )
            self._enqueue_job(state, job)

    async def poll(self, room_id: str, *, member_id: str, timeout: float = 25.0) -> list[dict[str, Any]]:
        rid = validate_room_id(room_id)
        mid = validate_member_id(member_id)
        state = self._state(rid)
        member = state.members.get(mid)
        if member is not None:
            member.online = True
            member.last_heartbeat_at = time.time()

        wait_s = min(60.0, max(0.0, float(timeout)))
        deadline = time.monotonic() + wait_s

        while not self._shutdown:
            q = state.pending_jobs.get(mid)
            if q:
                job = q.popleft()
                state.active_jobs[job.job_id] = job
                return [job.to_dict()]
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            ev = asyncio.Event()
            waiters = state.poll_waiters.setdefault(mid, [])
            waiters.append(ev)
            try:
                await asyncio.wait_for(ev.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass
            finally:
                try:
                    waiters.remove(ev)
                except ValueError:
                    pass
        return []

    async def submit_reply(
        self,
        room_id: str,
        *,
        member_id: str,
        job_id: str,
        turn_id: str = "",
        ok: bool = True,
        text: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        rid = validate_room_id(room_id)
        mid = validate_member_id(member_id)
        state = self._state(rid)
        job = state.active_jobs.pop(str(job_id or ""), None)
        member = state.members.get(mid)
        if member is not None:
            member.last_heartbeat_at = time.time()
            if job is not None and job.context_upto_seq > member.last_seen_seq:
                member.last_seen_seq = job.context_upto_seq

        effective_turn_id = turn_id or (job.turn_id if job is not None else "")
        turn = state.turns.get(effective_turn_id) if effective_turn_id else None
        if turn is not None and turn.cancelled:
            return {"ok": True, "accepted": False, "reason": "turn_cancelled", "should_send": False}

        clean_text = (text or "").strip()
        if not ok:
            if clean_text or error:
                self.store.append(
                    rid,
                    RoomEvent(
                        room_id=rid,
                        turn_id=effective_turn_id,
                        kind="notice",
                        speaker_id=mid,
                        speaker_name=member.display_name if member else mid,
                        role="system",
                        text=f"回复失败：{error or clean_text}",
                        meta={"job_id": job_id, "internal": True},
                    ),
                )
            return {"ok": True, "accepted": False, "reason": "error", "should_send": False}

        if not clean_text:
            return {"ok": True, "accepted": False, "reason": "empty", "should_send": False}

        lead_id = self.resolve_lead_id(rid)
        ev = self.store.append(
            rid,
            RoomEvent(
                room_id=rid,
                turn_id=effective_turn_id,
                kind="reply",
                speaker_id=mid,
                speaker_name=member.display_name if member else mid,
                role="lead" if mid == lead_id else "member",
                text=clean_text,
                meta={"job_id": job_id},
            ),
        )
        if member is not None and ev.seq > member.last_seen_seq:
            member.last_seen_seq = ev.seq

        ticket = turn.tickets.get(mid) if turn is not None else None
        reply_msg_id = ticket.msg_id if (ticket is not None and ticket.is_valid()) else ""
        group_openid = (
            (ticket.group_openid if ticket is not None and ticket.group_openid else "")
            or (member.group_openid if member is not None else "")
            or (job.group_openid if job is not None else "")
        )
        if ticket is not None and ticket.is_valid():
            ticket.consume()

        return {
            "ok": True,
            "accepted": True,
            "seq": ev.seq,
            "event_id": ev.event_id,
            "lead_id": lead_id,
            "should_send": bool(reply_msg_id and group_openid),
            "delivery_mode": "direct" if reply_msg_id else "archived",
            "send_text": clean_text,
            "reply_msg_id": reply_msg_id,
            "group_openid": group_openid,
        }

    def control(self, room_id: str, *, action: str, member_id: str = "") -> dict[str, Any]:
        rid = validate_room_id(room_id)
        state = self._state(rid)
        act = (action or "").strip().lower()
        if act in ("stop", "clear", "cancel"):
            dropped = self._cancel_active_turn(state, reason=f"control:{act}")
            return {"ok": True, "room_id": rid, "action": "stop", "dropped_jobs": dropped}
        if act == "continue":
            return {"ok": False, "room_id": rid, "action": "continue", "message": "当前没有等待续杯的分派任务。"}
        raise ValueError(f"Unsupported control action: {action!r}")

    def events(self, room_id: str, *, limit: int = 20, after_seq: int | None = None) -> dict[str, Any]:
        rid = validate_room_id(room_id)
        if after_seq is not None and after_seq > 0:
            items = self.store.since(rid, after_seq)
            if limit > 0:
                items = items[:limit]
        else:
            items = self.store.tail(rid, limit=max(1, min(200, int(limit or 20))))
        return {
            "ok": True,
            "room_id": rid,
            "last_seq": self.store.last_seq(rid),
            "events": [ev.to_dict() for ev in items],
        }

    def status(self, room_id: str) -> dict[str, Any]:
        rid = validate_room_id(room_id)
        state = self._rooms.get(rid)
        members = [m.to_dict() for m in (state.members.values() if state else ())]
        pending_count = sum(len(q) for q in state.pending_jobs.values()) if state else 0
        return {
            "ok": True,
            "room_id": rid,
            "last_seq": self.store.last_seq(rid),
            "event_count": self.store.count(rid),
            "persisted_lead_id": self.store.current_lead_id(rid),
            "lead_id": self.resolve_lead_id(rid),
            "active_turn_id": state.active_turn_id if state else None,
            "pending_jobs": pending_count,
            "active_jobs": len(state.active_jobs) if state else 0,
            "members": members,
        }


class RoomHTTPServer:
    """Pure-asyncio HTTP server exposing `RoomHub` (long-polling, zero extra dependencies)."""

    def __init__(
        self,
        hub: RoomHub,
        *,
        host: str = "127.0.0.1",
        port: int = 8770,
        auth_token: str = "",
    ) -> None:
        self.hub = hub
        self.host = host
        self.port = int(port)
        self.auth_token = (auth_token or "").strip()
        self._server: asyncio.AbstractServer | None = None
        self.bound_port: int = self.port
        self._client_writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sockets = self._server.sockets or []
        if sockets:
            self.bound_port = sockets[0].getsockname()[1]
        logger.info("MochiPaw Room HTTP Hub listening on http://%s:%d", self.host, self.bound_port)

    async def stop(self) -> None:
        self.hub.shutdown()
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
            "Access-Control-Allow-Origin: *\r\n"
            "Access-Control-Allow-Headers: Content-Type, Authorization\r\n"
            "Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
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

            if method == "OPTIONS":
                writer.write(
                    b"HTTP/1.1 204 No Content\r\n"
                    b"Access-Control-Allow-Origin: *\r\n"
                    b"Access-Control-Allow-Headers: Content-Type, Authorization\r\n"
                    b"Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                return

            if req_path == "/healthz" and method == "GET":
                await self._send_json(
                    writer,
                    200,
                    "OK",
                    {"status": "ok", "service": "mochipaw-room", "rooms": self.hub.store.list_rooms()},
                )
                return

            if not self._is_authorized(headers):
                await self._send_json(writer, 401, "Unauthorized", {"error": "invalid bearer token"})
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
                    {"ok": True, "room_id": rid, "registered": is_reg, "jobs": jobs},
                )
                return

            if action == "reply":
                if method != "POST":
                    await self._send_json(writer, 405, "Method Not Allowed", {"error": "use POST"})
                    return
                res = await self.hub.submit_reply(
                    room_id,
                    member_id=str(body_obj.get("member_id") or ""),
                    job_id=str(body_obj.get("job_id") or ""),
                    turn_id=str(body_obj.get("turn_id") or ""),
                    ok=bool(body_obj.get("ok", True)),
                    text=str(body_obj.get("text") or ""),
                    error=str(body_obj.get("error") or ""),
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
                res = self.hub.control(
                    room_id,
                    action=str(body_obj.get("action") or ""),
                    member_id=str(body_obj.get("member_id") or ""),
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
