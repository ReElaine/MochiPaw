from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from typing import Callable, Sequence


def _default_coin_flip(probability: float) -> bool:
    p = float(probability)
    if p <= 0.0:
        return False
    if p >= 1.0:
        return True
    return secrets.randbelow(1_000_000) < round(p * 1_000_000)


def _default_pick_one(items: Sequence[str]) -> str:
    return items[secrets.randbelow(len(items))]


def draw_waiting_order(
    member_ids: Sequence[str],
    *,
    draw: Callable[[int], int] = secrets.randbelow,
) -> list[str]:
    """Uniformly draw one ordered subset (including empty) without enumerating all arrangements.

    Direct port of AgentStudio `chat-reply-order.ts` using Python arbitrary-precision ints.
    """
    n = len(member_ids)
    if n == 0:
        return []
    counts = [1]
    for length in range(1, n + 1):
        counts.append(counts[-1] * (n - length + 1))
    total = sum(counts)
    rank = int(draw(total))
    if rank < 0 or rank >= total:
        raise ValueError(f"draw() returned out-of-range rank {rank} for total {total}")
    length = 0
    while rank >= counts[length]:
        rank -= counts[length]
        length += 1
    roles = list(member_ids)
    order: list[str] = []
    for _ in range(length):
        radix = len(roles)
        order.append(roles.pop(rank % radix))
        rank //= radix
    return order


@dataclass
class TurnPlan:
    is_public: bool
    lead_id: str | None = None
    guaranteed_member_id: str | None = None
    selected_members: list[str] = field(default_factory=list)
    skipped_by_draw: list[str] = field(default_factory=list)
    immediate_ids: list[str] = field(default_factory=list)
    waiting_ids: list[str] = field(default_factory=list)
    predecessors: dict[str, str | None] = field(default_factory=dict)


def plan_turn(
    online_member_ids: Sequence[str],
    *,
    lead_id: str | None = None,
    explicit_mention_ids: Sequence[str] = (),
    reply_probability: float = 0.5,
    coin_flip: Callable[[float], bool] | None = None,
    draw_order: Callable[[Sequence[str]], list[str]] | None = None,
    pick_one: Callable[[Sequence[str]], str] | None = None,
) -> TurnPlan:
    """Build a locked execution plan for one user message.

    - Explicit `@` mentions route strictly to those mentioned online members (no draw, no elimination).
    - Public messages use the two-stage draw:
      1. `lead` always participates (guaranteed, never `[[SKIP]]`); if no `lead` is online and
         all members are eliminated by the coin flip, 1 random member is rescued as guaranteed.
      2. Each non-lead member independently flips a coin at `reply_probability` (default 0.5).
         Members who lose are NOT woken up unless later delegated by `lead`.
      3. Winning non-lead members are passed to `draw_waiting_order`: those outside `waiting`
         launch immediately in parallel alongside `lead`; those in `waiting` run sequentially
         along the direct-predecessor chain (`lead -> waiting[0] -> waiting[1] -> ...`).
    """
    online = list(dict.fromkeys(str(m) for m in online_member_ids if str(m)))
    online_set = set(online)
    eff_lead = lead_id if (lead_id and lead_id in online_set) else None

    explicit = list(dict.fromkeys(str(m) for m in explicit_mention_ids if str(m) in online_set))
    if explicit:
        return TurnPlan(
            is_public=False,
            lead_id=eff_lead,
            guaranteed_member_id=None,
            immediate_ids=explicit,
        )

    if not online:
        return TurnPlan(is_public=True, lead_id=None)

    flip = coin_flip or _default_coin_flip
    order_fn = draw_order or draw_waiting_order
    choose_one = pick_one or _default_pick_one

    others = [m for m in online if m != eff_lead]
    selected: list[str] = []
    dropped: list[str] = []
    for mid in others:
        if flip(reply_probability):
            selected.append(mid)
        else:
            dropped.append(mid)

    guaranteed: str | None = eff_lead
    if eff_lead is None and not selected and others:
        rescued = choose_one(others)
        if rescued in online_set:
            selected = [rescued]
            dropped = [m for m in others if m != rescued]
            guaranteed = rescued
    elif eff_lead is None and len(selected) == 1:
        guaranteed = selected[0]

    raw_waiting = [m for m in order_fn(selected) if m in set(selected)]
    waiting = list(dict.fromkeys(raw_waiting))
    waiting_set = set(waiting)

    immediate: list[str] = []
    if eff_lead is not None:
        immediate.append(eff_lead)
    immediate.extend(m for m in selected if m not in waiting_set)

    predecessors: dict[str, str | None] = {}
    for idx, mid in enumerate(waiting):
        predecessors[mid] = eff_lead if idx == 0 else waiting[idx - 1]

    return TurnPlan(
        is_public=True,
        lead_id=eff_lead,
        guaranteed_member_id=guaranteed,
        selected_members=selected,
        skipped_by_draw=dropped,
        immediate_ids=immediate,
        waiting_ids=waiting,
        predecessors=predecessors,
    )
