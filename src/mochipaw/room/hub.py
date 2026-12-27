from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import secrets
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import parse_qs, unquote, urlsplit

from mochipaw.room.election import (
    ElectionState,
    build_inauguration_hint,
    build_live_inauguration_prompt,
    build_speech_prompt,
    build_vote_prompt,
    format_tally_text,
    match_member_by_name,
    parse_vote_target,
    tally_votes,
)
from mochipaw.room.models import (
    DispatchJob,
    RoomEvent,
    RoomMember,
    TurnTicket,
    utf8_truncate,
    validate_member_id,
    validate_room_id,
)
from mochipaw.room.scheduler import TurnPlan, draw_waiting_order, plan_turn
from mochipaw.room.store import RoomStore
from mochipaw.room.valves import (
    DELEGATE_MARKER,
    DISCUSS_MARKER,
    NEED_DECISION_MARKER,
    NEED_DECISION_NOTICE,
    SKIP_MARKER,
    extract_mentioned_member_ids,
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

_MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
_PUBLIC_CONTEXT_KINDS = frozenset({"user", "reply", "lead_changed"})
_ROOM_ROUTE_RE = re.compile(r"^/v1/rooms/([^/]+)/([a-z]+)$")
_INBOUND_ATT_NOTE_RE = re.compile(r"\[用户附带(图片|普通)文件:\s*([^\]]+)\]")
_RESUME_DISCUSSION_RE = re.compile(
    r"^(?:(?:请|麻烦|帮忙|咱们|我们)\s*)?(?:继续|接着|恢复)(?:刚才|刚刚|之前|上次|前面)?(?:的)?(?:那场|那个|这轮|这个)?(?:公开)?讨论[\s。！!？?～~,.，]*$"
)


def is_resume_discussion_request(text: str) -> bool:
    """Return True when the user explicitly asks to resume an interrupted public discussion."""
    clean = strip_qq_mention_tags(text or "", replace_bot_names=False)
    clean = re.sub(r"^(?:@\S+\s+)+", "", clean).strip()
    if not clean or clean.startswith("/"):
        return False
    return bool(_RESUME_DISCUSSION_RE.fullmatch(clean))


def _collapse_single_line(text: str, max_bytes: int = 180) -> str:
    flat = " ".join((text or "").replace("\r", " ").replace("\n", " ").split())
    return utf8_truncate(flat, max_bytes)


def _format_bytes_short(size_bytes: int) -> str:
    n = max(0, int(size_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def _build_expired_attachment_placeholder(
    raw_path: str,
    kind_lbl: str,
    inner_text: str,
    att_meta: list[dict[str, Any]],
) -> str:
    m_fn = re.search(r"文件名:\s*([^，）\]]+)", inner_text)
    filename = (m_fn.group(1).strip() if m_fn else "") or Path(raw_path).name or "未命名附件"
    matched_att: dict[str, Any] | None = None
    for item in att_meta:
        if not isinstance(item, dict):
            continue
        item_fn = str(item.get("filename") or "").strip()
        if item_fn and (item_fn == filename or raw_path.endswith(item_fn)):
            matched_att = item
            break
    if matched_att is None and len(att_meta) == 1 and isinstance(att_meta[0], dict):
        matched_att = att_meta[0]

    details: list[str] = []
    if matched_att is not None:
        ctype = str(matched_att.get("content_type") or "").strip()
        kind_val = str(matched_att.get("kind") or "").strip()
        if ctype:
            details.append(ctype)
        elif Path(filename).suffix:
            details.append(Path(filename).suffix.lower())
        elif kind_val:
            details.append(kind_val)
        try:
            sz = int(matched_att.get("size_bytes") or matched_att.get("size") or 0)
        except (TypeError, ValueError):
            sz = 0
        if sz > 0:
            details.append(_format_bytes_short(sz))
        summary = str(matched_att.get("summary") or matched_att.get("ocr") or "").strip()
        if summary:
            details.append(f"摘要: {utf8_truncate(summary, 120)}")
    else:
        ext = Path(filename).suffix.lower()
        details.append(ext or ("图片" if kind_lbl == "图片" else "文件"))
        m_sz = re.search(r"大小:\s*([^，）\]]+)", inner_text)
        if m_sz:
            details.append(m_sz.group(1).strip())

    detail_str = "，".join(d for d in details if d)
    if detail_str:
        return f"[历史附件已过期清理: {filename}（{detail_str}）]"
    return f"[历史附件已过期清理: {filename}]"


def _replace_expired_attachment_refs(text: str, meta: dict[str, Any] | None = None) -> str:
    """Replace missing inbound-attachment file paths in replayed history with safe metadata placeholders."""
    raw = (text or "").strip()
    att_meta = [a for a in ((meta or {}).get("attachments") or []) if isinstance(a, dict)]

    def _sub(match: re.Match[str]) -> str:
        kind_lbl = match.group(1)
        inner = match.group(2)
        raw_path = inner.split("（", 1)[0].split("，", 1)[0].strip()
        if raw_path:
            try:
                if Path(raw_path).is_file():
                    return match.group(0)
            except OSError:
                pass
        return _build_expired_attachment_placeholder(raw_path, kind_lbl, inner, att_meta)

    rendered = _INBOUND_ATT_NOTE_RE.sub(_sub, raw) if "[用户附带" in raw else raw

    # When text + attachment were sent together, `ev.text` holds only the text while `meta.attachment_notes`
    # holds the paths; surface expired placeholders on history replay so AI still knows an attachment existed.
    if "[用户附带" not in raw and meta:
        notes = [str(n) for n in (meta.get("attachment_notes") or []) if str(n).strip()]
        expired_notes: list[str] = []
        for note in notes:
            m = _INBOUND_ATT_NOTE_RE.search(note)
            if not m:
                continue
            raw_path = m.group(2).split("（", 1)[0].split("，", 1)[0].strip()
            exists = False
            if raw_path:
                try:
                    exists = Path(raw_path).is_file()
                except OSError:
                    exists = False
            if not exists:
                expired_notes.append(_build_expired_attachment_placeholder(raw_path, m.group(1), m.group(2), att_meta))
        if expired_notes:
            suffix = " ".join(expired_notes)
            rendered = f"{rendered} {suffix}".strip() if rendered else suffix
    return rendered


def _normalize_text_fingerprint(text: str) -> str:
    tagless = strip_qq_mention_tags(text, replace_bot_names=False)
    return re.sub(r"\s+", " ", tagless).strip()


def _format_ts_prefix(ts: float | None) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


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
    if items:
        items.sort()
        return "a:" + json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    if "<@" in (text or "") and ">" in (text or ""):
        return "m:__mention_only__"
    return ""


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
    created_wall_ts: float = field(default_factory=time.time)
    tickets: dict[str, TurnTicket] = field(default_factory=dict)
    explicit_mention_ids: set[str] = field(default_factory=set)
    explicit_mention_labels: list[str] = field(default_factory=list)
    quote: dict[str, str] | None = None
    followups: list[dict[str, Any]] = field(default_factory=list)
    supplement_seq: int = 0
    discussion_supplements: list[dict[str, Any]] = field(default_factory=list)
    is_independent: bool = False
    attachment_notes: list[str] = field(default_factory=list)
    member_attachment_notes: dict[str, list[str]] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    coalesce_task: asyncio.Task[None] | None = None
    locked: bool = False
    cancelled: bool = False
    plan: TurnPlan | None = None
    member_states: dict[str, str] = field(default_factory=dict)
    slot_jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    lead_done_event: asyncio.Event | None = None
    lead_settled: bool = False
    decision_paused: bool = False
    delegation_round: int = 0
    delegation_budget: int = 0
    active_delegation_targets: set[str] = field(default_factory=set)
    active_delegation_results: list[tuple[str, str, str]] = field(default_factory=list)
    paused_delegation: dict[str, Any] | None = None
    peer_hops_used: int = 0
    peer_hop_budget: int = 0
    peer_mention_counts: dict[str, int] = field(default_factory=dict)
    peer_queue: deque[dict[str, Any]] = field(default_factory=deque)
    peer_active_target: str | None = None
    paused_peer_mentions: dict[str, Any] | None = None
    discussion_round: int = 0
    discussion_budget: int = 0
    discussion_topic: str = ""
    active_discussion_targets: set[str] = field(default_factory=set)
    active_discussion_jobs: dict[str, str] = field(default_factory=dict)
    active_discussion_results: list[tuple[str, str, str]] = field(default_factory=list)
    discussion_round_statements: list[dict[str, Any]] = field(default_factory=list)
    paused_discussion: dict[str, Any] | None = None
    discussion_timeout_task: asyncio.Task[None] | None = None
    discussion_report_dispatched_round: int = 0
    discussion_report_in_flight: bool = False
    active_discuss_report_job_id: str = ""
    discuss_report_retry_count: int = 0
    last_discuss_report_payload: dict[str, Any] | None = None
    resumed_discussion_snapshot: dict[str, Any] | None = None
    pending_summary_items: list[tuple[str, str]] = field(default_factory=list)
    report_in_flight: bool = False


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
    independent_turn_ids: set[str] = field(default_factory=set)
    active_jobs: dict[str, DispatchJob] = field(default_factory=dict)  # job_id -> DispatchJob
    expired_job_ids: OrderedDict[str, str] = field(default_factory=OrderedDict)  # job_id -> reason
    qq_msg_index: OrderedDict[str, dict[str, Any]] = field(default_factory=OrderedDict)  # id:/idx: -> event ref
    discussion_snapshot: dict[str, Any] | None = None
    active_election: ElectionState | None = None
    deposited_tickets: dict[str, TurnTicket] = field(default_factory=dict)  # member_id -> recent command ticket
    pending_live_inauguration: dict[str, Any] | None = None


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

    @staticmethod
    def _cancel_discussion_timeout(turn: _TurnState) -> None:
        if turn.discussion_timeout_task is not None and not turn.discussion_timeout_task.done():
            turn.discussion_timeout_task.cancel()
        turn.discussion_timeout_task = None

    @staticmethod
    def _mark_job_expired(state: _RoomState, job_id: str, reason: str) -> None:
        jid = str(job_id or "").strip()
        if not jid:
            return
        state.expired_job_ids[jid] = reason
        state.expired_job_ids.move_to_end(jid)
        while len(state.expired_job_ids) > 256:
            state.expired_job_ids.popitem(last=False)

    @staticmethod
    def _index_qq_message(
        state: _RoomState,
        *,
        seq: int,
        author: str,
        text: str,
        msg_id: str = "",
        msg_idx: str = "",
    ) -> None:
        clean_author = str(author or "").strip()
        clean_text = _collapse_single_line(text, 200)
        if not clean_text:
            return
        entry = {"seq": int(seq or 0), "author": clean_author, "text": clean_text}
        for prefix, raw_val in (("id:", msg_id), ("idx:", msg_idx)):
            val = str(raw_val or "").strip()
            if not val:
                continue
            key = f"{prefix}{val}"
            state.qq_msg_index[key] = entry
            state.qq_msg_index.move_to_end(key)
        while len(state.qq_msg_index) > 512:
            state.qq_msg_index.popitem(last=False)

    def _resolve_quote_context(
        self,
        state: _RoomState,
        *,
        ref_msg_id: str = "",
        ref_msg_idx: str = "",
        ref_content: str = "",
        ref_author: str = "",
    ) -> dict[str, str] | None:
        clean_rid = str(ref_msg_id or "").strip()
        clean_ridx = str(ref_msg_idx or "").strip()
        if clean_rid:
            hit = state.qq_msg_index.get(f"id:{clean_rid}")
            if hit:
                return {"author": str(hit.get("author") or ""), "text": str(hit.get("text") or ""), "source": "room_index"}
        if clean_ridx:
            hit = state.qq_msg_index.get(f"idx:{clean_ridx}")
            if hit:
                return {"author": str(hit.get("author") or ""), "text": str(hit.get("text") or ""), "source": "room_index"}
        if clean_rid or clean_ridx:
            for ev in reversed(self.store.tail(state.room_id, limit=200)):
                meta = ev.meta if isinstance(ev.meta, dict) else {}
                ev_ids = {str(meta.get("msg_id") or "").strip()} | {
                    str(x or "").strip() for x in (meta.get("qq_msg_ids") or [])
                }
                ev_idxs = {str(meta.get("msg_idx") or "").strip()} | {
                    str(x or "").strip() for x in (meta.get("qq_msg_idxs") or [])
                }
                ev_ids.discard("")
                ev_idxs.discard("")
                if (clean_rid and clean_rid in ev_ids) or (clean_ridx and clean_ridx in ev_idxs):
                    snippet = _collapse_single_line(ev.text, 180)
                    if snippet:
                        return {
                            "author": str(ev.speaker_name or ev.speaker_id or "").strip(),
                            "text": snippet,
                            "source": "room_store",
                        }
        clean_content = _collapse_single_line(ref_content, 180)
        if clean_content:
            return {
                "author": str(ref_author or "").strip(),
                "text": clean_content,
                "source": "event_payload",
            }
        return None

    def _is_turn_live(self, state: _RoomState, turn: _TurnState | None) -> bool:
        if turn is None or turn.cancelled:
            return False
        return state.active_turn_id == turn.turn_id or turn.turn_id in state.independent_turn_ids

    def _is_turn_busy(self, state: _RoomState, turn: _TurnState | None) -> bool:
        if turn is None or turn.cancelled or turn.decision_paused:
            return False
        if not turn.locked:
            return True
        tid = turn.turn_id
        if any(j.turn_id == tid for j in state.active_jobs.values()):
            return True
        if any(j.turn_id == tid for q in state.pending_jobs.values() for j in q):
            return True
        if (
            turn.active_discussion_targets
            or turn.discussion_report_in_flight
            or turn.active_delegation_targets
            or turn.report_in_flight
            or turn.peer_queue
            or turn.peer_active_target is not None
        ):
            return True
        if any(st in ("queued", "dispatched", "peer_queued") for st in turn.member_states.values()):
            return True
        return False

    def _busy_member_ids_for_turn(self, state: _RoomState, turn: _TurnState) -> set[str]:
        tid = turn.turn_id
        busy: set[str] = set()
        for j in state.active_jobs.values():
            if j.turn_id == tid:
                busy.add(j.member_id)
        for mid, q in state.pending_jobs.items():
            if any(j.turn_id == tid for j in q):
                busy.add(mid)
        busy.update(turn.active_discussion_targets)
        busy.update(turn.active_delegation_targets)
        if turn.peer_active_target:
            busy.add(turn.peer_active_target)
        for item in turn.peer_queue:
            target_id = str(item.get("target_id") or "")
            if target_id:
                busy.add(target_id)
        for mid, st in turn.member_states.items():
            if st in ("queued", "dispatched", "peer_queued"):
                busy.add(mid)
        if turn.discussion_report_in_flight or turn.report_in_flight:
            lead_id = self.resolve_lead_id(state.room_id)
            if lead_id:
                busy.add(lead_id)
        if not turn.locked:
            busy.update(turn.explicit_mention_ids)
        return busy

    @staticmethod
    def _format_followup_block(entry: dict[str, Any], member_id: str) -> str:
        lines: list[str] = []
        ts_str = _format_ts_prefix(entry.get("ts"))
        sender_name = str(entry.get("sender_name") or "群成员").strip() or "群成员"
        sender_tag = f"{ts_str} {sender_name}" if ts_str else sender_name
        mention_labels = [str(x) for x in (entry.get("explicit_mention_labels") or []) if str(x)]
        if mention_labels:
            sender_tag = f"{sender_tag} -> {', '.join(mention_labels)}"
        quote = entry.get("quote")
        if isinstance(quote, dict) and str(quote.get("text") or "").strip():
            q_author = str(quote.get("author") or "").strip()
            q_text = str(quote.get("text") or "").strip()
            lines.append(f'[引用 {q_author}: "{q_text}"]' if q_author else f'[引用: "{q_text}"]')
        text = str(entry.get("text") or "").strip()
        per_member = entry.get("member_attachment_notes") or {}
        notes = list(per_member.get(member_id) or entry.get("attachment_notes") or [])
        if text:
            lines.append(f"[{sender_tag}] {text}")
        elif notes:
            lines.append(f"[{sender_tag}]")
        if notes:
            lines.extend(notes)
        return "\n".join(lines).strip()

    def _is_job_still_valid(self, state: _RoomState, job: DispatchJob) -> tuple[bool, str]:
        if job.job_id in state.expired_job_ids:
            return False, state.expired_job_ids[job.job_id]
        if job.kind in ("relay", "abort"):
            return True, ""
        if job.kind == "supplement":
            target_jid = str(job.meta.get("target_job_id") or "").strip()
            if target_jid and target_jid not in state.active_jobs:
                return False, "supplement_target_finished"
            turn = state.turns.get(job.turn_id)
            if not self._is_turn_live(state, turn):
                return False, "turn_cancelled"
            return True, ""
        if job.kind in ("election_speech", "election_vote"):
            el = state.active_election
            if el is None or el.election_id != str(job.meta.get("election_id") or ""):
                return False, "stale_election_job"
            return True, ""
        if job.kind == "election_inauguration":
            return True, ""
        turn = state.turns.get(job.turn_id)
        if not self._is_turn_live(state, turn):
            return False, "turn_cancelled"
        assert turn is not None
        if job.kind == "discuss":
            j_round = int(job.delegation_round or 0)
            if j_round != turn.discussion_round:
                return False, "stale_discussion_job"
            if job.member_id not in turn.active_discussion_targets:
                return False, "stale_discussion_job"
            expected_jid = turn.active_discussion_jobs.get(job.member_id, "")
            if expected_jid and expected_jid != job.job_id:
                return False, "stale_discussion_job"
        elif job.kind == "discuss_report":
            j_round = int(job.delegation_round or 0)
            if j_round != turn.discussion_round:
                return False, "stale_discuss_report"
            if turn.active_discuss_report_job_id and turn.active_discuss_report_job_id != job.job_id:
                return False, "stale_discuss_report"
        return True, ""

    def _prune_member_stale_jobs(self, state: _RoomState, member_id: str) -> int:
        q = state.pending_jobs.get(member_id)
        if not q:
            return 0
        kept: deque[DispatchJob] = deque()
        dropped = 0
        for j in q:
            valid, reason = self._is_job_still_valid(state, j)
            if valid:
                kept.append(j)
            else:
                self._mark_job_expired(state, j.job_id, reason or "stale_job")
                dropped += 1
        if dropped:
            q.clear()
            q.extend(kept)
        return dropped

    def _save_discussion_snapshot(self, state: _RoomState, turn: _TurnState, *, reason: str) -> dict[str, Any] | None:
        has_active_discussion = turn.discussion_round > 0 and (
            bool(turn.active_discussion_targets)
            or turn.discussion_report_in_flight
            or turn.paused_discussion is not None
            or bool(turn.active_discussion_results)
            or bool(turn.discussion_round_statements)
            or bool(turn.discussion_topic)
        )
        if not has_active_discussion:
            return None
        pending_members: list[dict[str, str]] = []
        for mid in sorted(turn.active_discussion_targets):
            mem = state.members.get(mid)
            pending_members.append({"member_id": mid, "name": mem.display_name if mem else mid})
        snap: dict[str, Any] = {
            "room_id": state.room_id,
            "source_turn_id": turn.turn_id,
            "topic": _collapse_single_line(turn.discussion_topic or turn.user_text, 400),
            "round": int(turn.discussion_round),
            "budget": int(turn.discussion_budget or self.max_discussion_rounds),
            "statements": list(turn.discussion_round_statements[-12:]),
            "pending_members": pending_members,
            "reason": reason,
            "interrupted_at": time.time(),
        }
        state.discussion_snapshot = snap
        self.store.append(
            state.room_id,
            RoomEvent(
                room_id=state.room_id,
                turn_id=turn.turn_id,
                kind="notice",
                speaker_id="system",
                speaker_name="系统",
                role="system",
                text=f"公开讨论第 {snap['round']}/{snap['budget']} 轮已中断并保存快照（未发言：{len(pending_members)} 人）。",
                meta={"internal": True, "context_exclude": True, "discussion_snapshot_saved": True, "reason": reason},
            ),
        )
        return snap

    def _format_room_state_header(self, state: _RoomState, member: RoomMember, *, lead_id: str | None) -> str:
        online = [m for m in state.members.values() if m.online]
        lead_member = state.members.get(lead_id) if lead_id else None
        lead_name = lead_member.display_name if lead_member is not None else (lead_id or "无")
        self_role = "主控" if (lead_id and member.member_id == lead_id) else "成员"
        roster_parts: list[str] = []
        for m in online:
            if lead_id and m.member_id == lead_id:
                roster_parts.append(f"{m.display_name}(主控)")
            else:
                roster_parts.append(m.display_name)
        roster_str = ", ".join(roster_parts) if roster_parts else member.display_name
        return f"[房间状态: 主控={lead_name} | 你={member.display_name}({self_role}) | 在线={roster_str}]"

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

    def _cancel_active_turn(
        self,
        state: _RoomState,
        *,
        reason: str = "stop",
        notify_active_abort: bool = False,
        cancel_independent: bool = False,
    ) -> int:
        cleared = 0
        abort_targets: list[tuple[str, str]] = []  # (member_id, turn_id)
        cancel_tids: set[str] = set()
        if state.active_turn_id:
            cancel_tids.add(state.active_turn_id)
        if cancel_independent:
            cancel_tids.update(state.independent_turn_ids)

        for q in state.pending_jobs.values():
            if cancel_independent or not state.independent_turn_ids:
                for pj in q:
                    exp_reason = (
                        "stale_election_job"
                        if (pj.turn_id.startswith("el_") or pj.kind in ("election_speech", "election_vote", "election_inauguration"))
                        else f"turn_cancelled:{reason}"
                    )
                    self._mark_job_expired(state, pj.job_id, exp_reason)
                cleared += len(q)
                q.clear()
            else:
                kept: deque[DispatchJob] = deque()
                for pj in q:
                    if pj.turn_id in state.independent_turn_ids:
                        kept.append(pj)
                    else:
                        exp_reason = (
                            "stale_election_job"
                            if (pj.turn_id.startswith("el_") or pj.kind in ("election_speech", "election_vote", "election_inauguration"))
                            else f"turn_cancelled:{reason}"
                        )
                        self._mark_job_expired(state, pj.job_id, exp_reason)
                        cleared += 1
                q.clear()
                q.extend(kept)

        for tid in list(cancel_tids):
            prev = state.turns.get(tid)
            if prev is None:
                continue
            if reason in ("new_user_message", "control:stop", "control:cancel") and tid == state.active_turn_id:
                self._save_discussion_snapshot(state, prev, reason="user_interrupted")
            prev.cancelled = True
            prev.lead_settled = True
            prev.peer_queue.clear()
            prev.peer_active_target = None
            prev.paused_peer_mentions = None
            prev.paused_delegation = None
            prev.paused_discussion = None
            prev.active_discussion_targets.clear()
            for stale_jid in prev.active_discussion_jobs.values():
                self._mark_job_expired(state, stale_jid, f"turn_cancelled:{reason}")
            prev.active_discussion_jobs.clear()
            if prev.active_discuss_report_job_id:
                self._mark_job_expired(state, prev.active_discuss_report_job_id, f"turn_cancelled:{reason}")
                prev.active_discuss_report_job_id = ""
            prev.discussion_report_in_flight = False
            prev.last_discuss_report_payload = None
            self._cancel_discussion_timeout(prev)
            if prev.lead_done_event is not None:
                prev.lead_done_event.set()
            if prev.coalesce_task is not None and not prev.coalesce_task.done():
                prev.coalesce_task.cancel()

        for jid, aj in list(state.active_jobs.items()):
            if not cancel_independent and aj.turn_id in state.independent_turn_ids:
                continue
            exp_reason = (
                "stale_election_job"
                if (aj.turn_id.startswith("el_") or aj.kind in ("election_speech", "election_vote", "election_inauguration"))
                else f"turn_cancelled:{reason}"
            )
            self._mark_job_expired(state, jid, exp_reason)
            state.active_jobs.pop(jid, None)
            if notify_active_abort and aj.kind not in ("relay", "abort", "supplement"):
                abort_targets.append((aj.member_id, aj.turn_id))

        state.active_turn_id = None
        if cancel_independent:
            state.independent_turn_ids.clear()
        state.pending_live_inauguration = None

        if notify_active_abort and abort_targets:
            seen_abort: set[tuple[str, str]] = set()
            for target_mid, target_tid in abort_targets:
                if (target_mid, target_tid) in seen_abort:
                    continue
                seen_abort.add((target_mid, target_tid))
                abort_job = DispatchJob(
                    job_id=f"j_{uuid.uuid4().hex[:12]}",
                    room_id=state.room_id,
                    turn_id=target_tid,
                    member_id=target_mid,
                    kind="abort",
                    meta={"target_turn_id": target_tid, "reason": reason},
                )
                self._enqueue_job(state, abort_job)

        logger.debug("Cleared room=%s active turn (reason=%s, dropped_jobs=%d).", state.room_id, reason, cleared)
        return cleared

    def _on_new_turn(self, state: _RoomState, turn: _TurnState) -> None:
        """Wait for the coalesce window (default 450ms) so cross-bot tickets/mentions merge before locking the plan."""
        if self.coalesce_window_ms <= 0:
            self._lock_and_start_turn(state, turn)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._lock_and_start_turn(state, turn)
            return

        delay_s = self.coalesce_window_ms / 1000.0

        async def _coalesce() -> None:
            try:
                await asyncio.sleep(delay_s)
            except asyncio.CancelledError:
                return
            if self._shutdown or turn.cancelled or turn.locked or not self._is_turn_live(state, turn):
                return
            self._lock_and_start_turn(state, turn)

        turn.coalesce_task = loop.create_task(_coalesce(), name=f"room:coalesce:{state.room_id}:{turn.turn_id}")

    def _format_context_line(self, ev: RoomEvent) -> str:
        ts_str = _format_ts_prefix(ev.ts)
        if ev.kind == "lead_changed":
            new_name = str(ev.meta.get("new_lead_name") or ev.meta.get("new_lead_id") or "").strip()
            text = ev.text.strip() or (f"现任主控已变更为 {new_name}" if new_name else "现任主控已变更")
            tag = f"{ts_str} 系统" if ts_str else "系统"
            return f"[{tag}] {text}"
        if ev.kind == "system":
            tag = f"{ts_str} 系统" if ts_str else "系统"
            return f"[{tag}] {ev.text.strip()}"
        label = ev.speaker_name.strip() or ev.speaker_id
        tag = f"{ts_str} {label}" if ts_str else label
        body = _replace_expired_attachment_refs(ev.text, ev.meta) if ev.kind == "user" else ev.text.strip()
        quote = ev.meta.get("quote") if isinstance(ev.meta, dict) else None
        if isinstance(quote, dict) and str(quote.get("text") or "").strip():
            q_author = str(quote.get("author") or "").strip()
            q_text = str(quote.get("text") or "").strip()
            q_prefix = f'[引用 {q_author}: "{q_text}"]' if q_author else f'[引用: "{q_text}"]'
            body = f"{q_prefix} {body}".strip()
        return f"[{tag}] {body}"

    def build_incremental_context(
        self,
        room_id: str,
        member_id: str,
        *,
        upto_seq: int | None = None,
        exclude_seq: int | None = None,
        exclude_seqs: set[int] | None = None,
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
        skip_seqs: set[int] = set(exclude_seqs or ())
        if exclude_seq is not None:
            skip_seqs.add(exclude_seq)
        for ev in events:
            if upto_seq is not None and ev.seq > upto_seq:
                break
            if ev.seq > max_seen:
                max_seen = ev.seq
            if ev.seq in skip_seqs:
                continue
            if ev.kind not in _PUBLIC_CONTEXT_KINDS:
                continue
            if ev.meta.get("silent") or ev.meta.get("internal") or ev.meta.get("context_exclude") or ev.meta.get("is_command_output"):
                continue
            if ev.kind == "user" and ev.text.strip().startswith("/"):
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
        exclude_set: set[int] | None = None
        if exclude_user_seq:
            exclude_set = {turn.user_seq}
            if kind == "user" and turn.followups:
                for fu in turn.followups:
                    fseq = int(fu.get("seq") or 0)
                    if fseq > 0:
                        exclude_set.add(fseq)
        ctx_text, upto_seq = self.build_incremental_context(
            state.room_id,
            member.member_id,
            upto_seq=self.store.last_seq(state.room_id),
            exclude_seqs=exclude_set,
        )
        upto_seq = max(upto_seq, turn.user_seq)
        for fu in turn.followups:
            upto_seq = max(upto_seq, int(fu.get("seq") or 0))
        ticket = turn.tickets.get(member.member_id)
        reply_msg_id = ticket.msg_id if (ticket is not None and ticket.is_valid()) else ""
        reply_event_id = ticket.event_id if (ticket is not None and ticket.is_valid()) else ""
        group_openid = (ticket.group_openid if ticket is not None and ticket.group_openid else member.group_openid)

        body_parts: list[str] = []
        job_meta = dict(meta or {})
        job_meta.setdefault("supplement_seq", turn.supplement_seq)
        live_lead_id = self.resolve_lead_id(state.room_id)
        if kind != "relay":
            body_parts.append(self._format_room_state_header(state, member, lead_id=live_lead_id))
        if kind == "user" and is_lead:
            inaug = self.store.pending_inauguration(state.room_id)
            if inaug is not None and str(inaug.meta.get("new_lead_id") or "").strip() == member.member_id:
                body_parts.append(build_inauguration_hint(inaug))
                job_meta["inauguration_election_id"] = str(inaug.meta.get("election_id") or inaug.event_id or "").strip()
        if kind == "user":
            ts_str = _format_ts_prefix(turn.created_wall_ts)
            sender_tag = f"{ts_str} {turn.sender_name}" if ts_str else turn.sender_name
            if turn.explicit_mention_labels:
                sender_tag = f"{sender_tag} -> {', '.join(turn.explicit_mention_labels)}"
            if isinstance(turn.quote, dict) and str(turn.quote.get("text") or "").strip():
                q_author = str(turn.quote.get("author") or "").strip()
                q_text = str(turn.quote.get("text") or "").strip()
                if q_author:
                    body_parts.append(f'[引用 {q_author}: "{q_text}"]')
                else:
                    body_parts.append(f'[引用: "{q_text}"]')
            member_notes = turn.member_attachment_notes.get(member.member_id) or turn.attachment_notes
            if turn.user_text:
                body_parts.append(f"[{sender_tag}] {turn.user_text}")
            elif member_notes:
                body_parts.append(f"[{sender_tag}]")
            if member_notes:
                body_parts.extend(member_notes)
            for fu in turn.followups:
                fu_block = self._format_followup_block(fu, member.member_id)
                if fu_block:
                    body_parts.append(fu_block)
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
            meta=job_meta,
        )

    def _lock_and_start_turn(self, state: _RoomState, turn: _TurnState) -> None:
        if turn.locked or turn.cancelled:
            return
        turn.locked = True
        online = [m for m in state.members.values() if m.online]
        if not online:
            return
        lead_id = self.resolve_lead_id(state.room_id)
        explicit = resolve_user_explicit_mentions(
            turn.raw_text,
            turn.user_text,
            turn.meta.get("raw_mentions") or [],
            turn.explicit_mention_ids,
            online,
        )
        if has_everyone_mention(turn.raw_text, turn.user_text, turn.meta.get("raw_mentions") or []):
            turn.explicit_mention_labels = ["@全体成员"]
        else:
            turn.explicit_mention_labels = [
                f"@{state.members[mid].display_name}" for mid in explicit if mid in state.members
            ]
        # Explicit resume-discussion request routes directly to the live moderator to kick off from snapshot.
        plan_explicit = list(explicit)
        if (
            turn.resumed_discussion_snapshot is not None
            and not plan_explicit
            and lead_id
            and any(m.member_id == lead_id for m in online)
        ):
            plan_explicit = [lead_id]
        plan = plan_turn(
            [m.member_id for m in online],
            lead_id=lead_id,
            explicit_mention_ids=plan_explicit,
            reply_probability=self.member_reply_probability,
            coin_flip=self._coin_flip,
            draw_order=self._draw_order,
            pick_one=self._pick_one,
        )
        turn.plan = plan
        turn.delegation_budget = self.max_delegation_rounds
        if turn.resumed_discussion_snapshot is None:
            turn.discussion_budget = self.max_discussion_rounds
        elif turn.discussion_budget <= 0:
            turn.discussion_budget = self.max_discussion_rounds
        turn.peer_hop_budget = self.max_peer_hops
        if plan.is_public and plan.lead_id:
            turn.lead_done_event = asyncio.Event()
        else:
            turn.lead_settled = True

        for mid in plan.skipped_by_draw:
            turn.member_states[mid] = "eliminated"

        if not plan.is_public:
            targeted = set(plan.immediate_ids)
            for m in online:
                if m.member_id not in targeted:
                    turn.member_states[m.member_id] = "not_targeted"

        for mid in plan.immediate_ids:
            turn.slot_jobs[mid] = {
                "kind": "user",
                "may_skip": bool(plan.is_public and mid != plan.guaranteed_member_id),
            }
            self._dispatch_slot(state, turn, mid)

        for mid in plan.waiting_ids:
            turn.member_states[mid] = "queued"
            turn.slot_jobs[mid] = {
                "kind": "user",
                "may_skip": bool(plan.is_public and mid != plan.guaranteed_member_id),
            }

        self._advance_waiting_chain(state, turn)

    def _compose_prompt_guidance(
        self,
        state: _RoomState,
        turn: _TurnState,
        member: RoomMember,
        *,
        kind: str,
        is_lead: bool,
        may_skip: bool,
        delegation_round: int,
        delegation_limit: int,
        source_text: str = "",
        source_name: str = "",
        summary_items: list[tuple[str, str]] | None = None,
        delegation_results: list[tuple[str, str, str]] | None = None,
        summary_only: bool = False,
    ) -> str:
        lines: list[str] = []
        others = [m for m in state.members.values() if m.online and m.member_id != member.member_id]
        lead_id = self.resolve_lead_id(state.room_id)
        lead_member = state.members.get(lead_id) if lead_id else None
        lead_name = lead_member.display_name if lead_member else (lead_id or "主控")

        if kind == "user" and is_lead and turn.resumed_discussion_snapshot is not None:
            snap = turn.resumed_discussion_snapshot
            snap_lines = [
                "[待续接的公开讨论快照]",
                f"- 原议题：{snap.get('topic') or '（未记录）'}",
                f"- 中断前进度：第 {snap.get('round', 0)}/{snap.get('budget', self.max_discussion_rounds)} 轮",
            ]
            stmts = snap.get("statements") or []
            if stmts:
                snap_lines.append("- 已表态摘要：")
                for st in stmts[-8:]:
                    snap_lines.append(
                        f"  • {st.get('name') or st.get('member_id')}（第 {st.get('round', '?')} 轮）：{st.get('summary') or ''}"
                    )
            pend = snap.get("pending_members") or []
            if pend:
                pend_names = "、".join(str(p.get("name") or p.get("member_id") or "") for p in pend if p)
                snap_lines.append(f"- 中断前未发言成员：{pend_names}")
            snap_lines.append(
                f"请作为主持人基于以上快照发起新一轮推进，不重复已完成操作；"
                f"如需点名成员进入下一轮讨论，请写 @名字 并在末尾另起一行输出 {DISCUSS_MARKER}（仍受轮次上限与 /continue 约束）。"
            )
            lines.append("\n".join(snap_lines))

        if kind == "assign":
            lines.append(
                f"主控「{lead_name}」本轮向你分派任务（第 {delegation_round}/{delegation_limit} 轮）："
                "请专注完成她点名交给你负责的部分，回复结果后会自动回报主控。"
            )
            if source_text.strip():
                lines.append(f"主控分派说明：\n{utf8_truncate(source_text.strip(), 2048)}")
        elif kind == "discuss":
            disc_round = int(delegation_round or turn.discussion_round or 1)
            disc_limit = int(delegation_limit or turn.discussion_budget or self.max_discussion_rounds)
            lines.append(
                f"主持人「{lead_name}」发起第 {disc_round}/{disc_limit} 轮公开讨论："
                "请直接发表你的观点、补充或反对理由（如完全认同且无补充，简洁回复「同意，无补充」即可）；"
                "发言后无需手动 @ 主持人，全员表态后宿主会自动回调主持人。"
            )
            if source_text.strip():
                lines.append(f"本轮讨论议题：\n{utf8_truncate(source_text.strip(), 2048)}")
            if turn.discussion_supplements:
                supp_lines = [self._format_followup_block(s, member.member_id) for s in turn.discussion_supplements[-6:]]
                supp_lines = [x for x in supp_lines if x]
                if supp_lines:
                    lines.append("[讨论期间用户补充要求（请纳入本轮回应）]\n" + "\n".join(supp_lines))
        elif kind == "discuss_report":
            disc_round = int(delegation_round or turn.discussion_round or 1)
            disc_limit = int(delegation_limit or turn.discussion_budget or self.max_discussion_rounds)
            res_parts = [f"{disp}({st})" for _mid, disp, st in (delegation_results or [])]
            res_note = f"（{'、'.join(res_parts)}）" if res_parts else ""
            lines.append(
                f"第 {disc_round}/{disc_limit} 轮公开讨论已全部表态{res_note}。"
                "请忠实归纳本轮结论（保留重要分歧，绝不替缺席者做决定）。"
                f"如需推进下一轮公开讨论，请 @ 成员并在末尾另起一行输出 {DISCUSS_MARKER}；"
                f"若本议题可收尾或等待用户拍板，直接正常回复（不带 {DISCUSS_MARKER}）讨论即自动结束。"
            )
            if turn.discussion_supplements:
                supp_lines = [self._format_followup_block(s, member.member_id) for s in turn.discussion_supplements[-6:]]
                supp_lines = [x for x in supp_lines if x]
                if supp_lines:
                    lines.append("[讨论期间用户补充要求（请一并纳入汇总与后续轮次）]\n" + "\n".join(supp_lines))
            if summary_items:
                lines.append("未直发成员的完整回复（请一并汇总给用户）：")
                for disp, txt in summary_items:
                    lines.append(f"- 【{disp}】{utf8_truncate(txt, 1500)}")
        elif kind == "peer_mention":
            who = (source_name or "群友").strip()
            lines.append(
                f"群友「{who}」刚才 @ 了你，请结合上面的群聊动态自然接话或回嘴；"
                f"如果觉得话题已经聊到位没必要硬接，可以只输出 {SKIP_MARKER} 跳过。"
            )
        elif kind == "report":
            if summary_only:
                lines.append("部分成员当前缺少 QQ 群被动回复票据，请帮我将她们以下回复简洁汇总发回群聊：")
            else:
                res_parts = [f"{disp}({st})" for _mid, disp, st in (delegation_results or [])]
                res_note = f"（{'、'.join(res_parts)}）" if res_parts else ""
                lines.append(
                    f"第 {delegation_round}/{delegation_limit} 轮成员分派已全部结算{res_note}。"
                    "请综合她们的回复给出结论或整合汇报。"
                )
            if summary_items:
                lines.append("未直发成员的完整回复（请一并汇总给用户）：")
                for disp, txt in summary_items:
                    lines.append(f"- 【{disp}】{utf8_truncate(txt, 1500)}")

        peer_planned = turn.peer_hops_used + len(turn.peer_queue)
        peer_rem = max(0, turn.peer_hop_budget - peer_planned)

        if is_lead and kind in ("user", "report", "discuss_report") and others and not summary_only:
            names_str = "、".join(f"@{m.display_name}" for m in others)
            can_delegate = delegation_limit > 0 and not (kind == "report" and delegation_round >= delegation_limit)
            can_discuss = turn.discussion_budget > 0 and not (
                kind == "discuss_report" and turn.discussion_round >= turn.discussion_budget
            )
            if peer_rem > 0:
                lines.append(
                    f"闲聊想 cue 群友接梗或追问，可直接写 @名字（可点名：{names_str}；本轮剩余 {peer_rem} 跳，不用每句都 @）。"
                )
            if can_discuss:
                lines.append(
                    f"若需要发起公开多人讨论/评审并等全员表态后自动回调你，请写 @名字 说明议题，并在回复末尾另起一行输出 {DISCUSS_MARKER}"
                    f"（上限 {turn.discussion_budget} 轮，不消耗闲聊跳数；不带标记即自动结案）。"
                )
            if can_delegate:
                lines.append(
                    f"若需要正式分工干活并由你最后整合汇报，请写 @名字 说明分工，并在回复末尾另起一行输出 {DELEGATE_MARKER}"
                    f"（代码与链接中的 @ 不生效；上限 {delegation_limit} 轮）。"
                )
            elif not can_discuss and peer_rem == 0:
                lines.append("本轮互 @ 接龙与分派均已达上限，请自然收尾，不要再 @ 成员。")
        elif kind in ("user", "peer_mention") and others and not summary_only:
            names_str = "、".join(f"@{m.display_name}" for m in others)
            if peer_rem > 0:
                lines.append(
                    f"如果确实想 cue 某位群友接梗或追问，可直接写 @名字（可点名：{names_str}；"
                    f"本轮剩余 {peer_rem} 跳，没必要每句都 @，聊到位了就自然收尾）。"
                )
            elif self.max_peer_hops > 0:
                lines.append("本轮互 @ 接龙已达上限，请自然收尾，不要再 @ 成员。")

        if kind in ("user", "peer_mention") and not summary_only:
            lines.append(
                "结合当前主控和自己的身份判断任务归属。用户已指定执行人时，把任务留给对方。"
                "没有指定时由主控接手（目标不清时由主控澄清）。"
                "闲聊可以自然接梗，别人已经答清的问题只补充新信息。"
                f"允许跳过且没有新内容时，只输出 {SKIP_MARKER}，不要专门发“收到”“我不参与”或“我不会重复操作”。"
            )
        if kind != "relay" and not summary_only:
            lines.append(
                f"如遇需要用户拍板的取舍或高风险操作，请写清选项并在回复末尾另起一行输出 {NEED_DECISION_MARKER}。"
            )
        if may_skip and kind != "peer_mention":
            lines.append(
                f"这是一条公开群聊消息。如果看过上面的讨论后没有需要补充的内容，也没有对你明确提出的请求，"
                f"可以只输出 {SKIP_MARKER} 跳过发言。"
            )
        return "\n".join(lines).strip()

    def _dispatch_slot(self, state: _RoomState, turn: _TurnState, member_id: str) -> DispatchJob | None:
        if turn.cancelled:
            return None
        member = state.members.get(member_id)
        if member is None or not member.online:
            turn.member_states[member_id] = "failed"
            return None
        spec = turn.slot_jobs.get(member_id) or {"kind": "user", "may_skip": False}
        kind = str(spec.get("kind") or "user")
        may_skip = bool(spec.get("may_skip", False))
        d_round = int(spec.get("delegation_round") or 0)
        d_limit = int(spec.get("delegation_limit") or turn.delegation_budget or self.max_delegation_rounds)
        lead_id = self.resolve_lead_id(state.room_id)
        is_lead = member_id == lead_id
        guidance = self._compose_prompt_guidance(
            state,
            turn,
            member,
            kind=kind,
            is_lead=is_lead,
            may_skip=may_skip,
            delegation_round=d_round,
            delegation_limit=d_limit,
            source_text=str(spec.get("source_text") or ""),
        )
        job = self._build_user_dispatch_job(
            state,
            turn,
            member,
            is_lead=is_lead,
            may_skip=may_skip,
            prompt_suffix=guidance,
            kind=kind,
            delegation_round=d_round,
            delegation_limit=d_limit,
            exclude_user_seq=(kind == "user"),
            meta={"slot_kind": kind},
        )
        turn.member_states[member_id] = "dispatched"
        if kind == "discuss":
            turn.active_discussion_jobs[member_id] = job.job_id
        self._enqueue_job(state, job)
        return job

    def _advance_waiting_chain(self, state: _RoomState, turn: _TurnState) -> None:
        if turn.cancelled or turn.decision_paused or turn.plan is None:
            return
        settled = {"done", "skipped", "failed"}
        for mid in turn.plan.waiting_ids:
            if turn.member_states.get(mid) != "queued":
                continue
            pred = turn.plan.predecessors.get(mid)
            if pred is None or turn.member_states.get(pred) in settled:
                self._dispatch_slot(state, turn, mid)

    def _dispatch_delegation_round(
        self,
        state: _RoomState,
        turn: _TurnState,
        *,
        targets: list[str],
        next_round: int,
        source_text: str,
        takeover_ids: set[str] | None = None,
    ) -> None:
        takeover = takeover_ids or set()
        turn.delegation_round = next_round
        turn.active_delegation_targets = set(targets)
        turn.active_delegation_results = []
        for tid in targets:
            turn.slot_jobs[tid] = {
                "kind": "assign",
                "may_skip": False,
                "delegation_round": next_round,
                "delegation_limit": turn.delegation_budget,
                "source_text": source_text,
            }
            if tid in takeover and turn.member_states.get(tid) == "queued":
                # Keep queued waiting-chain predecessor; slot will launch with kind="assign" when its turn arrives.
                continue
            self._dispatch_slot(state, turn, tid)

    def _maybe_delegate_from_lead(
        self,
        state: _RoomState,
        turn: _TurnState,
        lead_member: RoomMember,
        raw_reply_text: str,
        source_seq: int,
        *,
        job_kind: str,
        is_public_round: bool,
    ) -> str:
        """Process `@` delegation from the current lead; returns optional notice text appended to lead's reply."""
        if turn.cancelled or turn.decision_paused or job_kind not in ("user", "report"):
            return ""
        online = [m for m in state.members.values() if m.online]
        requested = extract_mentioned_member_ids(raw_reply_text, online, exclude_member_id=lead_member.member_id)
        if not requested:
            return ""

        eligible: list[str] = []
        takeover_ids: set[str] = set()
        already_started: list[str] = []

        for tid in requested:
            st = turn.member_states.get(tid)
            if st == "queued":
                eligible.append(tid)
                takeover_ids.add(tid)
            elif st in ("eliminated", "not_targeted", None):
                eligible.append(tid)
            elif job_kind == "report" and st in ("done", "skipped", "failed"):
                eligible.append(tid)
            elif is_public_round and job_kind == "user":
                already_started.append(tid)
            else:
                eligible.append(tid)

        if already_started:
            names = "、".join(state.members[t].display_name if t in state.members else t for t in already_started)
            self.store.append(
                state.room_id,
                RoomEvent(
                    room_id=state.room_id,
                    turn_id=turn.turn_id,
                    kind="notice",
                    speaker_id="system",
                    speaker_name="系统",
                    role="system",
                    text=f"成员 {names} 本轮已开始或已完成接话，未重复调用。",
                    meta={"source_seq": source_seq, "internal": True},
                ),
            )

        if not eligible:
            return ""

        next_round = turn.delegation_round + 1
        if next_round > turn.delegation_budget:
            if next_round <= self.max_delegation_hard_cap:
                turn.paused_delegation = {
                    "targets": eligible,
                    "takeover_ids": list(takeover_ids),
                    "next_round": next_round,
                    "source_text": raw_reply_text,
                    "source_seq": source_seq,
                }
                return (
                    f"⏸️ 已达本轮 {turn.delegation_budget} 轮自动分派上限，未继续转发 @；"
                    f"发 /continue 可再续 2 轮（硬上限 {self.max_delegation_hard_cap} 轮）。"
                )
            return f"⏹️ 已达自动分派硬上限（{self.max_delegation_hard_cap} 轮），未再继续转发 @。"

        self._dispatch_delegation_round(
            state,
            turn,
            targets=eligible,
            next_round=next_round,
            source_text=raw_reply_text,
            takeover_ids=takeover_ids,
        )
        return ""

    def _schedule_discussion_timeout(self, state: _RoomState, turn: _TurnState, disc_round: int) -> None:
        self._cancel_discussion_timeout(turn)
        if self.discussion_member_timeout_seconds <= 0.0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = float(self.discussion_member_timeout_seconds)

        async def _watch() -> None:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            if (
                self._shutdown
                or turn.cancelled
                or turn.decision_paused
                or state.active_turn_id != turn.turn_id
                or turn.discussion_round != disc_round
                or not turn.active_discussion_targets
            ):
                return
            absent_ids = sorted(turn.active_discussion_targets)
            turn.active_discussion_targets.clear()
            names: list[str] = []
            for aid in absent_ids:
                mem = state.members.get(aid)
                disp = mem.display_name if mem is not None else aid
                names.append(disp)
                turn.active_discussion_results.append((aid, disp, "超时缺席"))
                if turn.member_states.get(aid) in ("queued", "dispatched"):
                    turn.member_states[aid] = "failed"
                stale_jid = turn.active_discussion_jobs.pop(aid, "")
                if stale_jid:
                    self._mark_job_expired(state, stale_jid, "discussion_timeout")
                    state.active_jobs.pop(stale_jid, None)
                # Drop any unpolled discuss job for the timed-out member
                q = state.pending_jobs.get(aid)
                if q:
                    kept: deque[DispatchJob] = deque()
                    for j in q:
                        if j.turn_id == turn.turn_id and j.kind == "discuss":
                            self._mark_job_expired(state, j.job_id, "discussion_timeout")
                        else:
                            kept.append(j)
                    q.clear()
                    q.extend(kept)
            self.store.append(
                state.room_id,
                RoomEvent(
                    room_id=state.room_id,
                    turn_id=turn.turn_id,
                    kind="notice",
                    speaker_id="system",
                    speaker_name="系统",
                    role="system",
                    text=f"公开讨论第 {disc_round} 轮成员 {'、'.join(names)} 超时缺席，已自动继续回调主持人。",
                    meta={"discussion_round": disc_round, "absent_ids": absent_ids, "internal": True},
                ),
            )
            self._maybe_dispatch_discuss_report(state, turn)

        turn.discussion_timeout_task = loop.create_task(
            _watch(),
            name=f"room:discuss_timeout:{state.room_id}:{turn.turn_id}:{disc_round}",
        )

    def _dispatch_discussion_round(
        self,
        state: _RoomState,
        turn: _TurnState,
        *,
        targets: list[str],
        next_round: int,
        source_text: str,
        takeover_ids: set[str] | None = None,
    ) -> None:
        takeover = takeover_ids or set()
        if not turn.discussion_topic:
            turn.discussion_topic = _collapse_single_line(source_text or turn.user_text, 400)
        for old_jid in turn.active_discussion_jobs.values():
            self._mark_job_expired(state, old_jid, "discussion_round_advanced")
            state.active_jobs.pop(old_jid, None)
        turn.active_discussion_jobs.clear()
        if turn.active_discuss_report_job_id:
            self._mark_job_expired(state, turn.active_discuss_report_job_id, "discussion_round_advanced")
            state.active_jobs.pop(turn.active_discuss_report_job_id, None)
            turn.active_discuss_report_job_id = ""
        turn.discuss_report_retry_count = 0
        turn.last_discuss_report_payload = None
        turn.discussion_round = next_round
        turn.active_discussion_targets = set(targets)
        turn.active_discussion_results = []
        for tid in targets:
            self._prune_member_stale_jobs(state, tid)
            turn.slot_jobs[tid] = {
                "kind": "discuss",
                "may_skip": False,
                "delegation_round": next_round,
                "delegation_limit": turn.discussion_budget,
                "source_text": source_text,
            }
            if tid in takeover and turn.member_states.get(tid) == "queued":
                continue
            self._dispatch_slot(state, turn, tid)
        self._schedule_discussion_timeout(state, turn, next_round)

    def _maybe_discuss_from_lead(
        self,
        state: _RoomState,
        turn: _TurnState,
        lead_member: RoomMember,
        raw_reply_text: str,
        source_seq: int,
        *,
        job_kind: str,
        is_public_round: bool,
    ) -> str:
        """Start or continue a moderator-driven public discussion round (`[[DISCUSS]]`)."""
        if turn.cancelled or turn.decision_paused or job_kind not in ("user", "report", "discuss_report"):
            return ""
        online = [m for m in state.members.values() if m.online]
        requested = extract_mentioned_member_ids(raw_reply_text, online, exclude_member_id=lead_member.member_id)
        if not requested and has_everyone_mention("", raw_reply_text):
            requested = [m.member_id for m in online if m.member_id != lead_member.member_id]
        if not requested:
            return ""

        eligible: list[str] = []
        takeover_ids: set[str] = set()
        for tid in requested:
            st = turn.member_states.get(tid)
            if st == "queued":
                takeover_ids.add(tid)
            eligible.append(tid)

        if not eligible:
            return ""

        next_round = turn.discussion_round + 1
        if next_round > turn.discussion_budget:
            if next_round <= self.max_discussion_hard_cap:
                turn.paused_discussion = {
                    "targets": eligible,
                    "takeover_ids": list(takeover_ids),
                    "next_round": next_round,
                    "source_text": raw_reply_text,
                    "source_seq": source_seq,
                }
                return (
                    f"⏸️ 本轮公开讨论已达 {turn.discussion_budget} 轮上限，发 /continue 可再续 4 轮"
                    f"（硬上限 {self.max_discussion_hard_cap} 轮）。"
                )
            return f"⏹️ 本轮公开讨论已达硬上限（{self.max_discussion_hard_cap} 轮），未再继续推进。"

        self._dispatch_discussion_round(
            state,
            turn,
            targets=eligible,
            next_round=next_round,
            source_text=raw_reply_text,
            takeover_ids=takeover_ids,
        )
        return ""

    def _enqueue_discuss_report_job(
        self,
        state: _RoomState,
        turn: _TurnState,
        lead_member: RoomMember,
        *,
        disc_round: int,
        results: list[tuple[str, str, str]],
        summary_items: list[tuple[str, str]],
        retry_attempt: int = 0,
    ) -> DispatchJob:
        guidance = self._compose_prompt_guidance(
            state,
            turn,
            lead_member,
            kind="discuss_report",
            is_lead=True,
            may_skip=False,
            delegation_round=disc_round,
            delegation_limit=turn.discussion_budget,
            summary_items=summary_items,
            delegation_results=results,
            summary_only=False,
        )
        if retry_attempt > 0:
            guidance = (
                f"（自动重试第 {retry_attempt} 次：上一轮汇总未返回有效正文，请直接输出本轮简洁归纳与下一步结论。）\n"
                + guidance
            )
        job = self._build_user_dispatch_job(
            state,
            turn,
            lead_member,
            is_lead=True,
            may_skip=False,
            prompt_suffix=guidance,
            kind="discuss_report",
            delegation_round=disc_round,
            delegation_limit=turn.discussion_budget,
            exclude_user_seq=True,
            meta={"summary_only": False, "discussion_round": disc_round, "retry_attempt": retry_attempt},
        )
        turn.discussion_report_in_flight = True
        turn.active_discuss_report_job_id = job.job_id
        self._enqueue_job(state, job)
        return job

    def _maybe_dispatch_discuss_report(self, state: _RoomState, turn: _TurnState) -> None:
        if (
            turn.cancelled
            or turn.decision_paused
            or turn.discussion_report_in_flight
            or turn.active_discussion_targets
            or not turn.active_discussion_results
        ):
            return
        if turn.discussion_report_dispatched_round >= turn.discussion_round:
            return
        lead_id = self.resolve_lead_id(state.room_id)
        if not lead_id:
            return
        lead_member = state.members.get(lead_id)
        if lead_member is None or not lead_member.online:
            return
        self._cancel_discussion_timeout(turn)
        turn.discussion_report_dispatched_round = turn.discussion_round
        summary_items = list(turn.pending_summary_items)
        turn.pending_summary_items.clear()
        results = list(turn.active_discussion_results)
        turn.active_discussion_results.clear()
        turn.discuss_report_retry_count = 0
        turn.last_discuss_report_payload = {
            "round": turn.discussion_round,
            "results": list(results),
            "summary_items": list(summary_items),
        }
        self._enqueue_discuss_report_job(
            state,
            turn,
            lead_member,
            disc_round=turn.discussion_round,
            results=results,
            summary_items=summary_items,
            retry_attempt=0,
        )

    def _maybe_enqueue_peer_mentions(
        self,
        state: _RoomState,
        turn: _TurnState,
        speaker_member: RoomMember,
        reply_text: str,
        source_seq: int,
    ) -> str:
        """Enqueue casual serial `@name` peer-mention followups within the turn's hop budget."""
        if turn.cancelled or turn.decision_paused or self.max_peer_hops <= 0:
            return ""
        online = [m for m in state.members.values() if m.online]
        requested = extract_mentioned_member_ids(reply_text, online, exclude_member_id=speaker_member.member_id)
        if not requested:
            return ""

        queued_peer_ids = {str(item.get("target_id") or "") for item in turn.peer_queue}
        candidates: list[str] = []
        for tid in requested:
            if tid == turn.peer_active_target or tid in queued_peer_ids:
                continue
            if turn.member_states.get(tid) == "dispatched":
                continue
            candidates.append(tid)

        if not candidates:
            return ""

        planned = turn.peer_hops_used + len(turn.peer_queue)
        slots_left = max(0, turn.peer_hop_budget - planned)
        if slots_left == 0:
            if turn.peer_hop_budget < self.max_peer_hops_hard_cap:
                turn.paused_peer_mentions = {
                    "targets": candidates,
                    "source_member_id": speaker_member.member_id,
                    "source_name": speaker_member.display_name,
                    "source_text": reply_text,
                    "source_seq": source_seq,
                }
                return (
                    f"⏸️ 本轮互 @ 接龙已达 {turn.peer_hop_budget} 跳上限，发 /continue 可再续 3 跳"
                    f"（硬上限 {self.max_peer_hops_hard_cap} 跳）。"
                )
            return f"⏹️ 本轮互 @ 接龙已达硬上限（{self.max_peer_hops_hard_cap} 跳），未再继续接力。"

        eligible = [
            tid for tid in candidates if turn.peer_mention_counts.get(tid, 0) < self.max_peer_mentions_per_member
        ]
        if not eligible:
            return ""

        to_enqueue = eligible[:slots_left]
        overflow = eligible[slots_left:]

        for tid in to_enqueue:
            if turn.member_states.get(tid) == "queued":
                turn.member_states[tid] = "peer_queued"
            turn.peer_queue.append(
                {
                    "target_id": tid,
                    "source_member_id": speaker_member.member_id,
                    "source_name": speaker_member.display_name,
                    "source_text": reply_text,
                    "source_seq": source_seq,
                }
            )

        if overflow:
            if turn.peer_hop_budget < self.max_peer_hops_hard_cap:
                turn.paused_peer_mentions = {
                    "targets": overflow,
                    "source_member_id": speaker_member.member_id,
                    "source_name": speaker_member.display_name,
                    "source_text": reply_text,
                    "source_seq": source_seq,
                }
                if not to_enqueue:
                    return (
                        f"⏸️ 本轮互 @ 接龙已达 {turn.peer_hop_budget} 跳上限，发 /continue 可再续 3 跳"
                        f"（硬上限 {self.max_peer_hops_hard_cap} 跳）。"
                    )
            elif not to_enqueue:
                return f"⏹️ 本轮互 @ 接龙已达硬上限（{self.max_peer_hops_hard_cap} 跳），未再继续接力。"
        return ""

    def _dispatch_next_peer_mention(self, state: _RoomState, turn: _TurnState) -> DispatchJob | None:
        if (
            turn.cancelled
            or turn.decision_paused
            or not turn.lead_settled
            or turn.peer_active_target is not None
            or turn.active_delegation_targets
            or turn.report_in_flight
            or turn.active_discussion_targets
            or turn.discussion_report_in_flight
        ):
            return None
        lead_id = self.resolve_lead_id(state.room_id)
        while turn.peer_queue:
            if turn.peer_hops_used >= turn.peer_hop_budget:
                break
            item = turn.peer_queue.popleft()
            tid = str(item.get("target_id") or "")
            member = state.members.get(tid)
            if member is None or not member.online:
                continue
            if turn.member_states.get(tid) == "dispatched":
                continue
            if turn.peer_mention_counts.get(tid, 0) >= self.max_peer_mentions_per_member:
                continue

            turn.peer_hops_used += 1
            turn.peer_mention_counts[tid] = turn.peer_mention_counts.get(tid, 0) + 1
            turn.peer_active_target = tid
            turn.member_states[tid] = "dispatched"
            is_lead = tid == lead_id
            source_name = str(item.get("source_name") or "")
            guidance = self._compose_prompt_guidance(
                state,
                turn,
                member,
                kind="peer_mention",
                is_lead=is_lead,
                may_skip=True,
                delegation_round=turn.delegation_round,
                delegation_limit=turn.delegation_budget or self.max_delegation_rounds,
                source_text=str(item.get("source_text") or ""),
                source_name=source_name,
            )
            job = self._build_user_dispatch_job(
                state,
                turn,
                member,
                is_lead=is_lead,
                may_skip=True,
                prompt_suffix=guidance,
                kind="peer_mention",
                delegation_round=turn.delegation_round,
                delegation_limit=turn.delegation_budget or self.max_delegation_rounds,
                exclude_user_seq=False,
                meta={
                    "slot_kind": "peer_mention",
                    "source_member_id": str(item.get("source_member_id") or ""),
                    "source_name": source_name,
                    "peer_hop": turn.peer_hops_used,
                },
            )
            self._enqueue_job(state, job)
            return job
        return None

    def _has_pending_non_report_work(self, turn: _TurnState) -> bool:
        if (
            turn.active_delegation_targets
            or turn.active_discussion_targets
            or turn.peer_active_target
            or turn.peer_queue
        ):
            return True
        for st in turn.member_states.values():
            if st in ("queued", "dispatched", "peer_queued"):
                return True
        return False

    def _maybe_dispatch_report(self, state: _RoomState, turn: _TurnState, *, force_summary_check: bool = False) -> None:
        if turn.cancelled or turn.decision_paused or turn.report_in_flight:
            return
        lead_id = self.resolve_lead_id(state.room_id)
        if not lead_id:
            return
        lead_member = state.members.get(lead_id)
        if lead_member is None or not lead_member.online:
            return

        if not force_summary_check:
            if turn.active_delegation_targets or not turn.active_delegation_results:
                return
            summary_items = list(turn.pending_summary_items)
            turn.pending_summary_items.clear()
            results = list(turn.active_delegation_results)
            turn.active_delegation_results.clear()
            guidance = self._compose_prompt_guidance(
                state,
                turn,
                lead_member,
                kind="report",
                is_lead=True,
                may_skip=False,
                delegation_round=turn.delegation_round,
                delegation_limit=turn.delegation_budget,
                summary_items=summary_items,
                delegation_results=results,
                summary_only=False,
            )
            job = self._build_user_dispatch_job(
                state,
                turn,
                lead_member,
                is_lead=True,
                may_skip=False,
                prompt_suffix=guidance,
                kind="report",
                delegation_round=turn.delegation_round,
                delegation_limit=turn.delegation_budget,
                exclude_user_seq=True,
                meta={"summary_only": False},
            )
            turn.report_in_flight = True
            self._enqueue_job(state, job)
            return

        if not turn.pending_summary_items or not turn.lead_settled or self._has_pending_non_report_work(turn):
            return
        lead_ticket = turn.tickets.get(lead_id)
        lead_group = (lead_ticket.group_openid if lead_ticket and lead_ticket.group_openid else lead_member.group_openid)
        can_deliver_summary = bool(lead_group) and (
            (lead_ticket is not None and lead_ticket.is_valid()) or self._can_send_active(lead_member)
        )
        if not can_deliver_summary:
            return
        summary_items = list(turn.pending_summary_items)
        turn.pending_summary_items.clear()
        guidance = self._compose_prompt_guidance(
            state,
            turn,
            lead_member,
            kind="report",
            is_lead=True,
            may_skip=False,
            delegation_round=turn.delegation_round,
            delegation_limit=turn.delegation_budget,
            summary_items=summary_items,
            summary_only=True,
        )
        job = self._build_user_dispatch_job(
            state,
            turn,
            lead_member,
            is_lead=True,
            may_skip=False,
            prompt_suffix=guidance,
            kind="report",
            delegation_round=turn.delegation_round,
            delegation_limit=turn.delegation_budget,
            exclude_user_seq=True,
            meta={"summary_only": True},
        )
        turn.report_in_flight = True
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

    # ---------------- Stage B4: Silent background lead election ----------------

    def _election_candidates(self, state: _RoomState, candidate_ids: Sequence[str]) -> list[RoomMember]:
        return [state.members[cid] for cid in candidate_ids if cid in state.members]

    def _cancel_active_election(self, state: _RoomState, *, reason: str = "stop") -> bool:
        pending_inaug = state.pending_live_inauguration
        state.pending_live_inauguration = None
        if pending_inaug is not None:
            for q in state.pending_jobs.values():
                kept = deque(j for j in q if j.kind != "election_inauguration")
                q.clear()
                q.extend(kept)
            ijid = str(pending_inaug.get("job_id") or "")
            if ijid:
                state.active_jobs.pop(ijid, None)
        el = state.active_election
        if el is None or el.phase in ("done", "cancelled"):
            return False
        el.phase = "cancelled"
        state.active_election = None
        for q in state.pending_jobs.values():
            kept = deque(j for j in q if j.kind not in ("election_speech", "election_vote", "election_inauguration"))
            q.clear()
            q.extend(kept)
        for jid in list(el.active_job_ids):
            state.active_jobs.pop(jid, None)
        self.store.append(
            state.room_id,
            RoomEvent(
                room_id=state.room_id,
                kind="system",
                speaker_id="system",
                speaker_name="选举委员会",
                role="system",
                text=f"后台主控选举已取消（{reason}）。",
                meta={"election_id": el.election_id, "context_exclude": True, "internal": True},
            ),
        )
        return True

    def deposit_ticket(
        self,
        room_id: str,
        *,
        member_id: str,
        msg_id: str,
        group_openid: str = "",
        sender_openid: str = "",
        event_id: str = "",
        uses_left: int = 5,
    ) -> dict[str, Any]:
        """Store a fresh passive QQ msg_id ticket for `member_id` (used to stream live manual elections)."""
        rid = validate_room_id(room_id)
        mid = validate_member_id(member_id)
        state = self._state(rid)
        ticket = self._make_ticket(mid, msg_id, group_openid, sender_openid, event_id, time.monotonic())
        if ticket is None:
            return {"ok": False, "room_id": rid, "message": "missing msg_id"}
        ticket.uses_left = max(1, int(uses_left))
        state.deposited_tickets[mid] = ticket
        el = state.active_election
        if el is not None and el.live and el.phase in ("speech", "vote"):
            el.tickets[mid] = ticket
        return {"ok": True, "room_id": rid, "member_id": mid}

    def start_election(
        self,
        room_id: str,
        *,
        reason: str = "manual",
        force: bool = False,
        live: bool | None = None,
    ) -> dict[str, Any]:
        """Start a lead election (1 round serial speech -> 1 round vote -> tally).

        When `live=True` (default for manual `/room elect`), speeches, votes, and the result
        are projected to QQ using each member's deposited passive `msg_id` ticket (zero active quota).
        Scheduled elections always run silently (`live=False`).
        """
        rid = validate_room_id(room_id)
        state = self._state(rid)
        if state.active_election is not None and state.active_election.phase in ("speech", "vote"):
            phase_lbl = "拉票发言" if state.active_election.phase == "speech" else "投票表决"
            return {
                "ok": False,
                "room_id": rid,
                "message": f"⏳ 本轮主控选举正在进行中（当前阶段：{phase_lbl}），请稍候片刻。",
            }
        active_turn = state.turns.get(state.active_turn_id) if state.active_turn_id else None
        if active_turn is not None and not active_turn.cancelled and self._has_pending_non_report_work(active_turn):
            if not force:
                return {
                    "ok": False,
                    "room_id": rid,
                    "message": "⚠️ 当前有进行中的群聊轮次，请等待结束后再试，或发送 /room elect force 强制开始。",
                }
            self._cancel_active_turn(state, reason="election_force")

        online = [m for m in state.members.values() if m.online]
        if len(online) < 2:
            return {"ok": False, "room_id": rid, "message": "⚠️ 当前在线成员不足 2 人，无法举行主控选举。"}

        is_live = False if reason == "scheduled" else (True if live is None else bool(live))
        cids = [m.member_id for m in online]
        order = list(cids)
        self._shuffle_fn(order)
        prev_lead_id = self.resolve_lead_id(rid)
        tickets: dict[str, TurnTicket] = {}
        if is_live:
            now_m = time.monotonic()
            for cid in cids:
                t = state.deposited_tickets.get(cid)
                if t is not None and t.is_valid(now_m):
                    tickets[cid] = t
                elif active_turn is not None:
                    at = active_turn.tickets.get(cid)
                    if at is not None and at.is_valid(now_m):
                        tickets[cid] = at
        el = ElectionState(
            election_id=f"el_{uuid.uuid4().hex[:10]}",
            room_id=rid,
            reason=reason,
            phase="speech",
            started_at=time.time(),
            prev_lead_id=prev_lead_id,
            candidate_ids=cids,
            speech_order=order,
            live=is_live,
            tickets=tickets,
        )
        state.pending_live_inauguration = None
        state.active_election = el
        names = "、".join(f"「{m.display_name}」" for m in online)
        trigger_lbl = "群主强制发起" if reason == "manual" else "定期自动触发"
        mode_lbl = "群内现场直播" if is_live else "后台静默"
        self.store.append(
            rid,
            RoomEvent(
                room_id=rid,
                kind="system",
                speaker_id="system",
                speaker_name="选举委员会",
                role="system",
                text=f"开始{mode_lbl}主控选举（{trigger_lbl}，参选：{names}，顺序：{' → '.join(state.members[c].display_name for c in order)}）。",
                meta={"election_id": el.election_id, "reason": reason, "live": is_live, "context_exclude": True},
            ),
        )
        self._dispatch_next_election_speech(state, el)
        if is_live:
            msg = (
                f"🗳️ 群内现场直播主控选举开始啦（参选：{names}）！\n"
                f"发言顺序：{' → '.join(state.members[c].display_name for c in order)}，请围观各位拉票与投票～"
            )
        else:
            msg = (
                f"🗳️ 已在宿主机后台发起静默主控选举（参选：{names}，不消耗 QQ 主动消息）。\n"
                "大家正在闭门拉票与投票；选完后你下次在群里发消息时，新任主控会自动发表就职感言，随时可发 /room tail 20 围观完整辩论！"
            )
        return {
            "ok": True,
            "room_id": rid,
            "election_id": el.election_id,
            "live": is_live,
            "candidates": cids,
            "speech_order": order,
            "message": msg,
        }

    def _dispatch_next_election_speech(self, state: _RoomState, el: ElectionState) -> None:
        if el.phase != "speech":
            return
        while el.speech_index < len(el.speech_order):
            cid = el.speech_order[el.speech_index]
            member = state.members.get(cid)
            if member is None or not member.online:
                disp = member.display_name if member else cid
                el.speeches.append((cid, disp, "（离线弃权）"))
                el.speech_index += 1
                continue
            prev_lead = state.members.get(el.prev_lead_id) if el.prev_lead_id else None
            prev_name = prev_lead.display_name if prev_lead else (el.prev_lead_id or "无")
            prompt = build_speech_prompt(
                member,
                all_candidates=self._election_candidates(state, el.candidate_ids),
                prev_lead_name=prev_name,
                prior_speeches=el.speeches,
                reason=el.reason,
                live=el.live,
            )
            ticket = el.tickets.get(cid) if el.live else None
            job = DispatchJob(
                job_id=f"je_{uuid.uuid4().hex[:10]}",
                room_id=state.room_id,
                turn_id=el.election_id,
                member_id=cid,
                kind="election_speech",
                prompt=prompt,
                context_text="",
                context_upto_seq=self.store.last_seq(state.room_id),
                sender_openid=ticket.sender_openid if ticket else "",
                group_openid=(ticket.group_openid if (ticket and ticket.group_openid) else (member.group_openid if el.live else "")),
                reply_msg_id=ticket.msg_id if (ticket and ticket.is_valid()) else "",
                may_skip=False,
                is_lead=(cid == el.prev_lead_id),
                meta={"election_id": el.election_id, "silent_turn": not el.live},
            )
            el.active_job_ids.add(job.job_id)
            self._enqueue_job(state, job)
            return

        # All speeches finished -> move to parallel voting phase
        el.phase = "vote"
        all_cands = self._election_candidates(state, el.candidate_ids)
        el.pending_voters = set(el.candidate_ids)
        for cid in list(el.candidate_ids):
            voter = state.members.get(cid)
            if voter is None or not voter.online:
                el.votes[cid] = None
                el.vote_notes[cid] = "offline"
                el.pending_voters.discard(cid)
                continue
            prompt = build_vote_prompt(
                voter,
                all_candidates=all_cands,
                speeches=el.speeches,
                allow_self_vote=self.election_allow_self_vote,
                live=el.live,
            )
            ticket = el.tickets.get(cid) if el.live else None
            job = DispatchJob(
                job_id=f"jv_{uuid.uuid4().hex[:10]}",
                room_id=state.room_id,
                turn_id=el.election_id,
                member_id=cid,
                kind="election_vote",
                prompt=prompt,
                context_text="",
                context_upto_seq=self.store.last_seq(state.room_id),
                sender_openid=ticket.sender_openid if ticket else "",
                group_openid=(ticket.group_openid if (ticket and ticket.group_openid) else (voter.group_openid if el.live else "")),
                reply_msg_id=ticket.msg_id if (ticket and ticket.is_valid()) else "",
                may_skip=False,
                is_lead=(cid == el.prev_lead_id),
                meta={"election_id": el.election_id, "silent_turn": not el.live},
            )
            el.active_job_ids.add(job.job_id)
            self._enqueue_job(state, job)
        if not el.pending_voters:
            self._finalize_election(state, el)

    def _finalize_election(self, state: _RoomState, el: ElectionState) -> None:
        if el.phase in ("done", "cancelled"):
            return
        name_map = {
            cid: (state.members[cid].display_name if cid in state.members else cid)
            for cid in el.candidate_ids
        }
        online_cids = [cid for cid in el.candidate_ids if cid in state.members and state.members[cid].online]
        eligible_pool = online_cids or list(el.candidate_ids)
        res = tally_votes(el.votes, eligible_pool, pick_one=self._pick_one)
        winner_id = str(res["winner_id"])
        winner_name = name_map.get(winner_id, winner_id)
        prev_id = el.prev_lead_id
        prev_name = name_map.get(prev_id, prev_id) if prev_id else ""
        reelected = bool(prev_id and winner_id == prev_id)
        tally_text = format_tally_text(res["tally"], name_map)
        tie_note = "（平票抽签决胜）" if res["tiebreak"] else ""
        verb = "成功连任" if reelected else "当选新任"
        summary = f"「{winner_name}」{verb}主控！票型：{tally_text}{tie_note}"

        vote_lines: list[str] = []
        for vid in el.candidate_ids:
            vname = name_map.get(vid, vid)
            tid = el.votes.get(vid)
            note = el.vote_notes.get(vid, "")
            if tid:
                vote_lines.append(f"- {vname} → {name_map.get(tid, tid)}")
            elif note == "self_vote_rejected":
                vote_lines.append(f"- {vname} → 弃权（违规自投）")
            else:
                vote_lines.append(f"- {vname} → 弃权")

        self.store.append(
            state.room_id,
            RoomEvent(
                room_id=state.room_id,
                turn_id=el.election_id,
                kind="lead_changed",
                speaker_id="system",
                speaker_name="选举委员会",
                role="system",
                text=summary,
                meta={
                    "election_id": el.election_id,
                    "reason": el.reason,
                    "live": el.live,
                    "prev_lead_id": prev_id or "",
                    "prev_lead_name": prev_name,
                    "new_lead_id": winner_id,
                    "new_lead_name": winner_name,
                    "reelected": reelected,
                    "votes": dict(el.votes),
                    "vote_notes": dict(el.vote_notes),
                    "vote_lines": vote_lines,
                    "tally": dict(res["tally"]),
                    "tally_text": tally_text,
                    "tiebreak": bool(res["tiebreak"]),
                    "inauguration_pending": True,
                },
            ),
        )

        if el.live:
            def _announcer_key(cid: str) -> tuple[int, int]:
                tk = el.tickets.get(cid) or state.deposited_tickets.get(cid)
                rem = tk.uses_left if (tk is not None and tk.is_valid()) else 0
                # Prefer winner when it can cover both the result banner and its own inauguration (>= 2);
                # otherwise let another member announce so the winner keeps its last ticket for the speech.
                if cid == winner_id:
                    return (0 if rem >= 2 else 2, -rem)
                return (1, -rem)

            announcer_order = sorted(eligible_pool, key=_announcer_key)
            announced = False
            for aid in announcer_order:
                amem = state.members.get(aid)
                aticket = el.tickets.get(aid) or state.deposited_tickets.get(aid)
                agroup = (aticket.group_openid if (aticket and aticket.group_openid) else (amem.group_openid if amem else ""))
                if amem is not None and amem.online and aticket is not None and aticket.is_valid() and agroup:
                    aticket.consume()
                    winner_ticket = el.tickets.get(winner_id) or state.deposited_tickets.get(winner_id)
                    state.pending_live_inauguration = {
                        "election_id": el.election_id,
                        "winner_id": winner_id,
                        "ticket": winner_ticket,
                        "dispatched": False,
                        "job_id": "",
                    }
                    self._enqueue_job(
                        state,
                        DispatchJob(
                            job_id=f"jr_{uuid.uuid4().hex[:10]}",
                            room_id=state.room_id,
                            turn_id=el.election_id,
                            member_id=aid,
                            kind="relay",
                            sender_openid=aticket.sender_openid,
                            group_openid=agroup,
                            reply_msg_id=aticket.msg_id,
                            is_lead=(aid == winner_id),
                            relay_text=f"👑【选举结果】{summary}",
                            meta={"election_id": el.election_id, "election_result": True},
                        ),
                    )
                    announced = True
                    break

            if not announced:
                active_order = [winner_id] + [cid for cid in eligible_pool if cid != winner_id]
                for aid in active_order:
                    amem = state.members.get(aid)
                    agroup = amem.group_openid if amem is not None else ""
                    if amem is not None and amem.online and agroup and self._can_send_active(amem):
                        winner_ticket = el.tickets.get(winner_id) or state.deposited_tickets.get(winner_id)
                        state.pending_live_inauguration = {
                            "election_id": el.election_id,
                            "winner_id": winner_id,
                            "ticket": winner_ticket,
                            "dispatched": False,
                            "job_id": "",
                        }
                        self._enqueue_job(
                            state,
                            DispatchJob(
                                job_id=f"jr_{uuid.uuid4().hex[:10]}",
                                room_id=state.room_id,
                                turn_id=el.election_id,
                                member_id=aid,
                                kind="relay",
                                sender_openid="",
                                group_openid=agroup,
                                reply_msg_id="",
                                is_lead=(aid == winner_id),
                                relay_text=f"👑【选举结果】{summary}",
                                meta={"election_id": el.election_id, "election_result": True},
                            ),
                        )
                        break

        el.phase = "done"
        state.active_election = None
        logger.info("Room=%s election %s finished: %s", state.room_id, el.election_id, summary)

    def _maybe_dispatch_live_inauguration(
        self,
        state: _RoomState,
        election_id: str,
        *,
        announcer_id: str = "",
        relay_ok: bool = True,
    ) -> DispatchJob | None:
        """Dispatch the winner's immediate live inauguration speech after the result relay acks.

        If the winner is offline or has no remaining passive ticket, `inauguration_pending` stays
        true in `RoomStore` so the speech naturally falls back to the user's next group message.
        """
        info = state.pending_live_inauguration
        if not info or not election_id or info.get("election_id") != election_id or info.get("dispatched"):
            return None
        winner_id = str(info.get("winner_id") or "")
        if not relay_ok and announcer_id == winner_id:
            state.pending_live_inauguration = None
            return None
        inaug_ev = self.store.pending_inauguration(state.room_id)
        if inaug_ev is None or str(inaug_ev.meta.get("election_id") or "") != election_id:
            state.pending_live_inauguration = None
            return None
        if str(inaug_ev.meta.get("new_lead_id") or "").strip() != winner_id:
            state.pending_live_inauguration = None
            return None
        winner = state.members.get(winner_id)
        if winner is None or not winner.online:
            state.pending_live_inauguration = None
            return None
        ticket = info.get("ticket") or state.deposited_tickets.get(winner_id)
        group_openid = (ticket.group_openid if (ticket is not None and ticket.group_openid) else winner.group_openid)
        has_valid_ticket = ticket is not None and ticket.is_valid()
        if not group_openid or (not has_valid_ticket and not self._can_send_active(winner)):
            state.pending_live_inauguration = None
            return None
        meta = inaug_ev.meta or {}
        prompt = build_live_inauguration_prompt(
            winner,
            prev_lead_name=str(meta.get("prev_lead_name") or meta.get("prev_lead_id") or "").strip(),
            reelected=bool(meta.get("reelected")),
            tally_text=str(meta.get("tally_text") or "").strip(),
            tiebreak=bool(meta.get("tiebreak")),
            vote_lines=[str(x) for x in (meta.get("vote_lines") or []) if str(x).strip()],
        )
        job = DispatchJob(
            job_id=f"ji_{uuid.uuid4().hex[:10]}",
            room_id=state.room_id,
            turn_id=election_id,
            member_id=winner_id,
            kind="election_inauguration",
            prompt=prompt,
            context_text="",
            context_upto_seq=self.store.last_seq(state.room_id),
            sender_openid=ticket.sender_openid if (has_valid_ticket and ticket is not None) else "",
            group_openid=group_openid,
            reply_msg_id=ticket.msg_id if (has_valid_ticket and ticket is not None) else "",
            may_skip=False,
            is_lead=True,
            meta={"election_id": election_id, "silent_turn": False},
        )
        info["dispatched"] = True
        info["job_id"] = job.job_id
        self._enqueue_job(state, job)
        return job

    def _handle_election_inauguration_reply(
        self,
        state: _RoomState,
        job: DispatchJob | None,
        member_id: str,
        member: RoomMember | None,
        *,
        ok: bool,
        text: str,
        error: str,
    ) -> dict[str, Any]:
        rid = state.room_id
        lead_id = self.resolve_lead_id(rid)
        election_id = str(job.meta.get("election_id") or "") if job is not None else ""
        info = state.pending_live_inauguration
        if info is None or not election_id or info.get("election_id") != election_id:
            return {"ok": True, "accepted": False, "reason": "stale_inauguration", "should_send": False, "lead_id": lead_id}
        state.pending_live_inauguration = None
        inaug_ev = self.store.pending_inauguration(rid)
        if inaug_ev is None or str(inaug_ev.meta.get("election_id") or "") != election_id:
            return {"ok": True, "accepted": False, "reason": "stale_inauguration", "should_send": False, "lead_id": lead_id}
        if str(inaug_ev.meta.get("new_lead_id") or "").strip() != member_id:
            return {"ok": True, "accepted": False, "reason": "not_winner", "should_send": False, "lead_id": lead_id}

        clean = (text or "").strip()
        if not ok or not clean:
            logger.warning(
                "Live inauguration failed in room=%s election=%s member=%s (ok=%s, error=%s); keeping pending fallback.",
                rid,
                election_id,
                member_id,
                ok,
                error,
            )
            return {
                "ok": True,
                "accepted": False,
                "reason": "error" if not ok else "empty",
                "should_send": False,
                "lead_id": lead_id,
            }

        ticket = info.get("ticket") or state.deposited_tickets.get(member_id)
        group_openid = (
            (ticket.group_openid if (ticket is not None and ticket.group_openid) else "")
            or (member.group_openid if member is not None else "")
        )
        has_valid_ticket = ticket is not None and ticket.is_valid()
        if not group_openid or (not has_valid_ticket and not self._can_send_active(member)):
            logger.info(
                "Live inauguration ticket unavailable in room=%s election=%s member=%s; keeping pending fallback.",
                rid,
                election_id,
                member_id,
            )
            return {"ok": True, "accepted": False, "reason": "no_ticket", "should_send": False, "lead_id": lead_id}

        reply_msg_id = ""
        delivery_mode = "election_live_active"
        if has_valid_ticket and ticket is not None:
            ticket.consume()
            reply_msg_id = ticket.msg_id
            delivery_mode = "election_live"
        disp = member.display_name if member is not None else member_id
        ev = self.store.append(
            rid,
            RoomEvent(
                room_id=rid,
                turn_id=election_id,
                kind="election_inauguration",
                speaker_id=member_id,
                speaker_name=disp,
                role="lead",
                text=clean,
                meta={"election_id": election_id, "context_exclude": True},
            ),
        )
        if member is not None and ev.seq > member.last_seen_seq:
            member.last_seen_seq = ev.seq
        self.store.append(
            rid,
            RoomEvent(
                room_id=rid,
                turn_id=election_id,
                kind="system",
                speaker_id="system",
                speaker_name="选举委员会",
                role="system",
                text="新任主控已发表就职感言",
                meta={
                    "inauguration_done": True,
                    "election_id": election_id,
                    "live": True,
                    "internal": True,
                    "context_exclude": True,
                },
            ),
        )
        title = "🎉【连任感言】" if bool(inaug_ev.meta.get("reelected")) else "🎉【就职感言】"
        return {
            "ok": True,
            "accepted": True,
            "seq": ev.seq,
            "lead_id": lead_id,
            "should_send": True,
            "delivery_mode": delivery_mode,
            "send_text": f"{title}\n{clean}",
            "reply_msg_id": reply_msg_id,
            "group_openid": group_openid,
        }

    def _handle_election_member_offline(self, state: _RoomState, member_id: str) -> None:
        el = state.active_election
        if el is None or el.phase not in ("speech", "vote"):
            return
        disp = state.members[member_id].display_name if member_id in state.members else member_id
        if el.phase == "speech" and el.speech_index < len(el.speech_order) and el.speech_order[el.speech_index] == member_id:
            el.speeches.append((member_id, disp, "（离线弃权）"))
            el.speech_index += 1
            self._dispatch_next_election_speech(state, el)
        elif el.phase == "vote" and member_id in el.pending_voters:
            el.votes[member_id] = None
            el.vote_notes[member_id] = "offline"
            el.pending_voters.discard(member_id)
            if not el.pending_voters:
                self._finalize_election(state, el)

    def _election_live_delivery(
        self,
        state: _RoomState,
        el: ElectionState,
        member_id: str,
        member: RoomMember | None,
        display_text: str,
    ) -> dict[str, Any]:
        if not el.live:
            return {"should_send": False, "delivery_mode": "election_silent"}
        ticket = el.tickets.get(member_id) or state.deposited_tickets.get(member_id)
        group_openid = (
            (ticket.group_openid if (ticket and ticket.group_openid) else "")
            or (member.group_openid if member else "")
        )
        if ticket is not None and ticket.is_valid() and group_openid:
            ticket.consume()
            return {
                "should_send": True,
                "delivery_mode": "election_live",
                "send_text": display_text,
                "reply_msg_id": ticket.msg_id,
                "group_openid": group_openid,
            }
        if group_openid and self._can_send_active(member):
            return {
                "should_send": True,
                "delivery_mode": "election_live_active",
                "send_text": display_text,
                "reply_msg_id": "",
                "group_openid": group_openid,
            }
        return {"should_send": False, "delivery_mode": "election_archived"}

    def _handle_election_reply(
        self,
        state: _RoomState,
        job: DispatchJob | None,
        member_id: str,
        member: RoomMember | None,
        *,
        ok: bool,
        text: str,
        error: str,
    ) -> dict[str, Any]:
        rid = state.room_id
        el = state.active_election
        if job is not None and el is not None:
            el.active_job_ids.discard(job.job_id)
        if el is None or el.phase not in ("speech", "vote"):
            return {"ok": True, "accepted": False, "reason": "no_active_election", "should_send": False, "lead_id": self.resolve_lead_id(rid)}
        if job is not None and str(job.meta.get("election_id") or "") not in ("", el.election_id):
            return {"ok": True, "accepted": False, "reason": "stale_election", "should_send": False, "lead_id": self.resolve_lead_id(rid)}

        disp = member.display_name if member else member_id
        clean = (text or "").strip()

        if job is not None and job.kind == "election_speech" and el.phase == "speech":
            if el.speech_index >= len(el.speech_order) or el.speech_order[el.speech_index] != member_id:
                return {"ok": True, "accepted": False, "reason": "out_of_order", "should_send": False, "lead_id": self.resolve_lead_id(rid)}
            speech_text = clean if (ok and clean) else f"（放弃发言：{error}）" if error else "（放弃发言）"
            ev = self.store.append(
                rid,
                RoomEvent(
                    room_id=rid,
                    turn_id=el.election_id,
                    kind="election_speech",
                    speaker_id=member_id,
                    speaker_name=disp,
                    role="lead" if member_id == el.prev_lead_id else "member",
                    text=speech_text,
                    meta={"election_id": el.election_id, "context_exclude": True},
                ),
            )
            if member is not None and ev.seq > member.last_seen_seq:
                member.last_seen_seq = ev.seq
            el.speeches.append((member_id, disp, speech_text))
            el.speech_index += 1
            self._dispatch_next_election_speech(state, el)
            delivery = self._election_live_delivery(state, el, member_id, member, f"🎤【竞选发言】\n{speech_text}")
            return {
                "ok": True,
                "accepted": True,
                "seq": ev.seq,
                "lead_id": self.resolve_lead_id(rid),
                **delivery,
            }

        if job is not None and job.kind == "election_vote" and el.phase == "vote":
            if member_id not in el.pending_voters:
                return {"ok": True, "accepted": False, "reason": "already_voted", "should_send": False, "lead_id": self.resolve_lead_id(rid)}
            all_cands = self._election_candidates(state, el.candidate_ids)
            if ok and clean:
                target_id, status = parse_vote_target(
                    clean,
                    all_cands,
                    voter_id=member_id,
                    allow_self_vote=self.election_allow_self_vote,
                )
            else:
                target_id, status = None, "error"
            el.votes[member_id] = target_id
            el.vote_notes[member_id] = status
            el.pending_voters.discard(member_id)
            target_name = state.members[target_id].display_name if (target_id and target_id in state.members) else (target_id or "弃权")
            note_suffix = ""
            if status == "self_vote_rejected":
                note_suffix = "（违规投给自己，计为弃权）"
            elif status == "invalid_or_missing":
                note_suffix = "（未识别有效选票，计为弃权）"
            elif status == "error":
                note_suffix = f"（投票失败，计为弃权：{error}）" if error else "（投票失败，计为弃权）"
            ev = self.store.append(
                rid,
                RoomEvent(
                    room_id=rid,
                    turn_id=el.election_id,
                    kind="election_vote",
                    speaker_id=member_id,
                    speaker_name=disp,
                    role="lead" if member_id == el.prev_lead_id else "member",
                    text=(clean or f"投给「{target_name}」") + note_suffix,
                    meta={
                        "election_id": el.election_id,
                        "target_id": target_id or "",
                        "target_name": target_name,
                        "status": status,
                        "context_exclude": True,
                    },
                ),
            )
            if member is not None and ev.seq > member.last_seen_seq:
                member.last_seen_seq = ev.seq
            vote_display = (clean or f"投给「{target_name}」") + note_suffix
            delivery = self._election_live_delivery(state, el, member_id, member, f"🗳️【投票】\n{vote_display}")
            if not el.pending_voters:
                self._finalize_election(state, el)
            return {
                "ok": True,
                "accepted": True,
                "seq": ev.seq,
                "lead_id": self.resolve_lead_id(rid),
                **delivery,
            }

        return {"ok": True, "accepted": False, "reason": "phase_mismatch", "should_send": False, "lead_id": self.resolve_lead_id(rid)}

    def check_scheduled_elections(self, *, now: float | None = None) -> list[str]:
        """Trigger periodic silent elections for any idle room whose interval has elapsed."""
        if not self.election_enabled or self.election_interval_hours <= 0.0 or self._shutdown:
            return []
        cur = time.time() if now is None else float(now)
        interval_s = self.election_interval_hours * 3600.0
        started: list[str] = []
        for rid, state in list(self._rooms.items()):
            if state.active_election is not None and state.active_election.phase in ("speech", "vote"):
                continue
            online = [m for m in state.members.values() if m.online]
            if len(online) < 2:
                continue
            active_turn = state.turns.get(state.active_turn_id) if state.active_turn_id else None
            if active_turn is not None and not active_turn.cancelled and self._has_pending_non_report_work(active_turn):
                continue
            last_el = self.store.last_election_ts(rid)
            anchor = last_el if last_el > 0.0 else self._started_at
            if (cur - anchor) >= interval_s:
                res = self.start_election(rid, reason="scheduled", force=False)
                if res.get("ok"):
                    started.append(rid)
        return started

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
