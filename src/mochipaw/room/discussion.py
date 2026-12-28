from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from typing import Any

from mochipaw.room.models import DispatchJob, RoomEvent, RoomMember
from mochipaw.room.state import _RoomState, _TurnState, _collapse_single_line
from mochipaw.room.valves import (
    DISCUSS_MARKER,
    extract_mentioned_member_ids,
    has_discuss_marker,
    has_everyone_mention,
    strip_discuss_marker,
)

logger = logging.getLogger(__name__)


class RoomDiscussionMixin:
    """Public multi-round discussion, snapshot/resume, peer-mention hops & lead-report logic for `RoomHub`."""

    @staticmethod
    def _cancel_discussion_timeout(turn: _TurnState) -> None:
        if turn.discussion_timeout_task is not None and not turn.discussion_timeout_task.done():
            turn.discussion_timeout_task.cancel()
        turn.discussion_timeout_task = None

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
