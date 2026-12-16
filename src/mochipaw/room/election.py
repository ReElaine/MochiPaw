from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from mochipaw.room.models import RoomEvent, RoomMember, utf8_truncate
from mochipaw.room.valves import mask_markdown_non_prose

_VOTE_RE = re.compile(r"\[\[\s*VOTE\s*:\s*([^\]]+?)\s*\]\]", re.IGNORECASE)
_WRAP_CHARS = " \t\r\n「」『』【】[]\"'“”‘’<>《》@"


def _default_pick_one(items: Sequence[str]) -> str:
    return items[secrets.randbelow(len(items))]


def match_member_by_name(raw_name: str, members: Sequence[RoomMember]) -> RoomMember | None:
    """Resolve a member by display_name, alias, or member_id (case-insensitive, stripping quotes/brackets)."""
    cleaned = (raw_name or "").strip(_WRAP_CHARS).strip()
    if not cleaned:
        return None
    folded = cleaned.casefold()
    for member in members:
        for candidate in member.all_names():
            if candidate.strip().casefold() == folded:
                return member
    return None


def parse_vote_target(
    text: str,
    candidates: Sequence[RoomMember],
    *,
    voter_id: str,
    allow_self_vote: bool = False,
) -> tuple[str | None, str]:
    """Extract `[[VOTE:「名字」]]` from Markdown prose (ignoring code blocks, inline code, and links).

    Returns `(target_member_id_or_None, status)` where status is one of:
    `"ok"`, `"self_vote_rejected"`, `"invalid_or_missing"`.
    """
    prose = mask_markdown_non_prose(text or "")
    matches = list(_VOTE_RE.finditer(prose))
    if not matches:
        return None, "invalid_or_missing"
    # Use the last explicit vote marker so a member can discuss options and cast a final ballot at the end.
    raw_choice = matches[-1].group(1)
    matched = match_member_by_name(raw_choice, candidates)
    if matched is None:
        return None, "invalid_or_missing"
    if matched.member_id == voter_id and not allow_self_vote:
        return None, "self_vote_rejected"
    return matched.member_id, "ok"


def tally_votes(
    votes: dict[str, str | None],
    candidate_ids: Sequence[str],
    *,
    pick_one: Callable[[Sequence[str]], str] | None = None,
) -> dict[str, Any]:
    """Tally votes with a single bounded random tiebreak when two or more candidates tie for first."""
    cids = list(dict.fromkeys(str(c) for c in candidate_ids if str(c)))
    if not cids:
        raise ValueError("Cannot tally election with zero candidates.")
    tally: dict[str, int] = {cid: 0 for cid in cids}
    valid_set = set(cids)
    for target in votes.values():
        if target and target in valid_set:
            tally[target] += 1
    max_votes = max(tally.values())
    leaders = [cid for cid in cids if tally[cid] == max_votes]
    if len(leaders) == 1:
        winner = leaders[0]
        tiebreak = False
    else:
        choose = pick_one or _default_pick_one
        winner = choose(leaders)
        tiebreak = True
    return {
        "winner_id": winner,
        "tally": tally,
        "leaders": leaders,
        "max_votes": max_votes,
        "tiebreak": tiebreak,
    }


def format_tally_text(tally: dict[str, int], name_map: dict[str, str]) -> str:
    ranked = sorted(tally.items(), key=lambda kv: (-kv[1], name_map.get(kv[0], kv[0])))
    return " / ".join(f"{name_map.get(cid, cid)} {cnt} 票" for cid, cnt in ranked)


def build_speech_prompt(
    candidate: RoomMember,
    *,
    all_candidates: Sequence[RoomMember],
    prev_lead_name: str,
    prior_speeches: Sequence[tuple[str, str, str]],
    reason: str,
    live: bool = False,
) -> str:
    names = "、".join(f"「{m.display_name}」" for m in all_candidates)
    trigger = "群主发起的临时选举" if reason == "manual" else "定期任期选举"
    if live:
        mode_line = "这是一场在 QQ 群里现场直播的群聊主控（lead）选举，你的发言会直接用你的头像发到群里给大家看。"
    else:
        mode_line = "这是一场在宿主机后台闭门举行的群聊主控（lead）选举，不会直接发送到 QQ 群，完整记录将留在房间历史供群主用 /room tail 围观。"
    lines = [
        f"[主控选举 · 第 1/2 阶段：竞选拉票（{trigger}）]",
        f"参选成员：{names} | 现任主控：{prev_lead_name or '无'}",
        mode_line,
        "请用符合你人设的轻松口吻发表 2~4 句简短竞选宣言（可以拉票、自我推销、顺便吐槽或夸奖上一任/前面发言的伙伴，也可以佛系摆烂，但不要输出 [[VOTE:...]] 或 [[SKIP]]）。",
    ]
    if prior_speeches:
        lines.append("\n前面已经发言的候选人：")
        for _mid, disp, txt in prior_speeches:
            lines.append(f"- 【{disp}】{utf8_truncate(txt.strip(), 600)}")
    else:
        lines.append("\n你是本轮第一位发言的候选人。")
    lines.append(f"\n请「{candidate.display_name}」开始你的竞选发言：")
    return "\n".join(lines)


def build_vote_prompt(
    voter: RoomMember,
    *,
    all_candidates: Sequence[RoomMember],
    speeches: Sequence[tuple[str, str, str]],
    allow_self_vote: bool,
    live: bool = False,
) -> str:
    eligible = [m for m in all_candidates if allow_self_vote or m.member_id != voter.member_id]
    eligible_names = "、".join(f"「{m.display_name}」" for m in eligible)
    rule = "允许投给自己或他人。" if allow_self_vote else "本次选举**禁止投给自己**，请从其他候选人中选择一位。"
    header = "[主控选举 · 第 2/2 阶段：公开投票]" if live else "[宿主机后台静默选举 · 第 2/2 阶段：投票表决]"
    lines = [
        header,
        f"拉票发言已全部结束。{rule}",
        f"可投票候选人：{eligible_names}",
        "\n全部竞选宣言回顾：",
    ]
    for _mid, disp, txt in speeches:
        lines.append(f"- 【{disp}】{utf8_truncate(txt.strip(), 500)}")
    lines.append(
        "\n请先用 1~2 句符合你人设的话简短说明投票理由，并在回复末尾另起一行严格按格式写出你的选票（不要放在代码块里）：\n"
        "[[VOTE:「候选人名字」]]"
    )
    return "\n".join(lines)


def build_live_inauguration_prompt(
    winner: RoomMember,
    *,
    prev_lead_name: str,
    reelected: bool,
    tally_text: str,
    tiebreak: bool = False,
    vote_lines: Sequence[str] = (),
) -> str:
    outcome = "成功连任群聊主控（lead）" if reelected else "当选为新任群聊主控（lead）"
    speech_kind = "连任感言" if reelected else "就职感言"
    detail_parts: list[str] = []
    if prev_lead_name and not reelected:
        detail_parts.append(f"前任主控：{prev_lead_name}")
    if tally_text:
        detail_parts.append(f"票型：{tally_text}" + ("（平票抽签决胜）" if tiebreak else ""))
    lines = [
        f"[主控选举 · 现场{speech_kind}]",
        f"恭喜「{winner.display_name}」，你刚刚在 QQ 群现场直播主控选举中{outcome}！",
    ]
    if detail_parts:
        lines.append(" | ".join(detail_parts))
    if vote_lines:
        lines.append("\n投票去向：")
        lines.extend(str(item) for item in vote_lines if str(item).strip())
    lines.append(
        "\n你的发言会直接用你的头像发到群里给大家看。"
        f"请用符合你人设的轻松口吻发表 2~3 句简短的{speech_kind}（可以感谢投票的伙伴、顺便调侃对手或前任、立个小 flag；"
        "不要输出 [[VOTE:...]] 或 [[SKIP]]）。"
    )
    return "\n".join(lines)


def build_inauguration_hint(lead_event: RoomEvent) -> str:
    meta = lead_event.meta or {}
    reelected = bool(meta.get("reelected"))
    is_live = bool(meta.get("live"))
    prev_name = str(meta.get("prev_lead_name") or meta.get("prev_lead_id") or "").strip()
    tally_text = str(meta.get("tally_text") or "").strip()
    tiebreak = bool(meta.get("tiebreak"))
    detail_parts: list[str] = []
    if prev_name and not reelected:
        detail_parts.append(f"前任主控：{prev_name}")
    if tally_text:
        detail_parts.append(f"票型：{tally_text}" + ("，平票抽签决胜" if tiebreak else ""))
    detail = f"（{'；'.join(detail_parts)}）" if detail_parts else ""
    speech_kind = "连任感言" if reelected else "就职感言"
    outcome = "成功连任主控" if reelected else "当选为新任主控"
    if is_live:
        return (
            f"[选举结果通知] 你刚刚在 QQ 群现场主控选举中{outcome}{detail}！"
            f"请先用 1~2 句符合你人设的{speech_kind}回应大家，再正常回复下面用户的消息。"
        )
    return (
        f"[选举结果通知] 你刚刚在宿主机后台静默任期选举中{outcome}{detail}！"
        f"请先用 1~2 句符合你人设的{speech_kind}顺带告诉用户（可提示发送 /room tail 20 围观完整竞选辩论），再正常回复下面用户的消息。"
    )


@dataclass
class ElectionState:
    election_id: str
    room_id: str
    reason: str  # "manual" | "scheduled"
    phase: str  # "speech" | "vote" | "done" | "cancelled"
    started_at: float
    prev_lead_id: str | None
    candidate_ids: list[str]
    speech_order: list[str]
    live: bool = False
    tickets: dict[str, Any] = field(default_factory=dict)
    speech_index: int = 0
    speeches: list[tuple[str, str, str]] = field(default_factory=list)
    pending_voters: set[str] = field(default_factory=set)
    votes: dict[str, str | None] = field(default_factory=dict)
    vote_notes: dict[str, str] = field(default_factory=dict)
    active_job_ids: set[str] = field(default_factory=set)

    def to_status_dict(self) -> dict[str, Any]:
        return {
            "election_id": self.election_id,
            "reason": self.reason,
            "live": self.live,
            "phase": self.phase,
            "candidates": list(self.candidate_ids),
            "speeches_done": len(self.speeches),
            "speeches_total": len(self.speech_order),
            "pending_voters": sorted(self.pending_voters),
        }
