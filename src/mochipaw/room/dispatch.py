from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from typing import Any, Sequence

from mochipaw.room.election import build_inauguration_hint
from mochipaw.room.models import DispatchJob, RoomEvent, RoomMember, utf8_truncate, validate_member_id, validate_room_id
from mochipaw.room.scheduler import draw_waiting_order, plan_turn
from mochipaw.room.state import (
    _PUBLIC_CONTEXT_KINDS,
    _RoomState,
    _TurnState,
    _collapse_single_line,
    _format_ts_prefix,
    _replace_expired_attachment_refs,
)
from mochipaw.room.valves import (
    DELEGATE_MARKER,
    DISCUSS_MARKER,
    NEED_DECISION_MARKER,
    SKIP_MARKER,
    extract_mentioned_member_ids,
    has_delegate_marker,
    has_discuss_marker,
    has_everyone_mention,
    resolve_user_explicit_mentions,
    strip_delegate_marker,
    strip_discuss_marker,
)

logger = logging.getLogger(__name__)


class RoomDispatchMixin:
    """Turn locking, incremental context formatting, prompt guidance, quote resolution & delegation for `RoomHub`."""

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
