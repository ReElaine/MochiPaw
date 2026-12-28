from __future__ import annotations

import asyncio
import logging
import secrets
import time
import uuid
from collections import deque
from typing import Any, Callable, Sequence

from mochipaw.room.discussion import RoomDiscussionMixin
from mochipaw.room.dispatch import RoomDispatchMixin
from mochipaw.room.election import match_member_by_name
from mochipaw.room.election_runner import RoomElectionMixin
from mochipaw.room.http_server import RoomHTTPServer
from mochipaw.room.models import (
    DispatchJob,
    RoomEvent,
    RoomMember,
    TurnTicket,
    validate_member_id,
    validate_room_id,
)
from mochipaw.room.scheduler import TurnPlan, draw_waiting_order
from mochipaw.room.state import (
    _IngestRecord,
    _RoomState,
    _TurnState,
    _collapse_single_line,
    compute_ingest_fingerprint,
    is_resume_discussion_request,
)
from mochipaw.room.store import RoomStore
from mochipaw.room.valves import (
    NEED_DECISION_NOTICE,
    SKIP_MARKER,
    has_delegate_marker,
    has_discuss_marker,
    has_everyone_mention,
    has_need_decision_marker,
    is_skip_reply,
    resolve_user_explicit_mentions,
    strip_delegate_marker,
    strip_discuss_marker,
    strip_need_decision_marker,
    strip_qq_mention_tags,
)

logger = logging.getLogger(__name__)

__all__ = [
    "RoomHTTPServer",
    "RoomHub",
    "compute_ingest_fingerprint",
    "is_resume_discussion_request",
]


class RoomHub(RoomDispatchMixin, RoomDiscussionMixin, RoomElectionMixin):
    """Host-side shared room coordinator: single source of truth, cross-bot dedup, scheduling, discussion & elections."""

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
        max_discussion_rounds: int = 8,
        max_discussion_hard_cap: int = 16,
        discussion_member_timeout_seconds: float = 180.0,
        max_peer_hops: int = 6,
        max_peer_hops_hard_cap: int = 12,
        max_peer_mentions_per_member: int = 2,
        passive_reply_window_seconds: int = 3500,
        allow_active_fallback: bool = False,
        lead_release_timeout_seconds: float = 120.0,
        lead_release_grace_seconds: float = 0.8,
        election_enabled: bool = False,
        election_interval_hours: float = 168.0,
        election_allow_self_vote: bool = False,
        coin_flip: Callable[[float], bool] | None = None,
        draw_order: Callable[[Sequence[str]], list[str]] | None = None,
        pick_one: Callable[[Sequence[str]], str] | None = None,
        shuffle_fn: Callable[[list[str]], None] | None = None,
    ) -> None:
        self.store = store
        self.context_max_bytes = max(256, int(context_max_bytes))
        self.dedup_window_seconds = max(0.0, float(dedup_window_seconds))
        self.coalesce_window_ms = max(0, int(coalesce_window_ms))
        self.member_reply_probability = min(1.0, max(0.0, float(member_reply_probability)))
        self.max_delegation_rounds = max(0, int(max_delegation_rounds))
        self.max_delegation_hard_cap = max(self.max_delegation_rounds, int(max_delegation_hard_cap))
        self.max_discussion_rounds = max(0, int(max_discussion_rounds))
        self.max_discussion_hard_cap = max(self.max_discussion_rounds, int(max_discussion_hard_cap))
        self.discussion_member_timeout_seconds = max(0.0, float(discussion_member_timeout_seconds))
        self.max_peer_hops = max(0, int(max_peer_hops))
        self.max_peer_hops_hard_cap = max(self.max_peer_hops, int(max_peer_hops_hard_cap))
        self.max_peer_mentions_per_member = max(1, int(max_peer_mentions_per_member))
        self.passive_reply_window_seconds = max(10, int(passive_reply_window_seconds))
        self.allow_active_fallback = bool(allow_active_fallback)
        self.lead_release_timeout_seconds = max(0.1, float(lead_release_timeout_seconds))
        self.lead_release_grace_seconds = max(0.0, float(lead_release_grace_seconds))
        self.election_enabled = bool(election_enabled)
        self.election_interval_hours = max(0.0, float(election_interval_hours))
        self.election_allow_self_vote = bool(election_allow_self_vote)
        self._coin_flip = coin_flip
        self._draw_order = draw_order or draw_waiting_order
        self._pick_one = pick_one
        self._shuffle_fn = shuffle_fn or secrets.SystemRandom().shuffle
        self._started_at = time.time()
        self._rooms: dict[str, _RoomState] = {}
        self._shutdown = False

    def shutdown(self) -> None:
        """Mark hub shutting down, cancel pending timers, and wake all blocked long-poll waiters."""
        self._shutdown = True
        for state in self._rooms.values():
            for turn in state.turns.values():
                if turn.coalesce_task is not None and not turn.coalesce_task.done():
                    turn.coalesce_task.cancel()
                self._cancel_discussion_timeout(turn)
                if turn.lead_done_event is not None:
                    turn.lead_done_event.set()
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

    def _can_send_active(self, member: RoomMember | None) -> bool:
        return bool(self.allow_active_fallback or (member is not None and member.allow_active_fallback))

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
        allow_active_fallback: bool | None = None,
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
            if allow_active_fallback is not None:
                existing.allow_active_fallback = bool(allow_active_fallback)
            if last_seen_seq is not None:
                existing.last_seen_seq = max(0, int(last_seen_seq))
            existing.last_heartbeat_at = now
            existing.online = True
            member = existing
            self._prune_member_stale_jobs(state, mid)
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
                allow_active_fallback=bool(allow_active_fallback) if allow_active_fallback is not None else False,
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
        dropped_q = state.pending_jobs.pop(mid, None)
        if dropped_q:
            for dj in dropped_q:
                self._mark_job_expired(state, dj.job_id, "member_offline")
        for jid, active_j in list(state.active_jobs.items()):
            if active_j.member_id == mid:
                state.active_jobs.pop(jid, None)
                self._mark_job_expired(state, jid, "member_offline")
        if state.active_turn_id:
            turn = state.turns.get(state.active_turn_id)
            if turn is not None and not turn.cancelled and turn.plan is not None:
                if mid == turn.plan.lead_id and not turn.lead_settled:
                    turn.lead_settled = True
                    if turn.lead_done_event is not None:
                        turn.lead_done_event.set()
                if turn.peer_active_target == mid:
                    turn.peer_active_target = None
                if mid in turn.active_discussion_targets:
                    turn.active_discussion_targets.discard(mid)
                    stale_jid = turn.active_discussion_jobs.pop(mid, "")
                    if stale_jid:
                        self._mark_job_expired(state, stale_jid, "member_offline")
                    disp = member.display_name if member is not None else mid
                    turn.active_discussion_results.append((mid, disp, "离线缺席"))
                    self._maybe_dispatch_discuss_report(state, turn)
                if turn.member_states.get(mid) in ("queued", "dispatched", "peer_queued"):
                    turn.member_states[mid] = "failed"
                    self._dispatch_next_peer_mention(state, turn)
                    self._advance_waiting_chain(state, turn)
        self._handle_election_member_offline(state, mid)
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
            if old_id != state.active_turn_id and old_id not in state.independent_turn_ids:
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
        msg_idx: str = "",
        ref_msg_id: str = "",
        ref_msg_idx: str = "",
        ref_content: str = "",
        ref_author: str = "",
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
        clean_msg_idx = str(msg_idx or "").strip()
        clean_ref_msg_id = str(ref_msg_id or "").strip()
        clean_ref_msg_idx = str(ref_msg_idx or "").strip()
        clean_ref_content = str(ref_content or "").strip()
        clean_ref_author = str(ref_author or "").strip()
        clean_group = str(group_openid or "").strip()
        clean_sender_openid = str(sender_openid or "").strip()
        clean_sender_name = str(sender_name or "").strip() or "群成员"
        clean_raw = str(raw_text if raw_text is not None else text or "")
        clean_text = strip_qq_mention_tags(str(text or ""), mentions, replace_bot_names=True)
        if has_everyone_mention(clean_raw, clean_text, mentions) and not has_everyone_mention("", clean_text):
            clean_text = f"@全体成员 {clean_text}".strip()
        fp = compute_ingest_fingerprint(str(text or ""), attachments)
        notes = [str(n) for n in (attachment_notes or []) if str(n).strip()]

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
                if mentions:
                    existing_mentions = turn.meta.setdefault("raw_mentions", [])
                    for item in mentions:
                        if isinstance(item, dict) and item not in existing_mentions:
                            existing_mentions.append(dict(item))
                if notes:
                    # If this ingest merged into a follow-up supplement event, attach per-member notes there too.
                    matched_fu = next((fu for fu in reversed(turn.followups) if fu.get("seq") == matched.seq), None)
                    if matched_fu is not None:
                        matched_fu.setdefault("member_attachment_notes", {})[mid] = list(notes)
                        if not matched_fu.get("attachment_notes"):
                            matched_fu["attachment_notes"] = list(notes)
                    else:
                        turn.member_attachment_notes[mid] = list(notes)
                        if not turn.attachment_notes:
                            turn.attachment_notes = list(notes)
                if clean_sender_name != "群成员" and turn.sender_name == "群成员":
                    turn.sender_name = clean_sender_name
                if clean_msg_id or clean_msg_idx:
                    self._index_qq_message(
                        state,
                        seq=matched.seq,
                        author=turn.sender_name,
                        text=turn.user_text,
                        msg_id=clean_msg_id,
                        msg_idx=clean_msg_idx,
                    )
                if turn.quote is None and (clean_ref_msg_id or clean_ref_msg_idx or clean_ref_content):
                    resolved_q = self._resolve_quote_context(
                        state,
                        ref_msg_id=clean_ref_msg_id,
                        ref_msg_idx=clean_ref_msg_idx,
                        ref_content=clean_ref_content,
                        ref_author=clean_ref_author,
                    )
                    if resolved_q is not None:
                        turn.quote = resolved_q
            return {
                "ok": True,
                "merged": True,
                "room_id": rid,
                "turn_id": matched.turn_id,
                "seq": matched.seq,
            }

        resolved_quote = self._resolve_quote_context(
            state,
            ref_msg_id=clean_ref_msg_id,
            ref_msg_idx=clean_ref_msg_idx,
            ref_content=clean_ref_content,
            ref_author=clean_ref_author,
        )

        # Evaluate how a new user message interacts with an active busy turn (Issue #15):
        # 1. Explicit @mention of ONLY idle member(s) disjoint from the active task -> independent parallel turn.
        # 2. Default -> supplement the active busy turn (merge if unstarted/queued, steer/defer if executing,
        #    and feed into ongoing public discussion without dropping progress).
        # Hard interruption is performed exclusively via explicit `/stop` control (`control(action="stop")`).
        active_turn = state.turns.get(state.active_turn_id) if state.active_turn_id else None
        active_busy = self._is_turn_busy(state, active_turn)

        online_members = [m for m in state.members.values() if m.online]
        new_explicit_ids = resolve_user_explicit_mentions(
            clean_raw,
            clean_text,
            mentions or [],
            ({mid} if is_mention_me else set()),
            online_members,
        )
        new_has_everyone = has_everyone_mention(clean_raw, clean_text, mentions or [])
        if new_has_everyone:
            new_mention_labels = ["@全体成员"]
        else:
            new_mention_labels = [
                f"@{state.members[emid].display_name}" for emid in new_explicit_ids if emid in state.members
            ]

        if active_busy and active_turn is not None:
            busy_members = self._busy_member_ids_for_turn(state, active_turn)
            is_disjoint_independent = (
                active_turn.locked
                and bool(new_explicit_ids)
                and not new_has_everyone
                and set(new_explicit_ids).isdisjoint(busy_members)
            )
            if is_disjoint_independent:
                # Spawn an independent secondary turn without cancelling the active task.
                turn_id = f"t_{uuid.uuid4().hex[:12]}"
                att_meta = [dict(a) for a in (attachments or []) if isinstance(a, dict)]
                ev_meta: dict[str, Any] = {
                    "reporter_member_id": mid,
                    "msg_id": clean_msg_id,
                    "msg_idx": clean_msg_idx,
                    "ref_msg_id": clean_ref_msg_id,
                    "ref_msg_idx": clean_ref_msg_idx,
                    "raw_text": clean_raw,
                    "attachments": att_meta,
                    "attachment_notes": notes,
                    "mentions": [dict(x) for x in (mentions or []) if isinstance(x, dict)],
                    "independent_turn": True,
                }
                if resolved_quote is not None:
                    ev_meta["quote"] = dict(resolved_quote)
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
                        meta=ev_meta,
                    ),
                )
                if clean_msg_id or clean_msg_idx:
                    self._index_qq_message(
                        state,
                        seq=ev.seq,
                        author=clean_sender_name,
                        text=ev.text,
                        msg_id=clean_msg_id,
                        msg_idx=clean_msg_idx,
                    )
                if fp:
                    state.recent_ingests.append(
                        _IngestRecord(
                            fingerprint=fp,
                            turn_id=turn_id,
                            seq=ev.seq,
                            ts=now,
                            reporter_member_ids={mid},
                            reporter_msg_ids={mid: clean_msg_id} if clean_msg_id else {},
                        )
                    )
                ind_turn = _TurnState(
                    turn_id=turn_id,
                    room_id=rid,
                    user_seq=ev.seq,
                    user_text=clean_text,
                    raw_text=clean_raw,
                    sender_name=clean_sender_name,
                    sender_openid=clean_sender_openid,
                    created_at=now,
                    created_wall_ts=ev.ts,
                    quote=resolved_quote,
                    is_independent=True,
                    attachment_notes=notes,
                    member_attachment_notes={mid: list(notes)} if notes else {},
                    meta={"raw_mentions": [dict(x) for x in (mentions or []) if isinstance(x, dict)]},
                )
                if ticket is not None:
                    ind_turn.tickets[mid] = ticket
                if is_mention_me:
                    ind_turn.explicit_mention_ids.add(mid)
                for emid in new_explicit_ids:
                    ind_turn.explicit_mention_ids.add(emid)
                self._remember_turn(state, ind_turn)
                state.independent_turn_ids.add(turn_id)
                self._on_new_turn(state, ind_turn)
                return {
                    "ok": True,
                    "merged": False,
                    "independent": True,
                    "room_id": rid,
                    "turn_id": turn_id,
                    "seq": ev.seq,
                }

            # Default: supplement the busy active_turn in place without cancelling it.
            att_meta = [dict(a) for a in (attachments or []) if isinstance(a, dict)]
            ev_meta = {
                "reporter_member_id": mid,
                "msg_id": clean_msg_id,
                "msg_idx": clean_msg_idx,
                "ref_msg_id": clean_ref_msg_id,
                "ref_msg_idx": clean_ref_msg_idx,
                "raw_text": clean_raw,
                "attachments": att_meta,
                "attachment_notes": notes,
                "mentions": [dict(x) for x in (mentions or []) if isinstance(x, dict)],
                "supplement": True,
            }
            if resolved_quote is not None:
                ev_meta["quote"] = dict(resolved_quote)
            ev = self.store.append(
                rid,
                RoomEvent(
                    room_id=rid,
                    turn_id=active_turn.turn_id,
                    kind="user",
                    speaker_id=clean_sender_openid or f"user:{mid}",
                    speaker_name=clean_sender_name,
                    role="user",
                    text=clean_text or (" ".join(notes) if notes else ""),
                    meta=ev_meta,
                ),
            )
            if clean_msg_id or clean_msg_idx:
                self._index_qq_message(
                    state,
                    seq=ev.seq,
                    author=clean_sender_name,
                    text=ev.text,
                    msg_id=clean_msg_id,
                    msg_idx=clean_msg_idx,
                )
            if fp:
                state.recent_ingests.append(
                    _IngestRecord(
                        fingerprint=fp,
                        turn_id=active_turn.turn_id,
                        seq=ev.seq,
                        ts=now,
                        reporter_member_ids={mid},
                        reporter_msg_ids={mid: clean_msg_id} if clean_msg_id else {},
                    )
                )
            if ticket is not None:
                active_turn.tickets[mid] = ticket
            if is_mention_me and not active_turn.locked:
                active_turn.explicit_mention_ids.add(mid)
            if mentions and not active_turn.locked:
                existing_mentions = active_turn.meta.setdefault("raw_mentions", [])
                for item in mentions:
                    if isinstance(item, dict) and item not in existing_mentions:
                        existing_mentions.append(dict(item))

            active_turn.supplement_seq += 1
            supp_seq = active_turn.supplement_seq
            supp_entry: dict[str, Any] = {
                "supplement_seq": supp_seq,
                "seq": ev.seq,
                "ts": ev.ts,
                "sender_name": clean_sender_name,
                "sender_openid": clean_sender_openid,
                "text": clean_text,
                "quote": resolved_quote,
                "attachment_notes": list(notes),
                "member_attachment_notes": {mid: list(notes)} if notes else {},
                "explicit_mention_labels": list(new_mention_labels),
            }
            active_turn.followups.append(supp_entry)

            # Track discussion supplements if a public discussion is underway
            if active_turn.discussion_round > 0 and (
                active_turn.active_discussion_targets
                or active_turn.discussion_report_in_flight
                or active_turn.paused_discussion is not None
            ):
                active_turn.discussion_supplements.append(supp_entry)

            # Merge into unpolled pending jobs for this active turn
            for target_mid, q in state.pending_jobs.items():
                for pj in q:
                    if pj.turn_id == active_turn.turn_id and pj.kind in ("user", "assign", "discuss", "discuss_report", "peer_mention", "report"):
                        block = self._format_followup_block(supp_entry, target_mid)
                        if block:
                            pj.prompt = f"{pj.prompt}\n[用户追加补充]\n{block}".strip()
                            pj.context_upto_seq = max(pj.context_upto_seq, ev.seq)
                            pj.meta["supplement_seq"] = supp_seq

            # Push live supplement jobs to workers actively executing this turn
            for aj in list(state.active_jobs.values()):
                if aj.turn_id != active_turn.turn_id:
                    continue
                if aj.kind not in ("user", "assign", "discuss", "discuss_report", "peer_mention", "report"):
                    continue
                block = self._format_followup_block(supp_entry, aj.member_id)
                if not block:
                    continue
                supp_job = DispatchJob(
                    job_id=f"j_{uuid.uuid4().hex[:12]}",
                    room_id=rid,
                    turn_id=active_turn.turn_id,
                    member_id=aj.member_id,
                    kind="supplement",
                    prompt=block,
                    user_text=clean_text,
                    sender_name=clean_sender_name,
                    sender_openid=clean_sender_openid,
                    context_upto_seq=ev.seq,
                    group_openid=aj.group_openid,
                    reply_msg_id=clean_msg_id,
                    is_lead=aj.is_lead,
                    meta={
                        "target_job_id": aj.job_id,
                        "target_kind": aj.kind,
                        "supplement_seq": supp_seq,
                    },
                )
                self._enqueue_job(state, supp_job)

            return {
                "ok": True,
                "merged": False,
                "supplemented": True,
                "supplement_seq": supp_seq,
                "room_id": rid,
                "turn_id": active_turn.turn_id,
                "seq": ev.seq,
            }

        # Previous turn is idle/finished: clean any residual turn state and start a fresh turn.
        self._cancel_active_turn(state, reason="new_user_message")

        resumed_snap: dict[str, Any] | None = None
        if state.discussion_snapshot is not None and is_resume_discussion_request(clean_text):
            resumed_snap = state.discussion_snapshot
            state.discussion_snapshot = None

        turn_id = f"t_{uuid.uuid4().hex[:12]}"
        att_meta = [dict(a) for a in (attachments or []) if isinstance(a, dict)]
        ev_meta = {
            "reporter_member_id": mid,
            "msg_id": clean_msg_id,
            "msg_idx": clean_msg_idx,
            "ref_msg_id": clean_ref_msg_id,
            "ref_msg_idx": clean_ref_msg_idx,
            "raw_text": clean_raw,
            "attachments": att_meta,
            "attachment_notes": notes,
            "mentions": [dict(x) for x in (mentions or []) if isinstance(x, dict)],
        }
        if resolved_quote is not None:
            ev_meta["quote"] = dict(resolved_quote)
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
                meta=ev_meta,
            ),
        )
        if clean_msg_id or clean_msg_idx:
            self._index_qq_message(
                state,
                seq=ev.seq,
                author=clean_sender_name,
                text=ev.text,
                msg_id=clean_msg_id,
                msg_idx=clean_msg_idx,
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
            created_wall_ts=ev.ts,
            quote=resolved_quote,
            attachment_notes=notes,
            member_attachment_notes={mid: list(notes)} if notes else {},
            meta={"raw_mentions": [dict(x) for x in (mentions or []) if isinstance(x, dict)]},
            resumed_discussion_snapshot=resumed_snap,
        )
        if resumed_snap is not None:
            turn.discussion_round = int(resumed_snap.get("round") or 0)
            turn.discussion_budget = max(
                int(resumed_snap.get("budget") or self.max_discussion_rounds),
                turn.discussion_round,
            )
            turn.discussion_topic = str(resumed_snap.get("topic") or "")
            turn.discussion_round_statements = list(resumed_snap.get("statements") or [])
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
            "resumed_discussion": resumed_snap is not None,
        }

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
            while q:
                job = q.popleft()
                valid, reason = self._is_job_still_valid(state, job)
                if not valid:
                    self._mark_job_expired(state, job.job_id, reason or "stale_job")
                    continue
                if job.kind not in ("supplement", "abort"):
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
        seen_supplement_seq: int | None = None,
    ) -> dict[str, Any]:
        rid = validate_room_id(room_id)
        mid = validate_member_id(member_id)
        state = self._state(rid)
        clean_job_id = str(job_id or "")
        lead_id = self.resolve_lead_id(rid)
        member = state.members.get(mid)
        if member is not None:
            member.last_heartbeat_at = time.time()

        expired_reason = state.expired_job_ids.get(clean_job_id)
        if clean_job_id and expired_reason:
            state.active_jobs.pop(clean_job_id, None)
            return {
                "ok": True,
                "accepted": False,
                "reason": expired_reason,
                "should_send": False,
                "lead_id": lead_id,
            }

        job = state.active_jobs.pop(clean_job_id, None)
        effective_turn_id = turn_id or (job.turn_id if job is not None else "")
        turn = state.turns.get(effective_turn_id) if effective_turn_id else None
        job_kind = job.kind if job is not None else "user"
        summary_only = bool(job.meta.get("summary_only")) if job is not None else False

        if job is not None and (job.member_id != mid or job.room_id != rid):
            return {
                "ok": True,
                "accepted": False,
                "reason": "job_owner_mismatch",
                "should_send": False,
                "lead_id": lead_id,
            }

        if job_kind == "relay":
            if job is not None and job.meta.get("election_result"):
                self._maybe_dispatch_live_inauguration(
                    state,
                    str(job.meta.get("election_id") or ""),
                    announcer_id=mid,
                    relay_ok=ok,
                )
            return {"ok": True, "accepted": True, "should_send": False, "delivery_mode": "relay_ack", "lead_id": lead_id}

        if job_kind in ("election_speech", "election_vote"):
            return self._handle_election_reply(state, job, mid, member, ok=ok, text=text, error=error)

        if job_kind == "election_inauguration":
            return self._handle_election_inauguration_reply(state, job, mid, member, ok=ok, text=text, error=error)

        if job is None and effective_turn_id.startswith("el_"):
            return {"ok": True, "accepted": False, "reason": "stale_election_job", "should_send": False, "lead_id": lead_id}

        if turn is not None and turn.cancelled:
            return {"ok": True, "accepted": False, "reason": "turn_cancelled", "should_send": False, "lead_id": lead_id}

        # Pre-mutation validation for public discussion jobs: reject same-round late replies after timeout
        # and cross-round late replies BEFORE writing history, consuming tickets, or mutating round state.
        if job_kind == "discuss":
            j_round = int(job.delegation_round or 0) if job is not None else 0
            expected_jid = turn.active_discussion_jobs.get(mid, "") if turn is not None else ""
            if (
                not self._is_turn_live(state, turn)
                or turn is None
                or j_round != turn.discussion_round
                or mid not in turn.active_discussion_targets
                or (expected_jid and expected_jid != clean_job_id)
            ):
                self._mark_job_expired(state, clean_job_id, "stale_discussion_job")
                return {
                    "ok": True,
                    "accepted": False,
                    "reason": "stale_discussion_job",
                    "should_send": False,
                    "lead_id": lead_id,
                }

        if job_kind == "discuss_report":
            j_round = int(job.delegation_round or 0) if job is not None else 0
            if (
                not self._is_turn_live(state, turn)
                or turn is None
                or j_round != turn.discussion_round
                or (turn.active_discuss_report_job_id and turn.active_discuss_report_job_id != clean_job_id)
            ):
                self._mark_job_expired(state, clean_job_id, "stale_discuss_report")
                return {
                    "ok": True,
                    "accepted": False,
                    "reason": "stale_discuss_report",
                    "should_send": False,
                    "lead_id": lead_id,
                }

        # Guard against delivering a stale/partial reply when new user supplements arrived right before reply.
        if (
            seen_supplement_seq is not None
            and ok
            and (text or "").strip()
            and job is not None
            and turn is not None
            and self._is_turn_live(state, turn)
            and job_kind in ("user", "assign", "discuss", "discuss_report", "peer_mention")
        ):
            effective_seen = max(int(job.meta.get("supplement_seq") or 0), int(seen_supplement_seq))
            if turn.supplement_seq > effective_seen:
                missed = [
                    self._format_followup_block(fu, mid)
                    for fu in turn.followups
                    if int(fu.get("supplement_seq") or 0) > effective_seen
                ]
                missed = [m for m in missed if m]
                if missed:
                    state.active_jobs[job.job_id] = job
                    return {
                        "ok": True,
                        "accepted": False,
                        "reason": "unhandled_supplements",
                        "needs_followup_merge": True,
                        "latest_supplement_seq": turn.supplement_seq,
                        "pending_supplements": missed,
                        "should_send": False,
                        "lead_id": lead_id,
                    }

        if member is not None and job is not None and job.context_upto_seq > member.last_seen_seq:
            member.last_seen_seq = job.context_upto_seq

        if job_kind == "report" and turn is not None:
            turn.report_in_flight = False
        if job_kind == "discuss_report" and turn is not None:
            turn.discussion_report_in_flight = False
            if turn.active_discuss_report_job_id == clean_job_id:
                turn.active_discuss_report_job_id = ""
        if job_kind == "peer_mention" and turn is not None and turn.peer_active_target == mid:
            turn.peer_active_target = None

        plan = turn.plan if turn is not None else None
        was_public_lead = bool(plan and plan.is_public and mid == plan.lead_id and job_kind == "user")
        was_public_immediate_non_lead = bool(
            plan and plan.is_public and mid in plan.immediate_ids and mid != plan.lead_id and job_kind == "user"
        )
        display_name = member.display_name if member else mid
        clean_text = (text or "").strip()

        def _settle_lead_if_needed() -> None:
            if turn is not None and was_public_lead and not turn.lead_settled:
                turn.lead_settled = True
                if turn.lead_done_event is not None:
                    turn.lead_done_event.set()

        def _record_delegation_outcome(label: str) -> bool:
            if turn is not None and job_kind == "assign" and mid in turn.active_delegation_targets:
                turn.active_delegation_targets.discard(mid)
                turn.active_delegation_results.append((mid, display_name, label))
                return True
            return False

        def _record_discussion_outcome(label: str) -> bool:
            if turn is not None and job_kind == "discuss" and mid in turn.active_discussion_targets:
                j_round = int(job.delegation_round or 0) if job is not None else 0
                if j_round and j_round != turn.discussion_round:
                    return False
                turn.active_discussion_targets.discard(mid)
                turn.active_discussion_jobs.pop(mid, None)
                turn.active_discussion_results.append((mid, display_name, label))
                return True
            return False

        if not ok or not clean_text:
            if turn is not None:
                if job_kind not in ("report", "discuss_report"):
                    turn.member_states[mid] = "failed" if not ok else "done"
            if not ok and (clean_text or error):
                self.store.append(
                    rid,
                    RoomEvent(
                        room_id=rid,
                        turn_id=effective_turn_id,
                        kind="notice",
                        speaker_id=mid,
                        speaker_name=display_name,
                        role="system",
                        text=f"回复失败：{error or clean_text}",
                        meta={"job_id": job_id, "internal": True},
                    ),
                )
            if job_kind == "discuss_report" and turn is not None and not turn.cancelled and not turn.decision_paused:
                payload = turn.last_discuss_report_payload
                disc_round = int((payload or {}).get("round") or turn.discussion_round or 1)
                if (
                    payload is not None
                    and turn.discuss_report_retry_count < 1
                    and member is not None
                    and member.online
                    and state.active_turn_id == turn.turn_id
                ):
                    turn.discuss_report_retry_count += 1
                    self._enqueue_discuss_report_job(
                        state,
                        turn,
                        member,
                        disc_round=disc_round,
                        results=list(payload.get("results") or []),
                        summary_items=list(payload.get("summary_items") or []),
                        retry_attempt=turn.discuss_report_retry_count,
                    )
                    return {
                        "ok": True,
                        "accepted": False,
                        "reason": "error_retrying" if not ok else "empty_retrying",
                        "retrying": True,
                        "should_send": False,
                        "lead_id": lead_id,
                    }
                # Retry exhausted (or moderator offline): pause explicitly with visible notice + snapshot.
                self._save_discussion_snapshot(state, turn, reason="discuss_report_failed")
                turn.decision_paused = True
                turn.last_discuss_report_payload = None
                fail_kind = f"执行失败（{error}）" if (not ok and error) else ("执行失败" if not ok else "返回空汇总")
                pause_msg = (
                    f"⚠️ 公开讨论第 {disc_round} 轮主持人汇总{fail_kind}（重试后仍未成功），"
                    "已暂停讨论并保存进度快照，等待你的指示。"
                )
                pause_ev = self.store.append(
                    rid,
                    RoomEvent(
                        room_id=rid,
                        turn_id=effective_turn_id,
                        kind="system",
                        speaker_id="system",
                        speaker_name="系统",
                        role="system",
                        text=pause_msg,
                        meta={"job_id": job_id, "discuss_report_paused": True, "discussion_round": disc_round},
                    ),
                )
                ticket = turn.tickets.get(mid)
                group_openid = (
                    (ticket.group_openid if ticket is not None and ticket.group_openid else "")
                    or (member.group_openid if member is not None else "")
                    or (job.group_openid if job is not None else "")
                )
                reply_msg_id = ""
                should_send = False
                delivery_mode = "archived"
                if ticket is not None and ticket.is_valid() and group_openid:
                    ticket.consume()
                    reply_msg_id = ticket.msg_id
                    should_send = True
                    delivery_mode = "direct"
                elif group_openid and self._can_send_active(member):
                    should_send = True
                    delivery_mode = "active"
                return {
                    "ok": True,
                    "accepted": False,
                    "reason": "discuss_report_failed_paused",
                    "paused": True,
                    "seq": pause_ev.seq,
                    "should_send": should_send,
                    "delivery_mode": delivery_mode,
                    "send_text": pause_msg,
                    "reply_msg_id": reply_msg_id,
                    "group_openid": group_openid,
                    "lead_id": lead_id,
                }
            _settle_lead_if_needed()
            if _record_delegation_outcome("失败" if not ok else "空回复") and turn is not None:
                self._maybe_dispatch_report(state, turn)
            if _record_discussion_outcome("失败" if not ok else "空回复") and turn is not None:
                self._maybe_dispatch_discuss_report(state, turn)
            if turn is not None:
                self._dispatch_next_peer_mention(state, turn)
                self._advance_waiting_chain(state, turn)
                self._maybe_dispatch_report(state, turn, force_summary_check=True)
            return {
                "ok": True,
                "accepted": False,
                "reason": "error" if not ok else "empty",
                "should_send": False,
                "lead_id": lead_id,
            }

        may_skip = bool(job.may_skip) if job is not None else False
        if may_skip and is_skip_reply(clean_text):
            ev = self.store.append(
                rid,
                RoomEvent(
                    room_id=rid,
                    turn_id=effective_turn_id,
                    kind="reply",
                    speaker_id=mid,
                    speaker_name=display_name,
                    role="member",
                    text=SKIP_MARKER,
                    meta={"job_id": job_id, "silent": True},
                ),
            )
            if member is not None and ev.seq > member.last_seen_seq:
                member.last_seen_seq = ev.seq
            if turn is not None:
                turn.member_states[mid] = "skipped"
                self._dispatch_next_peer_mention(state, turn)
                self._advance_waiting_chain(state, turn)
                self._maybe_dispatch_report(state, turn, force_summary_check=True)
            return {
                "ok": True,
                "accepted": True,
                "silent": True,
                "seq": ev.seq,
                "event_id": ev.event_id,
                "should_send": False,
                "delivery_mode": "skipped",
                "lead_id": lead_id,
            }

        # Lead-first release gate: hold persistence + QQ delivery for parallel immediate non-lead replies
        # until lead has settled (or timed out) so both RoomStore history and QQ group order keep lead first,
        # and cancelled turns never leave ghost replies in history.
        if (
            turn is not None
            and was_public_immediate_non_lead
            and turn.lead_done_event is not None
            and not turn.lead_settled
            and not self._shutdown
        ):
            try:
                await asyncio.wait_for(turn.lead_done_event.wait(), timeout=self.lead_release_timeout_seconds)
            except asyncio.TimeoutError:
                logger.warning("Lead-first release gate timed out in room=%s turn=%s; releasing %s.", rid, effective_turn_id, mid)
            if turn.cancelled:
                return {"ok": True, "accepted": False, "reason": "turn_cancelled", "should_send": False, "lead_id": lead_id}
            if self.lead_release_grace_seconds > 0 and not self._shutdown:
                await asyncio.sleep(self.lead_release_grace_seconds)
                if turn.cancelled:
                    return {"ok": True, "accepted": False, "reason": "turn_cancelled", "should_send": False, "lead_id": lead_id}

        needs_decision = has_need_decision_marker(clean_text)
        wants_delegate = has_delegate_marker(clean_text)
        wants_discuss = has_discuss_marker(clean_text)
        body_text = clean_text
        if needs_decision:
            body_text = strip_need_decision_marker(body_text)
        if wants_delegate:
            body_text = strip_delegate_marker(body_text)
        if wants_discuss:
            body_text = strip_discuss_marker(body_text)
        send_text = body_text
        if needs_decision:
            send_text = f"{body_text}\n\n{NEED_DECISION_NOTICE}".strip() if body_text else NEED_DECISION_NOTICE
            if turn is not None:
                turn.decision_paused = True
                turn.paused_delegation = None
                turn.paused_discussion = None
                turn.active_discussion_targets.clear()
                for stale_jid in turn.active_discussion_jobs.values():
                    self._mark_job_expired(state, stale_jid, "decision_paused")
                turn.active_discussion_jobs.clear()
                self._cancel_discussion_timeout(turn)
                turn.paused_peer_mentions = None
                turn.peer_queue.clear()

        ev = self.store.append(
            rid,
            RoomEvent(
                room_id=rid,
                turn_id=effective_turn_id,
                kind="reply",
                speaker_id=mid,
                speaker_name=display_name,
                role="lead" if mid == lead_id else "member",
                text=body_text or send_text,
                meta={
                    "job_id": job_id,
                    "needs_decision": needs_decision,
                    "job_kind": job_kind,
                },
            ),
        )
        if job is not None and job.meta.get("inauguration_election_id"):
            self.store.append(
                rid,
                RoomEvent(
                    room_id=rid,
                    turn_id=effective_turn_id,
                    kind="system",
                    speaker_id="system",
                    speaker_name="选举委员会",
                    role="system",
                    text="新任主控已发表就职感言",
                    meta={
                        "inauguration_done": True,
                        "election_id": str(job.meta.get("inauguration_election_id") or ""),
                        "internal": True,
                        "context_exclude": True,
                    },
                ),
            )
        if member is not None:
            if was_public_immediate_non_lead and job is not None and job.context_upto_seq > 0:
                # Concurrent immediate non-lead did not see lead's reply (which landed just before ev.seq),
                # so keep its cursor at context_upto_seq; build_incremental_context skips its own ev.seq.
                if job.context_upto_seq > member.last_seen_seq:
                    member.last_seen_seq = job.context_upto_seq
            elif ev.seq > member.last_seen_seq:
                member.last_seen_seq = ev.seq
        if turn is not None and job_kind not in ("report", "discuss_report"):
            turn.member_states[mid] = "done"
        if turn is not None and job_kind == "discuss_report":
            turn.discuss_report_retry_count = 0
            turn.last_discuss_report_payload = None
        if turn is not None and job_kind in ("discuss", "discuss_report"):
            turn.discussion_round_statements.append(
                {
                    "round": int((job.delegation_round if job is not None else 0) or turn.discussion_round or 1),
                    "member_id": mid,
                    "name": display_name,
                    "summary": _collapse_single_line(body_text or send_text, 220),
                }
            )
            if len(turn.discussion_round_statements) > 24:
                turn.discussion_round_statements = turn.discussion_round_statements[-24:]

        # Moderator-driven public discussion (`[[DISCUSS]]`) vs formal delegation (`[[DELEGATE]]`) vs casual `@name`.
        if (
            turn is not None
            and member is not None
            and mid == lead_id
            and wants_discuss
            and job_kind in ("user", "report", "discuss_report")
            and not summary_only
            and not needs_decision
        ):
            discuss_notice = self._maybe_discuss_from_lead(
                state,
                turn,
                member,
                body_text,
                ev.seq,
                job_kind=job_kind,
                is_public_round=bool(plan and plan.is_public),
            )
            if discuss_notice:
                send_text = f"{send_text}\n\n{discuss_notice}".strip()
        elif (
            turn is not None
            and member is not None
            and mid == lead_id
            and wants_delegate
            and job_kind in ("user", "report", "discuss_report")
            and not summary_only
            and not needs_decision
        ):
            delegate_notice = self._maybe_delegate_from_lead(
                state,
                turn,
                member,
                body_text,
                ev.seq,
                job_kind="report" if job_kind == "discuss_report" else job_kind,
                is_public_round=bool(plan and plan.is_public),
            )
            if delegate_notice:
                send_text = f"{send_text}\n\n{delegate_notice}".strip()
        elif (
            turn is not None
            and member is not None
            and job_kind in ("user", "report", "discuss_report", "peer_mention")
            and not summary_only
            and not needs_decision
        ):
            peer_notice = self._maybe_enqueue_peer_mentions(
                state,
                turn,
                member,
                body_text,
                ev.seq,
            )
            if peer_notice:
                send_text = f"{send_text}\n\n{peer_notice}".strip()

        _settle_lead_if_needed()

        # Resolve ticket-holder projection BEFORE dispatching the final delegation report so
        # `relay_mode="summary"` items are already buffered when lead's report prompt is built.
        ticket = turn.tickets.get(mid) if turn is not None else None
        group_openid = (
            (ticket.group_openid if ticket is not None and ticket.group_openid else "")
            or (member.group_openid if member is not None else "")
            or (job.group_openid if job is not None else "")
        )
        reply_msg_id = ""
        should_send = False
        delivery_mode = "archived"

        if ticket is not None and ticket.is_valid() and group_openid:
            ticket.consume()
            reply_msg_id = ticket.msg_id
            should_send = True
            delivery_mode = "direct"
        elif group_openid and self._can_send_active(member):
            reply_msg_id = ""
            should_send = True
            delivery_mode = "active"
        elif turn is not None and mid != lead_id:
            rmode = (member.relay_mode if member is not None else "summary").strip().lower()
            if rmode == "relay" and lead_id:
                lead_member = state.members.get(lead_id)
                lead_ticket = turn.tickets.get(lead_id)
                lead_group = (
                    (lead_ticket.group_openid if lead_ticket and lead_ticket.group_openid else "")
                    or (lead_member.group_openid if lead_member else "")
                )
                has_lead_ticket = lead_ticket is not None and lead_ticket.is_valid()
                if lead_member is not None and lead_member.online and lead_group and (has_lead_ticket or self._can_send_active(lead_member)):
                    relay_reply_msg_id = ""
                    if has_lead_ticket and lead_ticket is not None:
                        lead_ticket.consume()
                        relay_reply_msg_id = lead_ticket.msg_id
                    relay_job = DispatchJob(
                        job_id=f"j_{uuid.uuid4().hex[:12]}",
                        room_id=rid,
                        turn_id=turn.turn_id,
                        member_id=lead_id,
                        kind="relay",
                        sender_name=turn.sender_name,
                        sender_openid=turn.sender_openid,
                        group_openid=lead_group,
                        reply_msg_id=relay_reply_msg_id,
                        is_lead=True,
                        relay_from_name=display_name,
                        relay_text=f"【{display_name}】\n{send_text}",
                        meta={"source_seq": ev.seq, "source_member_id": mid},
                    )
                    self._enqueue_job(state, relay_job)
                    delivery_mode = "relay"
                else:
                    delivery_mode = "archived"
            elif rmode == "summary":
                turn.pending_summary_items.append((display_name, send_text))
                delivery_mode = "summary"
            elif rmode == "off":
                delivery_mode = "off"

        if _record_delegation_outcome("完成") and turn is not None:
            self._maybe_dispatch_report(state, turn)
        if _record_discussion_outcome("完成") and turn is not None:
            self._maybe_dispatch_discuss_report(state, turn)
        if turn is not None:
            self._dispatch_next_peer_mention(state, turn)
            self._advance_waiting_chain(state, turn)
            self._maybe_dispatch_report(state, turn, force_summary_check=True)
            if turn.is_independent and not self._is_turn_busy(state, turn):
                state.independent_turn_ids.discard(turn.turn_id)

        return {
            "ok": True,
            "accepted": True,
            "seq": ev.seq,
            "event_id": ev.event_id,
            "lead_id": lead_id,
            "needs_decision": needs_decision,
            "should_send": should_send,
            "delivery_mode": delivery_mode,
            "send_text": send_text,
            "reply_msg_id": reply_msg_id,
            "group_openid": group_openid,
        }

    def control(
        self,
        room_id: str,
        *,
        action: str,
        member_id: str = "",
        force: bool = False,
        target: str = "",
        live: bool | None = None,
        msg_id: str = "",
        group_openid: str = "",
        sender_openid: str = "",
        event_id: str = "",
        uses_left: int = 5,
        seq: int = 0,
        qq_msg_id: str = "",
        qq_msg_idx: str = "",
    ) -> dict[str, Any]:
        rid = validate_room_id(room_id)
        state = self._state(rid)
        act = (action or "").strip().lower()
        if act in ("stop", "clear", "cancel"):
            if act == "clear":
                state.discussion_snapshot = None
            aborted_active = sum(
                1
                for aj in state.active_jobs.values()
                if aj.kind not in ("relay", "abort", "supplement")
            )
            dropped = self._cancel_active_turn(
                state,
                reason=f"control:{act}",
                notify_active_abort=True,
                cancel_independent=True,
            )
            cancelled_el = self._cancel_active_election(state, reason="stop")
            return {
                "ok": True,
                "room_id": rid,
                "action": "stop",
                "dropped_jobs": dropped,
                "aborted_jobs": aborted_active,
                "election_cancelled": cancelled_el,
                "has_discussion_snapshot": state.discussion_snapshot is not None,
            }
        if act == "record_sent_msg":
            clean_qid = str(qq_msg_id or msg_id or "").strip()
            clean_qidx = str(qq_msg_idx or "").strip()
            target_seq = int(seq or 0)
            if not (clean_qid or clean_qidx) or target_seq <= 0:
                return {"ok": False, "room_id": rid, "action": "record_sent_msg"}
            matched_ev: RoomEvent | None = None
            for ev in reversed(self.store.tail(rid, limit=60)):
                if ev.seq == target_seq:
                    matched_ev = ev
                    break
            if matched_ev is None:
                return {"ok": False, "room_id": rid, "action": "record_sent_msg", "reason": "seq_not_found"}
            self._index_qq_message(
                state,
                seq=matched_ev.seq,
                author=matched_ev.speaker_name or matched_ev.speaker_id,
                text=matched_ev.text,
                msg_id=clean_qid,
                msg_idx=clean_qidx,
            )
            return {"ok": True, "room_id": rid, "action": "record_sent_msg", "seq": matched_ev.seq}
        if act == "deposit_ticket":
            return self.deposit_ticket(
                rid,
                member_id=member_id,
                msg_id=msg_id,
                group_openid=group_openid,
                sender_openid=sender_openid,
                event_id=event_id,
                uses_left=uses_left,
            )
        if act == "elect":
            if msg_id and member_id:
                self.deposit_ticket(
                    rid,
                    member_id=member_id,
                    msg_id=msg_id,
                    group_openid=group_openid,
                    sender_openid=sender_openid,
                    event_id=event_id,
                    uses_left=uses_left,
                )
            return self.start_election(rid, reason="manual", force=force, live=live)
        if act == "set_lead":
            clean_target = (target or "").strip()
            if not clean_target:
                return {"ok": False, "room_id": rid, "message": "⚠️ 请指定要任命的成员名字或 ID（例如 /room lead Gemini）。"}
            matched = match_member_by_name(clean_target, list(state.members.values()))
            if matched is None:
                avail = "、".join(m.display_name for m in state.members.values()) or "无"
                return {"ok": False, "room_id": rid, "message": f"⚠️ 未找到成员「{clean_target}」（已知成员：{avail}）。"}
            prev_id = self.resolve_lead_id(rid)
            prev_name = state.members[prev_id].display_name if (prev_id and prev_id in state.members) else (prev_id or "")
            self._cancel_active_election(state, reason="manual_appoint")
            self.store.append(
                rid,
                RoomEvent(
                    room_id=rid,
                    kind="lead_changed",
                    speaker_id="system",
                    speaker_name="系统",
                    role="system",
                    text=f"群主已任命「{matched.display_name}」为现任主控。",
                    meta={
                        "reason": "manual_appoint",
                        "prev_lead_id": prev_id or "",
                        "prev_lead_name": prev_name,
                        "new_lead_id": matched.member_id,
                        "new_lead_name": matched.display_name,
                        "inauguration_pending": False,
                    },
                ),
            )
            return {
                "ok": True,
                "room_id": rid,
                "action": "set_lead",
                "lead_id": matched.member_id,
                "message": f"👑 已任命「{matched.display_name}」（{matched.member_id}）为现任主控！",
            }
        if act == "continue":
            turn = state.turns.get(state.active_turn_id) if state.active_turn_id else None
            if (
                turn is None
                or turn.cancelled
                or (
                    turn.paused_delegation is None
                    and turn.paused_discussion is None
                    and turn.paused_peer_mentions is None
                )
            ):
                return {"ok": False, "room_id": rid, "action": "continue", "message": "当前没有等待续杯的分派、讨论或接龙任务。"}
            if turn.paused_delegation is not None:
                if turn.delegation_budget >= self.max_delegation_hard_cap:
                    return {
                        "ok": False,
                        "room_id": rid,
                        "action": "continue",
                        "message": f"⏹️ 已达自动分派硬上限（{self.max_delegation_hard_cap} 轮），无法继续续杯。",
                    }
                turn.delegation_budget = min(self.max_delegation_hard_cap, turn.delegation_budget + 2)
                paused = turn.paused_delegation
                turn.paused_delegation = None
                targets = [str(t) for t in (paused.get("targets") or []) if str(t) in state.members and state.members[str(t)].online]
                takeover_ids = {str(t) for t in (paused.get("takeover_ids") or [])}
                next_round = int(paused.get("next_round") or (turn.delegation_round + 1))
                if not targets:
                    return {"ok": False, "room_id": rid, "action": "continue", "message": "⚠️ 等待续杯的目标成员当前均不在线。"}
                self._dispatch_delegation_round(
                    state,
                    turn,
                    targets=targets,
                    next_round=next_round,
                    source_text=str(paused.get("source_text") or ""),
                    takeover_ids=takeover_ids,
                )
                self._advance_waiting_chain(state, turn)
                return {
                    "ok": True,
                    "room_id": rid,
                    "action": "continue",
                    "mode": "delegation",
                    "new_budget": turn.delegation_budget,
                    "round": next_round,
                    "targets": targets,
                    "message": (
                        f"▶️ 已续杯 2 轮（当前上限 {turn.delegation_budget}/{self.max_delegation_hard_cap} 轮），"
                        f"正在继续派发第 {next_round} 轮任务…"
                    ),
                }

            if turn.paused_discussion is not None:
                if turn.discussion_budget >= self.max_discussion_hard_cap:
                    return {
                        "ok": False,
                        "room_id": rid,
                        "action": "continue",
                        "message": f"⏹️ 已达公开讨论硬上限（{self.max_discussion_hard_cap} 轮），无法继续续杯。",
                    }
                turn.discussion_budget = min(self.max_discussion_hard_cap, turn.discussion_budget + 4)
                paused_disc = turn.paused_discussion
                turn.paused_discussion = None
                targets = [
                    str(t)
                    for t in (paused_disc.get("targets") or [])
                    if str(t) in state.members and state.members[str(t)].online
                ]
                takeover_ids = {str(t) for t in (paused_disc.get("takeover_ids") or [])}
                next_round = int(paused_disc.get("next_round") or (turn.discussion_round + 1))
                if not targets:
                    return {"ok": False, "room_id": rid, "action": "continue", "message": "⚠️ 等待续杯的讨论成员当前均不在线。"}
                self._dispatch_discussion_round(
                    state,
                    turn,
                    targets=targets,
                    next_round=next_round,
                    source_text=str(paused_disc.get("source_text") or ""),
                    takeover_ids=takeover_ids,
                )
                self._advance_waiting_chain(state, turn)
                return {
                    "ok": True,
                    "room_id": rid,
                    "action": "continue",
                    "mode": "discussion",
                    "new_budget": turn.discussion_budget,
                    "round": next_round,
                    "targets": targets,
                    "message": (
                        f"▶️ 已续杯 4 轮公开讨论（当前上限 {turn.discussion_budget}/{self.max_discussion_hard_cap} 轮），"
                        f"正在继续推进第 {next_round} 轮讨论…"
                    ),
                }

            if turn.peer_hop_budget >= self.max_peer_hops_hard_cap:
                return {
                    "ok": False,
                    "room_id": rid,
                    "action": "continue",
                    "message": f"⏹️ 已达互 @ 接龙硬上限（{self.max_peer_hops_hard_cap} 跳），无法继续续杯。",
                }
            turn.peer_hop_budget = min(self.max_peer_hops_hard_cap, turn.peer_hop_budget + 3)
            turn.peer_mention_counts.clear()
            paused_peer = turn.paused_peer_mentions or {}
            turn.paused_peer_mentions = None
            queued_ids = {str(item.get("target_id") or "") for item in turn.peer_queue}
            targets = [
                str(t)
                for t in (paused_peer.get("targets") or [])
                if str(t) in state.members and state.members[str(t)].online and str(t) not in queued_ids
            ]
            if not targets:
                return {"ok": False, "room_id": rid, "action": "continue", "message": "⚠️ 等待续杯的目标成员当前均不在线。"}
            for tid in targets:
                turn.peer_queue.append(
                    {
                        "target_id": tid,
                        "source_member_id": str(paused_peer.get("source_member_id") or ""),
                        "source_name": str(paused_peer.get("source_name") or ""),
                        "source_text": str(paused_peer.get("source_text") or ""),
                        "source_seq": int(paused_peer.get("source_seq") or 0),
                    }
                )
            self._dispatch_next_peer_mention(state, turn)
            return {
                "ok": True,
                "room_id": rid,
                "action": "continue",
                "mode": "peer_mention",
                "new_budget": turn.peer_hop_budget,
                "targets": targets,
                "message": (
                    f"▶️ 已续杯 3 跳互 @ 接龙（当前上限 {turn.peer_hop_budget}/{self.max_peer_hops_hard_cap} 跳），"
                    "正在继续接力…"
                ),
            }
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
        active_turn = state.turns.get(state.active_turn_id) if (state and state.active_turn_id) else None
        return {
            "ok": True,
            "room_id": rid,
            "last_seq": self.store.last_seq(rid),
            "event_count": self.store.count(rid),
            "persisted_lead_id": self.store.current_lead_id(rid),
            "lead_id": self.resolve_lead_id(rid),
            "active_turn_id": state.active_turn_id if state else None,
            "delegation_round": active_turn.delegation_round if active_turn else 0,
            "delegation_budget": active_turn.delegation_budget if active_turn else self.max_delegation_rounds,
            "paused_delegation": bool(active_turn and active_turn.paused_delegation is not None),
            "discussion_round": active_turn.discussion_round if active_turn else 0,
            "discussion_budget": active_turn.discussion_budget if active_turn else self.max_discussion_rounds,
            "paused_discussion": bool(active_turn and active_turn.paused_discussion is not None),
            "has_discussion_snapshot": bool(state and state.discussion_snapshot is not None),
            "peer_hops_used": active_turn.peer_hops_used if active_turn else 0,
            "peer_hop_budget": active_turn.peer_hop_budget if active_turn else self.max_peer_hops,
            "paused_peer_mentions": bool(active_turn and active_turn.paused_peer_mentions is not None),
            "decision_paused": bool(active_turn and active_turn.decision_paused),
            "pending_inauguration": self.store.pending_inauguration(rid) is not None,
            "election": state.active_election.to_status_dict() if (state and state.active_election and state.active_election.phase in ("speech", "vote")) else None,
            "pending_jobs": pending_count,
            "active_jobs": len(state.active_jobs) if state else 0,
            "members": members,
        }

    def find_restart_blocker(self) -> str | None:
        """Return a human-readable reason if any room has in-flight/queued jobs or an active election."""
        for rid, state in self._rooms.items():
            if state.active_jobs:
                return f"房间 {rid} 有 {len(state.active_jobs)} 个进行中的群聊任务"
            pending = sum(len(q) for q in state.pending_jobs.values())
            if pending > 0:
                return f"房间 {rid} 有 {pending} 条待派发群聊任务"
            el = state.active_election
            if el is not None and el.phase in ("speech", "vote"):
                return f"房间 {rid} 正在进行主控选举"
        return None
