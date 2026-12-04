from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from mochipaw.games.arknights.gamedata import (
    EXP_ITEM_VALUES,
    MODULE_CODE_TO_TYPE,
    ArknightsGameData,
    OperatorTrainingTarget,
)
from mochipaw.games.arknights.skland import OperatorBoxState, SklandBoxSnapshot

logger = logging.getLogger(__name__)

DEFAULT_UPLOADER_ID = "7661"  # 萨拉托加

# Baseline snapshot mirrors for default uploaderId=7661 (AnnAngela/maa-job-training-list)
DEFAULT_SNAPSHOT_MIRRORS: tuple[str, ...] = (
    "https://raw.githubusercontent.com/AnnAngela/maa-job-training-list/master/data/assignments.snapshot.json",
    "https://fastly.jsdelivr.net/gh/AnnAngela/maa-job-training-list@master/data/assignments.snapshot.json",
    "https://cdn.jsdelivr.net/gh/AnnAngela/maa-job-training-list@master/data/assignments.snapshot.json",
)

# Exact rarity caps matching AnnAngela/maa-job-training-list
RARITY_CAPS: dict[int, dict[str, Any]] = {
    1: {"elite": 0, "level": 30, "skill": 0, "module": False},
    2: {"elite": 0, "level": 30, "skill": 0, "module": False},
    3: {"elite": 1, "level": 55, "skill": 7, "module": False},
    4: {"elite": 2, "level": 70, "skill": 10, "module": True},
    5: {"elite": 2, "level": 80, "skill": 10, "module": True},
    6: {"elite": 2, "level": 90, "skill": 10, "module": True},
}

SCORE_WEIGHTS: dict[str, int] = {
    "core_gain": 1000,
    "group_gain": 100,
    "unsatisfied_core": 50,
    "recent_core_demand": 10,
    "group_demand": 1,
}

GAP_WEIGHTS: dict[str, int] = {
    "missing": 1000,
    "elite": 200,
    "level": 20,
    "skill_level": 10,
    "module": 5,
}


def _atomic_write_json(path: Path, payload: Any, *, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp")
    raw = json.dumps(payload, ensure_ascii=False, indent=indent)
    tmp.write_text(raw, encoding="utf-8")
    os.replace(tmp, path)


def _parse_iso_timestamp(value: Any) -> float | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _normalize_oper_slot(oper: Any) -> dict[str, Any]:
    if not isinstance(oper, dict):
        return {"name": "", "skill": 0, "skill_usage": 0, "skill_times": 1, "requirements": {}}
    return {
        "name": str(oper.get("name") or "").strip(),
        "skill": int(oper["skill"]) if isinstance(oper.get("skill"), int) else 0,
        "skill_usage": int(oper["skill_usage"]) if isinstance(oper.get("skill_usage"), int) else 0,
        "skill_times": int(oper["skill_times"]) if isinstance(oper.get("skill_times"), int) else 1,
        "requirements": oper.get("requirements") if isinstance(oper.get("requirements"), dict) else {},
    }


def parse_prts_assignment_record(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize a raw PRTS /copilot/query record into compact assignment format."""
    raw_content = item.get("content")
    if isinstance(raw_content, dict):
        content = raw_content
    elif isinstance(raw_content, str) and raw_content.strip():
        try:
            content = json.loads(raw_content)
        except json.JSONDecodeError:
            content = {}
    else:
        content = {}
    doc = content.get("doc") if isinstance(content.get("doc"), dict) else {}
    opers = content.get("opers") if isinstance(content.get("opers"), list) else []
    groups = content.get("groups") if isinstance(content.get("groups"), list) else []
    return {
        "id": int(item.get("id") or 0),
        "uploaderId": str(item.get("uploader_id") or ""),
        "uploader": str(item.get("uploader") or ""),
        "uploadTime": str(item.get("upload_time") or ""),
        "views": int(item.get("views") or 0),
        "hotScore": int(item.get("hot_score") or 0),
        "title": str(doc.get("title") or content.get("stage_name") or ""),
        "stageName": str(content.get("stage_name") or ""),
        "required": [_normalize_oper_slot(op) for op in opers if isinstance(op, dict)],
        "groups": [
            {
                "name": str(gr.get("name") or ""),
                "opers": [_normalize_oper_slot(op) for op in (gr.get("opers") or []) if isinstance(op, dict)],
            }
            for gr in groups
            if isinstance(gr, dict)
        ],
    }


def _cap_for_operator_name(name: str, gamedata: ArknightsGameData | None) -> dict[str, Any] | None:
    if gamedata is None or not name:
        return None
    op = gamedata.get_operator(name)
    if not op:
        return None
    rarity = int(op.get("rarity") or 0)
    return RARITY_CAPS.get(rarity)


def standard_slot_requirements(slot: dict[str, Any], gamedata: ArknightsGameData | None = None) -> dict[str, Any]:
    """Standard-mode requirements (rarity cap elite/level/skill + Lv3 module if requested)."""
    cap = _cap_for_operator_name(str(slot.get("name") or ""), gamedata) or RARITY_CAPS[6]
    raw_req = slot.get("requirements") if isinstance(slot.get("requirements"), dict) else {}
    raw_mod = raw_req.get("module")
    mod = -1 if raw_mod is None else int(raw_mod)
    effective_mod = mod if cap["module"] else -1
    skill = int(slot.get("skill") or 0)
    return {
        "elite": cap["elite"],
        "level": cap["level"],
        "skill_level": cap["skill"] if skill >= 1 else 0,
        "module": effective_mod,
        "module_level": 3 if effective_mod > 0 else 0,
    }


def standardize_assignments(
    assignments: list[dict[str, Any]],
    gamedata: ArknightsGameData | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for a in assignments:
        out.append(
            {
                **a,
                "required": [
                    {**slot, "requirements": standard_slot_requirements(slot, gamedata)}
                    for slot in (a.get("required") or [])
                ],
                "groups": [
                    {
                        **gr,
                        "opers": [
                            {**slot, "requirements": standard_slot_requirements(slot, gamedata)}
                            for slot in (gr.get("opers") or [])
                        ],
                    }
                    for gr in (a.get("groups") or [])
                ],
            }
        )
    return out


def normalize_slot_requirements(slot: dict[str, Any], gamedata: ArknightsGameData | None = None) -> dict[str, int]:
    """Normalize slot requirements with implied elite inference and rarity-cap clamping."""
    req = slot.get("requirements") if isinstance(slot.get("requirements"), dict) else {}
    explicit_elite = int(req.get("elite") or 0)
    skill = int(slot.get("skill") or 0)
    skill_level = int(req.get("skill_level") or 0)
    raw_mod = req.get("module")
    module = -1 if raw_mod is None else int(raw_mod)
    module_level = int(req.get("module_level") or 0)
    level = int(req.get("level") or 0)

    cap = _cap_for_operator_name(str(slot.get("name") or ""), gamedata)
    if cap is not None:
        skill_level = min(skill_level, int(cap["skill"]))
        if not cap["module"]:
            module = -1

    elite = explicit_elite
    if skill >= 1:
        elite = max(elite, skill - 1)
    if skill_level > 7 or module > 0:
        elite = max(elite, 2)
    elif skill_level > 4:
        elite = max(elite, 1)

    if level > 80:
        elite = max(elite, 2)
    elif level > 50:
        elite = max(elite, 1)

    if cap is not None:
        elite = min(elite, int(cap["elite"]))

    return {
        "elite": elite,
        "level": level,
        "skill_level": skill_level if skill >= 1 else 0,
        "module": module,
        "module_level": module_level,
    }


def evaluate_slot(
    slot: dict[str, Any],
    user: OperatorBoxState | None,
    *,
    require_module: bool = False,
    gamedata: ArknightsGameData | None = None,
    is_perfect: bool = False,
) -> dict[str, Any]:
    """Check whether a player's operator satisfies a single assignment slot."""
    if is_perfect:
        return {"satisfied": True, "owned": True, "gaps": []}
    if user is None:
        return {"satisfied": False, "owned": False, "gaps": [{"type": "missing"}]}

    req = normalize_slot_requirements(slot, gamedata)
    gaps: list[dict[str, Any]] = []
    if user.elite < req["elite"]:
        gaps.append({"type": "elite", "required": req["elite"], "current": user.elite})
    # Lexicographic elite-level check: E2 Lv1 > E1 Lv80
    if user.elite <= req["elite"] and user.level < req["level"]:
        gaps.append({"type": "level", "required": req["level"], "current": user.level})
    if req["skill_level"] > 0:
        s_idx = int(slot.get("skill") or 0)
        cur_s = user.skill_level(s_idx)
        if cur_s < req["skill_level"]:
            gaps.append({"type": "skill_level", "skill": s_idx, "required": req["skill_level"], "current": cur_s})
    if require_module:
        req_mod = req["module"]
        if req_mod > 0:
            type_name = MODULE_CODE_TO_TYPE.get(req_mod, "")
            target_lv = req["module_level"] if req["module_level"] > 0 else 1
            cur_lv = user.unlocked_modules.get(type_name, 0) if type_name else user.max_module_level
            if cur_lv < target_lv:
                gaps.append({"type": "module", "module_type": type_name, "required": target_lv, "current": cur_lv})
        elif req_mod == 0:
            if user.max_module_level > 0:
                gaps.append({"type": "module", "required": 0, "current": user.max_module_level})

    return {"satisfied": len(gaps) == 0, "owned": True, "gaps": gaps}


def evaluate_assignment(
    assignment: dict[str, Any],
    user_lookup: Any,
    *,
    require_module: bool = False,
    gamedata: ArknightsGameData | None = None,
    perfect_name: str | None = None,
) -> dict[str, Any]:
    required_slots = assignment.get("required") or []
    groups = assignment.get("groups") or []

    req_results: list[dict[str, Any]] = []
    for slot in required_slots:
        sname = str(slot.get("name") or "")
        res = evaluate_slot(
            slot,
            user_lookup(sname),
            require_module=require_module,
            gamedata=gamedata,
            is_perfect=(perfect_name is not None and sname == perfect_name),
        )
        req_results.append({"slot": slot, "result": res})

    group_results: list[dict[str, Any]] = []
    for gr in groups:
        opers = gr.get("opers") or []
        g_res = []
        for slot in opers:
            sname = str(slot.get("name") or "")
            res = evaluate_slot(
                slot,
                user_lookup(sname),
                require_module=require_module,
                gamedata=gamedata,
                is_perfect=(perfect_name is not None and sname == perfect_name),
            )
            g_res.append({"slot": slot, "result": res})
        group_results.append(
            {
                "name": str(gr.get("name") or ""),
                "satisfied": any(item["result"]["satisfied"] for item in g_res) if g_res else True,
                "results": g_res,
            }
        )

    has_named = bool(required_slots or groups)
    ready = (
        all(item["result"]["satisfied"] for item in req_results)
        and all(gr["satisfied"] for gr in group_results)
        if has_named
        else True
    )
    return {
        "ready": ready,
        "has_named_requirements": has_named,
        "required_results": req_results,
        "group_results": group_results,
    }


def _merge_target_req(target: dict[str, Any], slot: dict[str, Any], req: dict[str, int]) -> None:
    if req["elite"] > target["elite"] or (req["elite"] == target["elite"] and req["level"] > target["level"]):
        target["elite"] = req["elite"]
        target["level"] = req["level"]
    pair = (req["elite"], req["level"])
    if pair not in target["level_pairs"]:
        target["level_pairs"].append(pair)

    s_idx = int(slot.get("skill") or 0)
    if req["skill_level"] > 0 and s_idx in (1, 2, 3):
        key = f"skill{s_idx}"
        target[key] = max(target[key], req["skill_level"])

    if req["module"] > 0:
        tname = MODULE_CODE_TO_TYPE.get(req["module"])
        if tname:
            mlv = req["module_level"] if req["module_level"] > 0 else 1
            target["modules"][tname] = max(target["modules"].get(tname, 0), mlv)


def _score_tier(score: int) -> str:
    if score >= 5000:
        return "极高"
    if score >= 1000:
        return "高"
    if score >= 100:
        return "中"
    return "低"


def analyze_training_priority(
    *,
    assignments: list[dict[str, Any]],
    box: SklandBoxSnapshot,
    gamedata: ArknightsGameData | None = None,
    recent_months: int | None = 6,
    recent_days_weight: int = 90,
    require_module: bool = False,
    standard_mode: bool = False,
    top_n: int = 15,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute marginal-gain training recommendations from PRTS assignments × player Box."""
    now = time.time() if now_ts is None else float(now_ts)

    # Filter by recent_months window if requested
    filtered: list[dict[str, Any]] = []
    if recent_months is not None and int(recent_months) > 0:
        cutoff_window = now - int(recent_months) * 30 * 86400
        for a in assignments:
            ts = _parse_iso_timestamp(a.get("uploadTime") or a.get("upload_time"))
            if ts is None or ts >= cutoff_window:
                filtered.append(a)
    else:
        filtered = list(assignments)

    working = standardize_assignments(filtered, gamedata) if standard_mode else filtered

    # Build fast lookup from name / char_id -> OperatorBoxState
    by_name: dict[str, OperatorBoxState] = {}
    by_cid: dict[str, OperatorBoxState] = {}
    for op in box.operators:
        if op.name:
            by_name[op.name] = op
        if op.char_id:
            by_cid[op.char_id] = op

    def _user_lookup(name: str) -> OperatorBoxState | None:
        if not name:
            return None
        hit = by_name.get(name) or by_cid.get(name)
        if hit is not None:
            return hit
        if gamedata is not None:
            cid = gamedata.resolve_char_id(name)
            if cid and cid in by_cid:
                return by_cid[cid]
        return None

    # Build demand index across working assignments
    recent_cutoff = now - max(1, int(recent_days_weight)) * 86400
    demand_by_name: dict[str, dict[str, Any]] = {}
    assignment_by_id: dict[int, dict[str, Any]] = {}
    base_results_by_id: dict[int, dict[str, Any]] = {}

    for idx_a, a in enumerate(working):
        aid = int(a.get("id") or -(idx_a + 1))
        assignment_by_id[aid] = a
        base_results_by_id[aid] = evaluate_assignment(
            a, _user_lookup, require_module=require_module, gamedata=gamedata
        )
        up_ts = _parse_iso_timestamp(a.get("uploadTime") or a.get("upload_time"))
        is_recent = (up_ts is not None and up_ts >= recent_cutoff)

        def _touch(op_name: str, kind: str) -> None:
            if not op_name:
                return
            rec = demand_by_name.get(op_name)
            if rec is None:
                rec = {
                    "name": op_name,
                    "core_demand": 0,
                    "group_demand": 0,
                    "recent_core_demand": 0,
                    "appearances": {},
                }
                demand_by_name[op_name] = rec
            if kind == "core":
                rec["core_demand"] += 1
                if is_recent:
                    rec["recent_core_demand"] += 1
            else:
                rec["group_demand"] += 1
            app = rec["appearances"].setdefault(aid, {"core": False, "group": False})
            app[kind] = True

        for slot in a.get("required") or []:
            _touch(str(slot.get("name") or "").strip(), "core")
        for gr in a.get("groups") or []:
            for slot in gr.get("opers") or []:
                _touch(str(slot.get("name") or "").strip(), "group")

    owned_rows: list[dict[str, Any]] = []
    missing_rows: list[dict[str, Any]] = []
    already_ready_owned = 0

    for name, demand in demand_by_name.items():
        user = _user_lookup(name)
        unsatisfied_core = 0
        core_gain = 0
        group_gain = 0
        total_gap = 0
        target: dict[str, Any] = {
            "elite": 0,
            "level": 0,
            "skill1": 0,
            "skill2": 0,
            "skill3": 0,
            "modules": {},
            "level_pairs": [],
        }

        for aid, app in demand["appearances"].items():
            assignment = assignment_by_id[aid]
            base = base_results_by_id[aid]

            for slot in assignment.get("required") or []:
                if str(slot.get("name") or "").strip() == name:
                    _merge_target_req(target, slot, normalize_slot_requirements(slot, gamedata))
            for gr in assignment.get("groups") or []:
                for slot in gr.get("opers") or []:
                    if str(slot.get("name") or "").strip() == name:
                        _merge_target_req(target, slot, normalize_slot_requirements(slot, gamedata))

            if base["ready"]:
                continue

            if app["core"]:
                if any(
                    str(item["slot"].get("name") or "").strip() == name and not item["result"]["satisfied"]
                    for item in base["required_results"]
                ):
                    unsatisfied_core += 1

            sim = evaluate_assignment(
                assignment,
                _user_lookup,
                require_module=require_module,
                gamedata=gamedata,
                perfect_name=name,
            )
            if sim["ready"]:
                if app["core"]:
                    core_gain += 1
                else:
                    group_gain += 1

            for item in base["required_results"]:
                if str(item["slot"].get("name") or "").strip() == name:
                    for g in item["result"]["gaps"]:
                        total_gap += GAP_WEIGHTS.get(g.get("type", ""), 1)
            for gr in base["group_results"]:
                for item in gr["results"]:
                    if str(item["slot"].get("name") or "").strip() == name:
                        for g in item["result"]["gaps"]:
                            total_gap += GAP_WEIGHTS.get(g.get("type", ""), 1)

        score = (
            core_gain * SCORE_WEIGHTS["core_gain"]
            + group_gain * SCORE_WEIGHTS["group_gain"]
            + unsatisfied_core * SCORE_WEIGHTS["unsatisfied_core"]
            + demand["recent_core_demand"] * SCORE_WEIGHTS["recent_core_demand"]
            + demand["group_demand"] * SCORE_WEIGHTS["group_demand"]
        )

        cid = user.char_id if user else (gamedata.resolve_char_id(name) if gamedata else None)
        op_meta = gamedata.get_operator(cid or name) if gamedata else None

        row: dict[str, Any] = {
            "char_id": cid or "",
            "name": name,
            "rarity": user.rarity if user else (int(op_meta["rarity"]) if op_meta else 0),
            "owned": user is not None,
            "score": score,
            "tier": _score_tier(score),
            "core_gain": core_gain,
            "group_gain": group_gain,
            "unsatisfied_core": unsatisfied_core,
            "core_demand": demand["core_demand"],
            "recent_core_demand": demand["recent_core_demand"],
            "group_demand": demand["group_demand"],
            "total_gap": total_gap,
            "current": (
                {
                    "elite": user.elite,
                    "level": user.level,
                    "skill1": user.skill1,
                    "skill2": user.skill2,
                    "skill3": user.skill3,
                    "modules": user.unlocked_modules,
                }
                if user is not None
                else None
            ),
            "target": {
                "elite": target["elite"],
                "level": target["level"],
                "skill1": target["skill1"],
                "skill2": target["skill2"],
                "skill3": target["skill3"],
                "modules": target["modules"],
            },
            "_level_pairs": target["level_pairs"],
        }

        if user is not None:
            if total_gap == 0 and core_gain == 0 and group_gain == 0 and unsatisfied_core == 0:
                already_ready_owned += 1
            else:
                owned_rows.append(row)
        else:
            missing_rows.append(row)

    # Sort owned: highest marginal gain score first, tie-break by smallest total_gap
    owned_rows.sort(key=lambda r: (-r["score"], -r["core_gain"], r["total_gap"], r["name"]))
    missing_rows.sort(key=lambda r: (-r["score"], -r["unsatisfied_core"], -r["recent_core_demand"], r["name"]))

    limit = max(1, min(50, int(top_n)))
    top_owned = owned_rows[:limit]
    top_missing = missing_rows[: min(limit, 15)]

    # Attach compact incremental material preview for top owned recommendations
    if gamedata is not None:
        item_names = gamedata.item_name_map()
        for row in top_owned:
            ref = row["char_id"] or row["name"]
            if gamedata.get_operator(ref) is None:
                continue
            try:
                bd = gamedata.calculate_operator_cost(
                    ref,
                    current=row["current"],
                    target={**row["target"], "level_pairs": row["_level_pairs"]},
                    require_module=require_module,
                )
                row["cost_preview"] = {
                    "notes": bd.notes,
                    "lmd": bd.total_lmd,
                    "exp": bd.total_exp,
                    "key_materials": [
                        {"id": iid, "name": item_names.get(iid, iid), "count": cnt}
                        for iid, cnt in sorted(bd.total_items.items(), key=lambda kv: (-kv[1], kv[0]))
                        if iid not in ("4001", "2003") and cnt > 0
                    ][:6],
                }
            except Exception as exc:
                logger.debug("Skipping cost preview for %s: %s", ref, exc)

    # Clean internal helper key
    for row in top_owned + top_missing:
        row.pop("_level_pairs", None)

    ready_count = sum(1 for res in base_results_by_id.values() if res["ready"])
    total_a = len(working)
    return {
        "summary": {
            "total_assignments": total_a,
            "ready_count": ready_count,
            "not_ready_count": total_a - ready_count,
            "coverage_rate": round(ready_count / total_a, 4) if total_a > 0 else 1.0,
            "involved_operators": len(demand_by_name),
            "owned_needing_upgrade": len(owned_rows),
            "owned_already_ready": already_ready_owned,
            "missing_operators": len(missing_rows),
            "filters": {
                "recent_months": recent_months,
                "require_module": require_module,
                "standard_mode": standard_mode,
            },
        },
        "recommended_owned": top_owned,
        "missing_high_frequency": top_missing,
    }


def _build_mock_assignments() -> list[dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).isoformat()
    return [
        {
            "id": 90001,
            "uploaderId": "7661",
            "uploader": "萨拉托加",
            "uploadTime": now_iso,
            "views": 12000,
            "hotScore": 500,
            "title": "DS-8 摆完挂机",
            "stageName": "act56side_08",
            "required": [
                {"name": "维什戴尔", "skill": 3, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                {"name": "凯尔希", "skill": 3, "requirements": {"elite": 2, "level": 60, "skill_level": 10, "module": 1, "module_level": 3}},
            ],
            "groups": [],
        },
        {
            "id": 90002,
            "uploaderId": "7661",
            "uploader": "萨拉托加",
            "uploadTime": now_iso,
            "views": 9500,
            "hotScore": 420,
            "title": "DS-EX-8 挂机",
            "stageName": "act56side_ex08",
            "required": [
                {"name": "逻各斯", "skill": 3, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                {"name": "凯尔希", "skill": 3, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
            ],
            "groups": [
                {
                    "name": "先锋回费",
                    "opers": [
                        {"name": "伊内丝", "skill": 2, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                        {"name": "桃金娘", "skill": 1, "requirements": {"elite": 2, "level": 40, "skill_level": 10}},
                    ],
                }
            ],
        },
        {
            "id": 90003,
            "uploaderId": "7661",
            "uploader": "萨拉托加",
            "uploadTime": now_iso,
            "views": 8800,
            "hotScore": 390,
            "title": "DS-EX-6 突袭",
            "stageName": "act56side_ex06",
            "required": [
                {"name": "伊内丝", "skill": 2, "requirements": {"elite": 2, "level": 60, "skill_level": 10}},
                {"name": "林", "skill": 3, "requirements": {"elite": 2, "level": 60, "skill_level": 10, "module": 1, "module_level": 3}},
            ],
            "groups": [],
        },
    ]


class PRTSAssignmentRepository:
    """Snapshot + PRTS incremental delta loader for uploader copilot assignments."""

    def __init__(
        self,
        cache_dir: str | Path = r"data\arknights_gamedata",
        *,
        prts_base_url: str = "https://prts.maa.plus",
        default_uploader_id: str = DEFAULT_UPLOADER_ID,
        snapshot_mirrors: tuple[str, ...] = DEFAULT_SNAPSHOT_MIRRORS,
        cache_ttl_seconds: float = 3600.0,
        mock_mode: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.prts_base_url = prts_base_url.rstrip("/")
        self.default_uploader_id = str(default_uploader_id or DEFAULT_UPLOADER_ID).strip()
        self.snapshot_mirrors = tuple(snapshot_mirrors)
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self.mock_mode = bool(mock_mode)
        self._external_client = http_client

    def _cache_path(self, uploader_id: str) -> Path:
        safe = "".join(ch for ch in str(uploader_id) if ch.isalnum() or ch in ("_", "-")) or DEFAULT_UPLOADER_ID
        return self.cache_dir / f"assignments_{safe}.json"

    def _load_local_cache(self, uploader_id: str) -> dict[str, Any] | None:
        path = self._cache_path(uploader_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("assignments"), list):
                return data
        except Exception as exc:
            logger.warning("Failed to read assignment cache %s: %s", path, exc)
        return None

    async def _http_get_json(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._external_client is not None:
            resp = await self._external_client.get(url, params=params, timeout=30.0)
            resp.raise_for_status()
            return resp.json()
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()

    async def _fetch_default_snapshot(self) -> dict[str, Any] | None:
        for url in self.snapshot_mirrors:
            try:
                data = await self._http_get_json(url)
                if isinstance(data, dict) and isinstance(data.get("assignments"), list):
                    return data
            except Exception as exc:
                logger.warning("Snapshot mirror failed (%s): %s", url, exc)
        return None

    async def _fetch_prts_delta(
        self,
        uploader_id: str,
        *,
        known_max_id: int | None = None,
        max_pages: int = 80,
    ) -> tuple[list[dict[str, Any]], str]:
        delta: list[dict[str, Any]] = []
        uploader_name = ""
        page = 1
        while page <= max_pages:
            payload = await self._http_get_json(
                f"{self.prts_base_url}/copilot/query",
                params={
                    "page": page,
                    "limit": 100,
                    "uploaderId": uploader_id,
                    "desc": "true",
                    "orderBy": "id",
                },
            )
            data = payload.get("data") if isinstance(payload, dict) else None
            items = data.get("data") if isinstance(data, dict) else None
            if not isinstance(items, list):
                break
            if not uploader_name:
                for it in items:
                    if isinstance(it, dict) and it.get("uploader"):
                        uploader_name = str(it["uploader"]).strip()
                        break

            reached_baseline = False
            for it in items:
                if not isinstance(it, dict):
                    continue
                iid = int(it.get("id") or 0)
                if known_max_id is not None and iid <= known_max_id:
                    reached_baseline = True
                    break
                delta.append(parse_prts_assignment_record(it))

            if reached_baseline or not data.get("has_next") or not items:
                break
            page += 1
        return delta, uploader_name

    async def get_assignments(
        self,
        uploader_id: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Return merged assignments for uploader_id (baseline snapshot + PRTS incremental delta)."""
        uid = str(uploader_id or self.default_uploader_id).strip() or DEFAULT_UPLOADER_ID

        if self.mock_mode and self._external_client is None:
            items = _build_mock_assignments()
            return {
                "uploader_id": uid,
                "uploader": "萨拉托加" if uid == "7661" else f"作者#{uid}",
                "source": "mock",
                "total": len(items),
                "delta_added": 0,
                "assignments": items,
            }

        cached = self._load_local_cache(uid)
        if not force_refresh and cached is not None:
            age = time.time() - float(cached.get("fetched_ts") or 0.0)
            if age < self.cache_ttl_seconds and cached.get("assignments"):
                return {
                    "uploader_id": uid,
                    "uploader": str(cached.get("uploader") or ""),
                    "source": "local_cache",
                    "total": len(cached["assignments"]),
                    "delta_added": 0,
                    "assignments": cached["assignments"],
                }

        base_assignments: list[dict[str, Any]] = list(cached["assignments"]) if cached else []
        uploader_name = str(cached.get("uploader") or "") if cached else ""
        source = "cache" if cached else "prts"

        # Seed default uploader (7661) from baseline snapshot if we have no local cache yet
        if not base_assignments and uid == DEFAULT_UPLOADER_ID:
            snap = await self._fetch_default_snapshot()
            if snap and snap.get("assignments"):
                base_assignments = list(snap["assignments"])
                uploader_name = str(snap.get("uploader") or uploader_name)
                source = "snapshot+delta"

        known_max_id = max((int(a.get("id") or 0) for a in base_assignments), default=None)
        delta_added = 0
        warning = ""
        try:
            delta, live_uploader = await self._fetch_prts_delta(uid, known_max_id=known_max_id)
            if live_uploader:
                uploader_name = live_uploader
            if delta:
                seen_ids = {int(a.get("id") or 0) for a in delta}
                merged = delta + [a for a in base_assignments if int(a.get("id") or 0) not in seen_ids]
                merged.sort(key=lambda a: int(a.get("id") or 0), reverse=True)
                base_assignments = merged
                delta_added = len(delta)
            if source == "cache":
                source = "cache+delta"
        except Exception as exc:
            logger.warning("PRTS incremental fetch failed for uploaderId=%s: %s", uid, exc)
            if not base_assignments:
                raise RuntimeError(f"无法从 PRTS 作业站拉取 uploaderId={uid} 的作业列表：{exc}") from exc
            source = "snapshot_offline_fallback"
            warning = f"PRTS 实时增量拉取失败，已优雅回退本地快照（{exc}）。"

        payload = {
            "uploader_id": uid,
            "uploader": uploader_name or ("萨拉托加" if uid == "7661" else f"作者#{uid}"),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "fetched_ts": time.time(),
            "total": len(base_assignments),
            "assignments": base_assignments,
        }
        try:
            _atomic_write_json(self._cache_path(uid), payload, indent=None)
        except Exception as exc:
            logger.warning("Failed to save assignment cache for uploaderId=%s: %s", uid, exc)

        out = {
            "uploader_id": payload["uploader_id"],
            "uploader": payload["uploader"],
            "source": source,
            "total": len(base_assignments),
            "delta_added": delta_added,
            "assignments": base_assignments,
        }
        if warning:
            out["warning"] = warning
        return out


class TrainingPlanStore:
    """Persistent operator training queue stored in data/arknights_plans.json."""

    def __init__(
        self,
        plans_file: str | Path = r"data\arknights_plans.json",
        gamedata: ArknightsGameData | None = None,
    ) -> None:
        self.plans_file = Path(plans_file)
        self.gamedata = gamedata

    def _read(self) -> dict[str, Any]:
        if not self.plans_file.is_file():
            return {"updated_at": "", "items": []}
        try:
            data = json.loads(self.plans_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                return data
        except Exception as exc:
            logger.warning("Failed to parse training plans file %s: %s", self.plans_file, exc)
        return {"updated_at": "", "items": []}

    def _write(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        for idx, item in enumerate(items, 1):
            item["priority"] = idx
        payload = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "items": items,
        }
        _atomic_write_json(self.plans_file, payload, indent=2)
        return payload

    def _resolve_op(self, name_or_id: str) -> tuple[str, str]:
        raw = str(name_or_id or "").strip()
        if not raw:
            raise ValueError("干员名称或 char_id 不能为空。")
        if self.gamedata is not None:
            op = self.gamedata.get_operator(raw)
            if op is not None:
                return str(op["char_id"]), str(op["name"])
        return raw, raw

    def list_plans(self) -> dict[str, Any]:
        data = self._read()
        return {
            "plans_file": str(self.plans_file),
            "updated_at": data.get("updated_at", ""),
            "count": len(data["items"]),
            "items": list(data["items"]),
        }

    def add_or_update(
        self,
        operator: str,
        target: dict[str, Any] | OperatorTrainingTarget,
        *,
        priority: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        cid, cname = self._resolve_op(operator)
        tgt = target if isinstance(target, OperatorTrainingTarget) else OperatorTrainingTarget.from_dict(target)
        data = self._read()
        items: list[dict[str, Any]] = list(data["items"])

        existing_idx = next(
            (i for i, it in enumerate(items) if it.get("char_id") == cid or it.get("name") == cname),
            None,
        )
        record = {
            "char_id": cid,
            "name": cname,
            "priority": 1,
            "target": tgt.to_dict(),
            "note": str(note or "").strip(),
        }
        if existing_idx is not None:
            if not record["note"]:
                record["note"] = str(items[existing_idx].get("note") or "")
            items.pop(existing_idx)
            insert_at = (
                max(0, min(len(items), int(priority) - 1))
                if priority is not None
                else existing_idx
            )
            items.insert(insert_at, record)
            action = "updated"
        else:
            if priority is not None:
                insert_at = max(0, min(len(items), int(priority) - 1))
                items.insert(insert_at, record)
            else:
                items.append(record)
            action = "added"

        saved = self._write(items)
        return {"action": action, "item": record, "count": len(saved["items"]), "items": saved["items"]}

    def remove(self, operator: str) -> dict[str, Any]:
        cid, cname = self._resolve_op(operator)
        data = self._read()
        items = list(data["items"])
        new_items = [it for it in items if it.get("char_id") != cid and it.get("name") != cname and it.get("name") != operator]
        removed = len(items) - len(new_items)
        saved = self._write(new_items)
        return {"removed": removed, "operator": cname, "count": len(saved["items"]), "items": saved["items"]}

    def reorder(self, order: list[str]) -> dict[str, Any]:
        data = self._read()
        items = list(data["items"])
        by_key: dict[str, dict[str, Any]] = {}
        for it in items:
            by_key[str(it.get("char_id") or "")] = it
            by_key[str(it.get("name") or "")] = it

        ordered: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for ref in order:
            cid, cname = self._resolve_op(ref)
            hit = by_key.get(cid) or by_key.get(cname) or by_key.get(ref)
            if hit is not None and hit["char_id"] not in seen_ids:
                ordered.append(hit)
                seen_ids.add(hit["char_id"])
        for it in items:
            if it["char_id"] not in seen_ids:
                ordered.append(it)
                seen_ids.add(it["char_id"])

        saved = self._write(ordered)
        return {"reordered": True, "count": len(saved["items"]), "items": saved["items"]}

    def clear(self) -> dict[str, Any]:
        saved = self._write([])
        return {"cleared": True, "count": 0, "items": saved["items"]}


# ---------------------------------------------------------------------------
# Penguin Statistics Global Farming & Synthesis Planner (Phase 4)
# ---------------------------------------------------------------------------

PENGUIN_API_MIRRORS: tuple[str, ...] = (
    "https://penguin-stats.cn/PenguinStats/api/v2",
    "https://penguin-stats.io/PenguinStats/api/v2",
)
DEFAULT_PENGUIN_PLANNER_URL = "https://planner.penguin-stats.io/plan"

# Fixed sanity estimates for non-LP resource stages (CN standard)
SANITY_PER_DAY = 240.0  # 1 sanity per 6 minutes
LMD_PER_CE6_RUN = 10000.0
SANITY_PER_CE6_RUN = 36.0
EXP_PER_LS6_RUN = 10000.0
SANITY_PER_LS6_RUN = 36.0
SANITY_PER_CHIP_RUN = 36.0  # PR-X-2 drops 1 chip pack (avg ~18 sanity/chip -> 36 for 2)

# Chip item ID -> MAA navigable resource stage
CHIP_STAGE_MAP: dict[str, str] = {
    "3211": "PR-C-1", "3212": "PR-C-2", "3213": "PR-C-2",  # 先锋
    "3221": "PR-D-1", "3222": "PR-D-2", "3223": "PR-D-2",  # 近卫
    "3231": "PR-A-1", "3232": "PR-A-2", "3233": "PR-A-2",  # 重装
    "3241": "PR-B-1", "3242": "PR-B-2", "3243": "PR-B-2",  # 狙击
    "3251": "PR-B-1", "3252": "PR-B-2", "3253": "PR-B-2",  # 术师
    "3261": "PR-A-1", "3262": "PR-A-2", "3263": "PR-A-2",  # 医疗
    "3271": "PR-C-1", "3272": "PR-C-2", "3273": "PR-C-2",  # 辅助
    "3281": "PR-D-1", "3282": "PR-D-2", "3283": "PR-D-2",  # 特种
}

# Penguin stageId -> MAA Fight stage code for daily supply stages
_PENGUIN_SUPPLY_STAGE_CODES: dict[str, str] = {
    "wk_fly_5": "CA-5",
    "wk_melee_5": "SK-5",
    "wk_kc_6": "CE-6",
    "wk_kc_5": "CE-5",
    "wk_toxic_6": "LS-6",
    "wk_toxic_5": "LS-5",
    "wk_armor_5": "AP-5",
    "pro_a_1": "PR-A-1",
    "pro_a_2": "PR-A-2",
    "pro_b_1": "PR-B-1",
    "pro_b_2": "PR-B-2",
    "pro_c_1": "PR-C-1",
    "pro_c_2": "PR-C-2",
    "pro_d_1": "PR-D-1",
    "pro_d_2": "PR-D-2",
}


def _extract_rejected_item_id(reason: str) -> str | None:
    s = str(reason or "").strip()
    if len(s) >= 3 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    if len(s) >= 3 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return None


def _compute_owned_exp(owned: dict[str, int]) -> int:
    total = 0
    for iid, val in EXP_ITEM_VALUES.items():
        cnt = int(owned.get(iid) or 0)
        if cnt > 0:
            total += cnt * val
    return total


class PenguinPlannerClient:
    """Global material farming & workshop synthesis solver backed by Penguin Statistics (+ offline fallback)."""

    def __init__(
        self,
        cache_dir: str | Path = r"data\arknights_gamedata",
        *,
        planner_url: str = DEFAULT_PENGUIN_PLANNER_URL,
        api_base: str = PENGUIN_API_MIRRORS[0],
        cache_ttl_seconds: float = 12 * 3600.0,
        mock_mode: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.planner_url = planner_url
        bases = [api_base.rstrip("/")] if api_base else []
        for m in PENGUIN_API_MIRRORS:
            if m not in bases:
                bases.append(m)
        self.api_bases = tuple(bases)
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self.mock_mode = bool(mock_mode)
        self._external_client = http_client

        self._meta_cache: dict[str, Any] | None = None

    @property
    def _cache_path(self) -> Path:
        return self.cache_dir / "penguin_meta_cache.json"

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        errors: list[str] = []
        for base in self.api_bases:
            url = f"{base}{path}"
            try:
                if self._external_client is not None:
                    resp = await self._external_client.get(url, params=params, timeout=25.0)
                    resp.raise_for_status()
                    return resp.json()
                async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
                    resp = await client.get(url, params=params)
                    resp.raise_for_status()
                    return resp.json()
            except Exception as exc:
                errors.append(f"{base}: {exc}")
        raise RuntimeError(f"企鹅物流接口 {path} 请求失败：{' | '.join(errors)}")

    async def _post_plan(self, body: dict[str, Any]) -> dict[str, Any]:
        if self._external_client is not None:
            resp = await self._external_client.post(self.planner_url, json=body, timeout=30.0)
            resp.raise_for_status()
            return resp.json()
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            resp = await client.post(self.planner_url, json=body)
            resp.raise_for_status()
            return resp.json()

    def _load_disk_meta(self) -> dict[str, Any] | None:
        if not self._cache_path.is_file():
            return None
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("stages"), dict):
                return data
        except Exception as exc:
            logger.warning("Failed to load Penguin meta cache %s: %s", self._cache_path, exc)
        return None

    def _build_mock_meta(self) -> dict[str, Any]:
        return {
            "updated_ts": time.time(),
            "planner_item_ids": [
                "30011", "30012", "30013", "30014", "30022", "30052", "30053",
                "30064", "30074", "30094", "30115", "30135", "30145", "31014", "31034",
                "3301", "3302", "3303",
            ],
            "stages": {
                "main_01-07": {"stage_id": "main_01-07", "code": "1-7", "ap_cost": 6, "is_event": False},
                "wk_fly_5": {"stage_id": "wk_fly_5", "code": "CA-5", "ap_cost": 30, "is_event": False},
                "act56side_08": {"stage_id": "act56side_08", "code": "DS-8", "ap_cost": 18, "is_event": True},
            },
            "matrix": [
                {"stageId": "main_01-07", "itemId": "30012", "quantity": 1250, "times": 1000},
                {"stageId": "act56side_08", "itemId": "30074", "quantity": 750, "times": 1000},
                {"stageId": "wk_fly_5", "itemId": "3303", "quantity": 1500, "times": 1000},
            ],
        }

    async def ensure_metadata(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Load or refresh Penguin Statistics CN items, stages (incl. active event flags), and drop matrix."""
        if self.mock_mode and self._external_client is None:
            self._meta_cache = self._build_mock_meta()
            return self._meta_cache

        if not force_refresh and self._meta_cache is not None:
            if (time.time() - float(self._meta_cache.get("updated_ts") or 0.0)) < self.cache_ttl_seconds:
                return self._meta_cache

        disk = self._load_disk_meta()
        if not force_refresh and disk is not None:
            if (time.time() - float(disk.get("updated_ts") or 0.0)) < self.cache_ttl_seconds:
                self._meta_cache = disk
                return disk

        try:
            raw_items = await self._get_json("/items")
            raw_stages = await self._get_json("/stages")
            raw_matrix = await self._get_json("/result/matrix", params={"server": "CN"})
            now_ms = int(time.time() * 1000)

            planner_ids: list[str] = []
            for it in raw_items if isinstance(raw_items, list) else []:
                if not isinstance(it, dict):
                    continue
                iid = str(it.get("itemId") or "").strip()
                itype = str(it.get("itemType") or "").upper()
                if not iid:
                    continue
                if (itype == "MATERIAL" and len(iid) == 5) or itype == "ARKPLANNER" or iid in ("3301", "3302", "3303"):
                    planner_ids.append(iid)

            stages_map: dict[str, dict[str, Any]] = {}
            for st in raw_stages if isinstance(raw_stages, list) else []:
                if not isinstance(st, dict):
                    continue
                sid = str(st.get("stageId") or "").strip()
                if not sid:
                    continue
                code = str(st.get("code") or _PENGUIN_SUPPLY_STAGE_CODES.get(sid) or sid).strip()
                ap_cost = int(st.get("apCost") or 0)
                ex_cn = ((st.get("existence") or {}).get("CN")) or {}
                open_t = ex_cn.get("openTime")
                close_t = ex_cn.get("closeTime")
                is_open_cn = bool(ex_cn.get("exist", True)) and (open_t is None or open_t <= now_ms) and (close_t is None or close_t >= now_ms)
                is_event = bool(close_t is not None and is_open_cn)
                stages_map[sid] = {
                    "stage_id": sid,
                    "code": code,
                    "ap_cost": ap_cost,
                    "is_event": is_event,
                    "is_open_cn": is_open_cn,
                    "zone_id": str(st.get("zoneId") or ""),
                }

            matrix_entries = raw_matrix.get("matrix") if isinstance(raw_matrix, dict) else []
            compact_matrix = [
                {
                    "stageId": str(m.get("stageId") or ""),
                    "itemId": str(m.get("itemId") or ""),
                    "quantity": int(m.get("quantity") or 0),
                    "times": int(m.get("times") or 0),
                }
                for m in (matrix_entries or [])
                if isinstance(m, dict) and int(m.get("times") or 0) >= 50 and int(m.get("quantity") or 0) > 0
            ]

            meta = {
                "updated_ts": time.time(),
                "planner_item_ids": sorted(set(planner_ids)),
                "stages": stages_map,
                "matrix": compact_matrix,
            }
            self._meta_cache = meta
            try:
                _atomic_write_json(self._cache_path, meta, indent=None)
            except Exception as exc:
                logger.warning("Failed to persist Penguin meta cache: %s", exc)
            return meta
        except Exception as exc:
            logger.warning("Penguin metadata refresh failed: %s", exc)
            if disk is not None:
                self._meta_cache = disk
                return disk
            return self._build_mock_meta()

    def _offline_fallback_plan(
        self,
        *,
        lp_required: dict[str, int],
        lp_owned: dict[str, int],
        meta: dict[str, Any],
        gamedata: ArknightsGameData,
    ) -> dict[str, Any]:
        """Offline fallback using local workshop_formulas + cached Penguin CN drop matrix."""
        formulas = gamedata.workshop_formulas or {}
        inv = {k: int(v) for k, v in lp_owned.items() if int(v) > 0}
        syntheses_map: dict[str, dict[str, Any]] = {}
        raw_needed: dict[str, int] = {}

        # Step 1: Index best sanity-per-drop stage per item from cached CN drop matrix
        stages_meta = meta.get("stages") or {}
        best_stage_for_item: dict[str, tuple[float, str, float, int]] = {}
        for entry in meta.get("matrix") or []:
            sid = str(entry.get("stageId") or "")
            iid = str(entry.get("itemId") or "")
            times = int(entry.get("times") or 0)
            qty = int(entry.get("quantity") or 0)
            st = stages_meta.get(sid)
            if not st or not st.get("is_open_cn", True) or times <= 0 or qty <= 0:
                continue
            ap = int(st.get("ap_cost") or 0)
            if ap <= 0:
                continue
            rate = qty / times
            ap_per_drop = ap / rate
            # Slight preference for currently open event stages
            eff = ap_per_drop * (0.95 if st.get("is_event") else 1.0)
            prev = best_stage_for_item.get(iid)
            if prev is None or eff < prev[0]:
                best_stage_for_item[iid] = (eff, sid, rate, ap)

        # Step 2: Top-down rarity-ordered consumption & multi-level workshop formula expansion
        def _item_rarity(iid: str) -> int:
            return int((gamedata.items.get(iid) or {}).get("rarity") or 0)

        pending: dict[str, int] = {str(k): int(v) for k, v in lp_required.items() if int(v) > 0}
        crafted_seen: set[str] = set()
        while pending:
            iid = sorted(pending.keys(), key=lambda x: (-_item_rarity(x), x))[0]
            need = pending.pop(iid, 0)
            if need <= 0:
                continue
            have = inv.get(iid, 0)
            used = min(have, need)
            inv[iid] = have - used
            deficit = need - used
            if deficit <= 0:
                continue

            formula = formulas.get(iid)
            should_craft = bool(
                formula
                and formula.get("costs")
                and iid not in crafted_seen
                and (_item_rarity(iid) >= 4 or iid not in best_stage_for_item)
            )
            if should_craft:
                crafted_seen.add(iid)
                out_cnt = max(1, int(formula.get("count") or 1))
                craft_times = math.ceil(deficit / out_cnt)
                syn_rec = syntheses_map.setdefault(iid, {"target": iid, "count": 0, "materials": {}})
                syn_rec["count"] += craft_times
                for c in formula["costs"]:
                    cid = str(c["id"])
                    ccnt = int(c["count"]) * craft_times
                    syn_rec["materials"][cid] = syn_rec["materials"].get(cid, 0) + ccnt
                    pending[cid] = pending.get(cid, 0) + ccnt
            else:
                raw_needed[iid] = raw_needed.get(iid, 0) + deficit

        syntheses = list(syntheses_map.values())

        # Step 3: Map remaining deficits to best farmable stages
        stage_runs: dict[str, int] = {}
        stage_drops: dict[str, dict[str, float]] = {}
        unresolved: dict[str, int] = {}
        total_ap = 0

        for iid, deficit in raw_needed.items():
            if deficit <= 0:
                continue
            best = best_stage_for_item.get(iid)
            if best is None:
                unresolved[iid] = deficit
                continue
            _, sid, rate, ap = best
            runs = max(1, math.ceil(deficit / rate))
            stage_runs[sid] = stage_runs.get(sid, 0) + runs
            stage_drops.setdefault(sid, {})[iid] = round(runs * rate, 1)
            total_ap += runs * ap

        stages_out = [
            {"stageId": sid, "stage": sid, "count": str(cnt), "items": {k: str(v) for k, v in stage_drops.get(sid, {}).items()}}
            for sid, cnt in sorted(stage_runs.items(), key=lambda kv: -kv[1])
        ]
        return {
            "cost": total_ap,
            "gcost": sum(int((formulas.get(s["target"]) or {}).get("gold_cost") or 0) * int(s["count"]) for s in syntheses),
            "gold": 0,
            "exp": 0,
            "stages": stages_out,
            "syntheses": syntheses,
            "unresolved_offline": unresolved,
        }

    async def solve(
        self,
        *,
        required_items: dict[str, int],
        owned_items: dict[str, int],
        total_exp_required: int,
        gamedata: ArknightsGameData,
        exp_demand: bool = True,
        gold_demand: bool = True,
        extra_outc: bool = True,
        exclude_stages: list[str] | None = None,
    ) -> dict[str, Any]:
        """Submit raw owned inventory + total required materials directly to Penguin Statistics LP."""
        meta = await self.ensure_metadata()
        supported_ids = set(meta.get("planner_item_ids") or [])
        stages_meta = meta.get("stages") or {}
        item_names = gamedata.item_name_map()

        # Partition items into Penguin LP items vs fixed/non-LP items (LMD, EXP, chips, module blocks)
        lp_required: dict[str, int] = {}
        non_lp_required: dict[str, int] = {}
        for iid, cnt in (required_items or {}).items():
            c = int(cnt or 0)
            if c <= 0:
                continue
            if iid in supported_ids:
                lp_required[iid] = lp_required.get(iid, 0) + c
            else:
                non_lp_required[iid] = non_lp_required.get(iid, 0) + c

        lp_owned: dict[str, int] = {
            iid: int(cnt)
            for iid, cnt in (owned_items or {}).items()
            if iid in supported_ids and int(cnt or 0) > 0
        }

        planner_mode = "penguin_online_lp"
        planner_warning = ""
        raw_plan: dict[str, Any] = {"cost": 0, "gcost": 0, "gold": 0, "exp": 0, "stages": [], "syntheses": []}

        if lp_required:
            if self.mock_mode and self._external_client is None:
                planner_mode = "mock_offline_lp"
                raw_plan = self._offline_fallback_plan(
                    lp_required=lp_required, lp_owned=lp_owned, meta=meta, gamedata=gamedata
                )
            else:
                # Up to 3 self-healing retries in case upstream Penguin rejects a brand-new item ID
                req_copy = dict(lp_required)
                own_copy = dict(lp_owned)
                solved = False
                for _attempt in range(3):
                    if not req_copy:
                        solved = True
                        break
                    body: dict[str, Any] = {
                        "required": req_copy,
                        "owned": own_copy,
                        "extra_outc": bool(extra_outc),
                        "exp_demand": bool(exp_demand),
                        "gold_demand": bool(gold_demand),
                        "input_lang": "id",
                        "output_lang": "id",
                        "server": "CN",
                    }
                    if exclude_stages:
                        body["exclude"] = list(exclude_stages)
                    try:
                        resp = await self._post_plan(body)
                        if resp.get("error"):
                            bad_id = _extract_rejected_item_id(str(resp.get("reason") or ""))
                            if bad_id and (bad_id in req_copy or bad_id in own_copy):
                                removed_cnt = req_copy.pop(bad_id, 0)
                                own_copy.pop(bad_id, None)
                                if removed_cnt > 0:
                                    non_lp_required[bad_id] = non_lp_required.get(bad_id, 0) + removed_cnt
                                continue
                            raise RuntimeError(f"Penguin planner returned error: {resp.get('reason')}")
                        raw_plan = resp
                        solved = True
                        break
                    except Exception as exc:
                        logger.warning("Penguin online LP failed (%s); falling back to offline solver.", exc)
                        planner_mode = "offline_fallback"
                        planner_warning = f"企鹅物流在线规划暂不可用，已切换本地掉落矩阵与加工站配方离线估算（{exc}）。"
                        raw_plan = self._offline_fallback_plan(
                            lp_required=req_copy, lp_owned=own_copy, meta=meta, gamedata=gamedata
                        )
                        solved = True
                        break
                if not solved:
                    planner_mode = "offline_fallback"
                    raw_plan = self._offline_fallback_plan(
                        lp_required=req_copy, lp_owned=own_copy, meta=meta, gamedata=gamedata
                    )

        # Format stages & highlight active event stages
        formatted_stages: list[dict[str, Any]] = []
        suggested_maa_stages: list[str] = []
        for st in raw_plan.get("stages") or []:
            sid = str(st.get("stageId") or st.get("stage") or "").strip()
            cnt_f = float(st.get("count") or 0)
            runs = int(math.ceil(cnt_f)) if cnt_f > 0 else 0
            if not sid or runs <= 0:
                continue
            smeta = stages_meta.get(sid) or {}
            code = str(smeta.get("code") or _PENGUIN_SUPPLY_STAGE_CODES.get(sid) or sid)
            ap_cost = int(smeta.get("ap_cost") or 0)
            is_event = bool(smeta.get("is_event", False))
            drops = []
            for iid, q in (st.get("items") or {}).items():
                qf = float(q or 0)
                if qf > 0:
                    drops.append({"id": str(iid), "name": item_names.get(str(iid), str(iid)), "expected": round(qf, 1)})
            drops.sort(key=lambda x: -x["expected"])
            formatted_stages.append(
                {
                    "stage_id": sid,
                    "code": code,
                    "runs": runs,
                    "ap_cost": ap_cost,
                    "estimated_sanity": runs * ap_cost if ap_cost > 0 else None,
                    "is_event_stage": is_event,
                    "expected_drops": drops[:8],
                }
            )
            if code not in suggested_maa_stages:
                suggested_maa_stages.append(code)

        # Prioritize active event stages first for MAA Fight suggestions (deduplicated, preserving order)
        formatted_stages.sort(key=lambda s: (0 if s["is_event_stage"] else 1, -s["runs"]))
        suggested_maa_stages = list(dict.fromkeys(s["code"] for s in formatted_stages if s["code"]))

        # Format workshop syntheses
        formatted_syntheses: list[dict[str, Any]] = []
        for syn in raw_plan.get("syntheses") or []:
            tid = str(syn.get("target") or "").strip()
            cnt_f = float(syn.get("count") or 0)
            cnt = int(math.ceil(cnt_f)) if cnt_f > 0 else 0
            if not tid or cnt <= 0:
                continue
            mats = [
                {"id": str(mid), "name": item_names.get(str(mid), str(mid)), "count": round(float(mq), 1)}
                for mid, mq in (syn.get("materials") or {}).items()
                if float(mq or 0) > 0
            ]
            formatted_syntheses.append(
                {
                    "target_id": tid,
                    "target_name": item_names.get(tid, tid),
                    "count": cnt,
                    "materials": mats,
                }
            )

        # Compute non-LP deficits (LMD, EXP, Chips, Module tokens, other items)
        lp_sanity = int(math.ceil(float(raw_plan.get("cost") or 0)))
        lp_gold_gain = int(round(float(raw_plan.get("gold") or 0)))
        lp_gold_craft_cost = int(round(float(raw_plan.get("gcost") or 0)))
        lp_exp_gain = int(round(float(raw_plan.get("exp") or 0)))

        lmd_required = int(required_items.get("4001") or 0) + lp_gold_craft_cost
        lmd_owned = int((owned_items or {}).get("4001") or 0) + lp_gold_gain
        lmd_deficit = max(0, lmd_required - lmd_owned)
        ce6_runs = math.ceil(lmd_deficit / LMD_PER_CE6_RUN) if lmd_deficit > 0 else 0
        lmd_sanity = int(ce6_runs * SANITY_PER_CE6_RUN)

        exp_owned = _compute_owned_exp(owned_items or {}) + lp_exp_gain
        exp_deficit = max(0, int(total_exp_required) - exp_owned)
        ls6_runs = math.ceil(exp_deficit / EXP_PER_LS6_RUN) if exp_deficit > 0 else 0
        exp_sanity = int(ls6_runs * SANITY_PER_LS6_RUN)

        chip_deficits: list[dict[str, Any]] = []
        module_token_deficits: list[dict[str, Any]] = []
        other_deficits: list[dict[str, Any]] = []
        chip_sanity = 0
        catalyst_required_total = int(non_lp_required.get("32001") or 0)

        for iid, req_cnt in sorted(non_lp_required.items()):
            if iid in ("4001", "2001", "2002", "2003", "2004", "32001"):
                continue
            own_cnt = int((owned_items or {}).get(iid) or 0)
            deficit = max(0, req_cnt - own_cnt)
            if deficit <= 0:
                continue

            if iid in CHIP_STAGE_MAP:
                # Dual chips (32x3) can be crafted in the Workshop from 2x chip packs (32x2) + 1x chip catalyst (32001).
                if len(iid) == 4 and iid.startswith("32") and iid.endswith("3"):
                    catalyst_required_total += deficit
                    pack_id = f"{iid[:-1]}2"
                    pack_owned = int((owned_items or {}).get(pack_id) or 0)
                    pack_direct_req = int(non_lp_required.get(pack_id) or 0)
                    pack_free = max(0, pack_owned - pack_direct_req)
                    craftable_from_packs = min(deficit, pack_free // 2)
                    farm_deficit = deficit - craftable_from_packs

                    if craftable_from_packs > 0:
                        formatted_syntheses.append(
                            {
                                "target_id": iid,
                                "target_name": item_names.get(iid, iid),
                                "count": craftable_from_packs,
                                "materials": [
                                    {"id": pack_id, "name": item_names.get(pack_id, pack_id), "count": craftable_from_packs * 2},
                                    {"id": "32001", "name": item_names.get("32001", "芯片助剂"), "count": craftable_from_packs},
                                ],
                            }
                        )
                    if farm_deficit <= 0:
                        continue

                    entry: dict[str, Any] = {
                        "id": iid,
                        "name": item_names.get(iid, iid),
                        "required": req_cnt,
                        "owned": own_cnt,
                        "deficit": farm_deficit,
                        "stage": CHIP_STAGE_MAP[iid],
                    }
                    if craftable_from_packs > 0:
                        entry["craftable_from_owned_packs"] = craftable_from_packs
                    chip_sanity += farm_deficit * 36
                    chip_deficits.append(entry)
                else:
                    entry = {
                        "id": iid,
                        "name": item_names.get(iid, iid),
                        "required": req_cnt,
                        "owned": own_cnt,
                        "deficit": deficit,
                        "stage": CHIP_STAGE_MAP[iid],
                    }
                    chip_sanity += deficit * 18
                    chip_deficits.append(entry)
            elif iid.startswith("mod_"):
                module_token_deficits.append(
                    {
                        "id": iid,
                        "name": item_names.get(iid, iid),
                        "required": req_cnt,
                        "owned": own_cnt,
                        "deficit": deficit,
                    }
                )
            else:
                other_deficits.append(
                    {
                        "id": iid,
                        "name": item_names.get(iid, iid),
                        "required": req_cnt,
                        "owned": own_cnt,
                        "deficit": deficit,
                    }
                )

        if catalyst_required_total > 0:
            catalyst_owned = int((owned_items or {}).get("32001") or 0)
            catalyst_deficit = max(0, catalyst_required_total - catalyst_owned)
            if catalyst_deficit > 0:
                chip_deficits.append(
                    {
                        "id": "32001",
                        "name": item_names.get("32001", "芯片助剂"),
                        "required": catalyst_required_total,
                        "owned": catalyst_owned,
                        "deficit": catalyst_deficit,
                        "source_hint": "采购凭证商店兑换（90红票/个，无需刷芯片本）",
                    }
                )

        total_sanity = lp_sanity + lmd_sanity + exp_sanity + chip_sanity
        estimated_days = round(total_sanity / SANITY_PER_DAY, 1) if total_sanity > 0 else 0.0

        # Append CE-6 / LS-6 / chip stages at end of MAA suggestions if needed
        if ce6_runs > 0 and "CE-6" not in suggested_maa_stages:
            suggested_maa_stages.append("CE-6")
        if ls6_runs > 0 and "LS-6" not in suggested_maa_stages:
            suggested_maa_stages.append("LS-6")
        for ch in chip_deficits:
            st_code = ch.get("stage")
            if st_code and st_code not in suggested_maa_stages:
                suggested_maa_stages.append(st_code)

        result: dict[str, Any] = {
            "planner_mode": planner_mode,
            "summary": {
                "material_sanity": lp_sanity,
                "lmd_sanity": lmd_sanity,
                "exp_sanity": exp_sanity,
                "chip_sanity": chip_sanity,
                "total_estimated_sanity": total_sanity,
                "estimated_natural_days": estimated_days,
                "sanity_per_day": int(SANITY_PER_DAY),
                "synthesis_steps": len(formatted_syntheses),
                "farming_stages": len(formatted_stages),
            },
            "stages": formatted_stages,
            "syntheses": formatted_syntheses,
            "resources": {
                "lmd": {
                    "required": lmd_required,
                    "owned_plus_drop": lmd_owned,
                    "deficit": lmd_deficit,
                    "ce6_runs": ce6_runs,
                    "workshop_gold_cost": lp_gold_craft_cost,
                },
                "exp": {
                    "required": int(total_exp_required),
                    "owned_plus_drop": exp_owned,
                    "deficit": exp_deficit,
                    "ls6_runs": ls6_runs,
                },
                "chips": chip_deficits,
                "module_tokens": module_token_deficits,
                "other_non_lp": other_deficits,
            },
            "suggested_maa_fight_stages": suggested_maa_stages[:8],
        }
        if planner_warning:
            result["warning"] = planner_warning
        return result
