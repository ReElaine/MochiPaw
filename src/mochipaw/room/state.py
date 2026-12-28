from __future__ import annotations

import asyncio
import json
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mochipaw.room.election import ElectionState
from mochipaw.room.models import DispatchJob, RoomMember, TurnTicket, utf8_truncate
from mochipaw.room.scheduler import TurnPlan
from mochipaw.room.valves import strip_qq_mention_tags

_PUBLIC_CONTEXT_KINDS = frozenset({"user", "reply", "lead_changed"})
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
