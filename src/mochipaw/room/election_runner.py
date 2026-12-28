from __future__ import annotations

import logging
import secrets
import time
import uuid
from collections import deque
from typing import Any, Sequence

from mochipaw.room.election import (
    ElectionState,
    build_live_inauguration_prompt,
    build_speech_prompt,
    build_vote_prompt,
    format_tally_text,
    parse_vote_target,
    tally_votes,
)
from mochipaw.room.models import DispatchJob, RoomEvent, RoomMember, TurnTicket, validate_member_id, validate_room_id
from mochipaw.room.state import _RoomState

logger = logging.getLogger(__name__)


class RoomElectionMixin:
    """Host-side scheduled & live lead-election orchestration for `RoomHub`."""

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
