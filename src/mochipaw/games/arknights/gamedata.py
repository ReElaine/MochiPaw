from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Multi-mirror bases for CN official datamined ArknightsGameData
DEFAULT_GAMEDATA_MIRRORS: tuple[str, ...] = (
    "https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/master/zh_CN/gamedata/excel",
    "https://fastly.jsdelivr.net/gh/Kengxxiao/ArknightsGameData@master/zh_CN/gamedata/excel",
    "https://cdn.jsdelivr.net/gh/Kengxxiao/ArknightsGameData@master/zh_CN/gamedata/excel",
    "https://ghfast.top/https://raw.githubusercontent.com/Kengxxiao/ArknightsGameData/master/zh_CN/gamedata/excel",
)

REQUIRED_EXCEL_FILES: tuple[str, ...] = (
    "character_table.json",
    "uniequip_table.json",
    "gamedata_const.json",
    "item_table.json",
    "building_data.json",
)

# Assignment module integer code -> Arknights uniequip typeName2
MODULE_CODE_TO_TYPE: dict[int, str] = {
    1: "X",
    2: "Y",
    3: "A",
    4: "D",
    5: "B",
}
MODULE_TYPE_TO_CODE: dict[str, int] = {v: k for k, v in MODULE_CODE_TO_TYPE.items()}

# Fallback rarity caps & elite gold costs if gamedata_const is partial
DEFAULT_MAX_LEVELS: dict[int, list[int]] = {
    1: [30],
    2: [30],
    3: [40, 55],
    4: [45, 60, 70],
    5: [50, 70, 80],
    6: [50, 80, 90],
}
DEFAULT_EVOLVE_GOLD_COST: dict[int, list[int]] = {
    1: [0, 0],
    2: [0, 0],
    3: [10000, 0],
    4: [15000, 60000],
    5: [20000, 120000],
    6: [30000, 180000],
}

# Standard EXP card values in Arknights
EXP_ITEM_VALUES: dict[str, int] = {
    "2001": 200,   # 基础作战记录
    "2002": 400,   # 初级作战记录
    "2003": 1000,  # 中级作战记录
    "2004": 2000,  # 高级作战记录
}

# Special display names for Amiya alter forms
_AMIYA_FORM_ALIASES: dict[str, list[str]] = {
    "char_1001_amiya2": ["阿米娅(近卫)", "阿米娅（近卫）", "剑兔", "近卫阿米娅"],
    "char_1037_amiya3": ["阿米娅(医疗)", "阿米娅（医疗）", "奶兔", "医疗阿米娅"],
}

_PAREN_WS_RE = re.compile(r"[\s]+")


def normalize_rarity(raw: Any) -> int:
    """Normalize Arknights rarity from either 'TIER_6' string or 0-5 / 1-6 int into 1..6."""
    if isinstance(raw, str):
        s = raw.strip().upper()
        if s.startswith("TIER_"):
            try:
                return max(1, min(6, int(s.split("_", 1)[1])))
            except ValueError:
                return 0
        if s.isdigit():
            raw = int(s)
        else:
            return 0
    if isinstance(raw, int):
        # Kengxxiao old format used 0..5 for 1★..6★, while newer/normalized uses 1..6
        if 0 <= raw <= 5:
            return raw + 1
        if raw == 6:
            return 6
    return 0


def _normalize_lookup_key(text: str) -> str:
    s = str(text or "").strip().lower()
    s = s.replace("（", "(").replace("）", ")")
    return _PAREN_WS_RE.sub("", s)


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    tmp.write_text(raw, encoding="utf-8")
    os.replace(tmp, path)


def _extract_cost_items(raw_cost: Any) -> list[dict[str, Any]]:
    """Convert raw Arknights cost list [{'id': ..., 'count': ...}] into compact [{id, count}]."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw_cost, list):
        return out
    for entry in raw_cost:
        if not isinstance(entry, dict):
            continue
        iid = str(entry.get("id") or "").strip()
        cnt = int(entry.get("count") or 0)
        if iid and cnt > 0:
            out.append({"id": iid, "count": cnt})
    return out


def trim_raw_gamedata(
    *,
    character_table: dict[str, Any],
    uniequip_table: dict[str, Any],
    gamedata_const: dict[str, Any],
    item_table: dict[str, Any],
    building_data: dict[str, Any],
) -> dict[str, Any]:
    """Trim ~60MB raw Kengxxiao CN tables into lightweight JSON structures for instant loading."""
    equip_dict = uniequip_table.get("equipDict") if isinstance(uniequip_table, dict) else {}
    char_equip = uniequip_table.get("charEquip") if isinstance(uniequip_table, dict) else {}
    if not isinstance(equip_dict, dict):
        equip_dict = {}
    if not isinstance(char_equip, dict):
        char_equip = {}

    operators: dict[str, dict[str, Any]] = {}
    for char_id, ch in (character_table or {}).items():
        if not isinstance(ch, dict):
            continue
        prof = str(ch.get("profession") or "").upper()
        if prof in ("TOKEN", "TRAP"):
            continue
        phases = ch.get("phases")
        if not isinstance(phases, list) or not phases:
            continue
        name = str(ch.get("name") or "").strip()
        if not name:
            continue

        rarity = normalize_rarity(ch.get("rarity"))
        if rarity <= 0:
            continue

        max_levels = [int(p.get("maxLevel") or 0) for p in phases if isinstance(p, dict)]
        evolve_costs = [_extract_cost_items(p.get("evolveCost")) for p in phases if isinstance(p, dict)]

        all_skill_costs: list[list[dict[str, Any]]] = []
        for entry in ch.get("allSkillLvlup") or []:
            if isinstance(entry, dict):
                all_skill_costs.append(_extract_cost_items(entry.get("lvlUpCost")))

        skills: list[dict[str, Any]] = []
        for sk in ch.get("skills") or []:
            if not isinstance(sk, dict):
                continue
            mastery_costs: list[list[dict[str, Any]]] = []
            for cond in sk.get("levelUpCostCond") or []:
                if isinstance(cond, dict):
                    mastery_costs.append(_extract_cost_items(cond.get("levelUpCost")))
            skills.append(
                {
                    "skill_id": str(sk.get("skillId") or ""),
                    "mastery_costs": mastery_costs,
                }
            )

        modules: dict[str, dict[str, Any]] = {}
        for eq_id in char_equip.get(char_id) or []:
            eq = equip_dict.get(eq_id)
            if not isinstance(eq, dict):
                continue
            tname = str(eq.get("typeName2") or "").strip().upper()
            if not tname:
                continue  # Skip original class badge
            raw_item_cost = eq.get("itemCost")
            lvl_costs: list[list[dict[str, Any]]] = []
            if isinstance(raw_item_cost, dict):
                for lvl_key in ("1", "2", "3"):
                    lvl_costs.append(_extract_cost_items(raw_item_cost.get(lvl_key)))
            modules[tname] = {
                "id": str(eq_id),
                "name": str(eq.get("uniEquipName") or "").strip(),
                "type_name": tname,
                "costs": lvl_costs,
            }

        # Disambiguate Amiya alter display names
        display_name = name
        if char_id == "char_1001_amiya2":
            display_name = "阿米娅(近卫)"
        elif char_id == "char_1037_amiya3":
            display_name = "阿米娅(医疗)"

        operators[char_id] = {
            "char_id": char_id,
            "name": display_name,
            "base_name": name,
            "rarity": rarity,
            "profession": prof,
            "sub_profession": str(ch.get("subProfessionId") or ""),
            "max_levels": max_levels,
            "evolve_costs": evolve_costs,
            "all_skill_costs": all_skill_costs,
            "skills": skills,
            "modules": modules,
        }

    # Level & evolve constants
    level_const = {
        "data_version": str((gamedata_const or {}).get("dataVersion") or ""),
        "max_level": (gamedata_const or {}).get("maxLevel") or [],
        "exp_map": (gamedata_const or {}).get("characterExpMap") or [],
        "upgrade_cost_map": (gamedata_const or {}).get("characterUpgradeCostMap") or [],
        "evolve_gold_cost": (gamedata_const or {}).get("evolveGoldCost") or [],
    }

    # Items map
    raw_items = (item_table or {}).get("items") if isinstance(item_table, dict) else {}
    items: dict[str, dict[str, Any]] = {}
    if isinstance(raw_items, dict):
        for iid, it in raw_items.items():
            if not isinstance(it, dict):
                continue
            item_id = str(it.get("itemId") or iid).strip()
            iname = str(it.get("name") or "").strip()
            if not item_id or not iname:
                continue
            items[item_id] = {
                "id": item_id,
                "name": iname,
                "rarity": normalize_rarity(it.get("rarity")),
                "classify_type": str(it.get("classifyType") or ""),
                "item_type": str(it.get("itemType") or ""),
                "sort_id": int(it.get("sortId") or 0),
            }

    # Workshop synthesis formulas
    raw_formulas = (building_data or {}).get("workshopFormulas") if isinstance(building_data, dict) else {}
    formulas: dict[str, dict[str, Any]] = {}
    _formula_priority = {"F_EVOLVE": 0, "F_SKILL": 1, "F_ASC": 2, "F_BUILDING": 3}
    if isinstance(raw_formulas, dict):
        for fid, fobj in raw_formulas.items():
            if not isinstance(fobj, dict):
                continue
            out_id = str(fobj.get("itemId") or "").strip()
            if not out_id:
                continue
            ftype = str(fobj.get("formulaType") or "")
            existing = formulas.get(out_id)
            if existing is not None:
                if _formula_priority.get(ftype, 99) >= _formula_priority.get(existing.get("formula_type", ""), 99):
                    continue
            formulas[out_id] = {
                "formula_id": str(fobj.get("formulaId") or fid),
                "item_id": out_id,
                "count": int(fobj.get("count") or 1),
                "gold_cost": int(fobj.get("goldCost") or 0),
                "formula_type": ftype,
                "extra_outcome_rate": float(fobj.get("extraOutcomeRate") or 0.0),
                "costs": _extract_cost_items(fobj.get("costs")),
            }

    return {
        "operators": operators,
        "level_const": level_const,
        "items": items,
        "workshop_formulas": formulas,
    }


def _build_builtin_mock_gamedata() -> dict[str, Any]:
    """Minimal self-contained dataset used only in mock_mode when local cache is not yet downloaded."""
    items = {
        "4001": {"id": "4001", "name": "龙门币", "rarity": 4, "classify_type": "NONE", "item_type": "GOLD", "sort_id": 10002},
        "2001": {"id": "2001", "name": "基础作战记录", "rarity": 2, "classify_type": "MATERIAL", "item_type": "CARD_EXP", "sort_id": 50001},
        "2002": {"id": "2002", "name": "初级作战记录", "rarity": 3, "classify_type": "MATERIAL", "item_type": "CARD_EXP", "sort_id": 50002},
        "2003": {"id": "2003", "name": "中级作战记录", "rarity": 4, "classify_type": "MATERIAL", "item_type": "CARD_EXP", "sort_id": 50003},
        "2004": {"id": "2004", "name": "高级作战记录", "rarity": 5, "classify_type": "MATERIAL", "item_type": "CARD_EXP", "sort_id": 50004},
        "30011": {"id": "30011", "name": "源岩", "rarity": 1, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100001},
        "30012": {"id": "30012", "name": "固源岩", "rarity": 2, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100002},
        "30013": {"id": "30013", "name": "固源岩组", "rarity": 3, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100003},
        "30014": {"id": "30014", "name": "提纯源岩", "rarity": 4, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100004},
        "30022": {"id": "30022", "name": "糖", "rarity": 2, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100012},
        "30052": {"id": "30052", "name": "酮凝集", "rarity": 2, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100042},
        "30053": {"id": "30053", "name": "酮凝集组", "rarity": 3, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100043},
        "30064": {"id": "30064", "name": "改量装置", "rarity": 4, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100054},
        "30074": {"id": "30074", "name": "白马醇", "rarity": 4, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100064},
        "30094": {"id": "30094", "name": "五水研磨石", "rarity": 4, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100084},
        "30115": {"id": "30115", "name": "聚合剂", "rarity": 5, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100105},
        "30135": {"id": "30135", "name": "D32钢", "rarity": 5, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100125},
        "30145": {"id": "30145", "name": "晶体电子单元", "rarity": 5, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100135},
        "31014": {"id": "31014", "name": "聚合凝胶", "rarity": 4, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100154},
        "31034": {"id": "31034", "name": "晶体电路", "rarity": 4, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 100174},
        "3261": {"id": "3261", "name": "医疗芯片", "rarity": 3, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 200051},
        "3263": {"id": "3263", "name": "医疗双芯片", "rarity": 5, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 200053},
        "3301": {"id": "3301", "name": "技巧概要·卷1", "rarity": 2, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 300001},
        "3302": {"id": "3302", "name": "技巧概要·卷2", "rarity": 3, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 300002},
        "3303": {"id": "3303", "name": "技巧概要·卷3", "rarity": 4, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 300003},
        "mod_unlock_token": {"id": "mod_unlock_token", "name": "模组数据块", "rarity": 5, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 400001},
        "mod_update_token_1": {"id": "mod_update_token_1", "name": "数据增补仪", "rarity": 4, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 400002},
        "mod_update_token_2": {"id": "mod_update_token_2", "name": "数据增补条", "rarity": 5, "classify_type": "MATERIAL", "item_type": "MATERIAL", "sort_id": 400003},
    }
    exp_e0 = [100 + i * 17 for i in range(49)] + [-1] * 41
    exp_e1 = [120 + i * 52 for i in range(79)] + [-1] * 11
    exp_e2 = [191 + i * 112 for i in range(89)] + [-1]
    gold_e0 = [30 + i * 7 for i in range(49)] + [-1] * 41
    gold_e1 = [60 + i * 35 for i in range(79)] + [-1] * 11
    gold_e2 = [100 + i * 75 for i in range(89)] + [-1]
    level_const = {
        "data_version": "mock-1.0",
        "max_level": [[30], [30], [40, 55], [45, 60, 70], [50, 70, 80], [50, 80, 90]],
        "exp_map": [exp_e0, exp_e1, exp_e2],
        "upgrade_cost_map": [gold_e0, gold_e1, gold_e2],
        "evolve_gold_cost": [[-1, -1], [-1, -1], [10000, -1], [15000, 60000], [20000, 120000], [30000, 180000]],
    }
    std_all_skill = [
        [{"id": "3301", "count": 5}],
        [{"id": "3301", "count": 5}, {"id": "30012", "count": 4}],
        [{"id": "3302", "count": 8}],
        [{"id": "3302", "count": 8}, {"id": "30022", "count": 4}],
        [{"id": "3302", "count": 8}, {"id": "30053", "count": 4}],
        [{"id": "3303", "count": 8}, {"id": "30013", "count": 5}],
    ]
    std_mastery = [
        [{"id": "3303", "count": 8}, {"id": "30074", "count": 4}, {"id": "30053", "count": 8}],
        [{"id": "3303", "count": 12}, {"id": "31034", "count": 4}, {"id": "31014", "count": 8}],
        [{"id": "3303", "count": 15}, {"id": "30145", "count": 6}, {"id": "30094", "count": 4}],
    ]
    std_mod = [
        [{"id": "mod_unlock_token", "count": 4}, {"id": "30135", "count": 2}, {"id": "4001", "count": 80000}],
        [{"id": "mod_unlock_token", "count": 4}, {"id": "mod_update_token_1", "count": 60}, {"id": "30145", "count": 3}, {"id": "4001", "count": 100000}],
        [{"id": "mod_unlock_token", "count": 4}, {"id": "mod_update_token_2", "count": 20}, {"id": "30115", "count": 4}, {"id": "4001", "count": 120000}],
    ]
    operators = {
        "char_003_kalts": {
            "char_id": "char_003_kalts",
            "name": "凯尔希",
            "base_name": "凯尔希",
            "rarity": 6,
            "profession": "MEDIC",
            "sub_profession": "physician",
            "max_levels": [50, 80, 90],
            "evolve_costs": [
                [],
                [{"id": "3261", "count": 5}, {"id": "30022", "count": 8}, {"id": "30052", "count": 5}],
                [{"id": "3263", "count": 4}, {"id": "30145", "count": 4}, {"id": "30064", "count": 4}],
            ],
            "all_skill_costs": std_all_skill,
            "skills": [
                {"skill_id": "skchr_kalts_1", "mastery_costs": std_mastery},
                {"skill_id": "skchr_kalts_2", "mastery_costs": std_mastery},
                {"skill_id": "skchr_kalts_3", "mastery_costs": std_mastery},
            ],
            "modules": {
                "X": {"id": "uniequip_002_kalts", "name": "Mon2tr", "type_name": "X", "costs": std_mod},
                "Y": {"id": "uniequip_003_kalts", "name": "医者", "type_name": "Y", "costs": std_mod},
            },
        },
        "char_4087_ines": {
            "char_id": "char_4087_ines",
            "name": "伊内丝",
            "base_name": "伊内丝",
            "rarity": 6,
            "profession": "PIONEER",
            "sub_profession": "agent",
            "max_levels": [50, 80, 90],
            "evolve_costs": [[], [{"id": "30012", "count": 5}], [{"id": "30135", "count": 4}, {"id": "30014", "count": 5}]],
            "all_skill_costs": std_all_skill,
            "skills": [
                {"skill_id": "skchr_ines_1", "mastery_costs": std_mastery},
                {"skill_id": "skchr_ines_2", "mastery_costs": std_mastery},
                {"skill_id": "skchr_ines_3", "mastery_costs": std_mastery},
            ],
            "modules": {
                "Y": {"id": "uniequip_002_ines", "name": "角部护理套组", "type_name": "Y", "costs": std_mod},
            },
        },
        "char_4133_logos": {
            "char_id": "char_4133_logos",
            "name": "逻各斯",
            "base_name": "逻各斯",
            "rarity": 6,
            "profession": "CASTER",
            "sub_profession": "corecaster",
            "max_levels": [50, 80, 90],
            "evolve_costs": [[], [{"id": "30012", "count": 5}], [{"id": "30135", "count": 4}]],
            "all_skill_costs": std_all_skill,
            "skills": [
                {"skill_id": "skchr_logos_1", "mastery_costs": std_mastery},
                {"skill_id": "skchr_logos_2", "mastery_costs": std_mastery},
                {"skill_id": "skchr_logos_3", "mastery_costs": std_mastery},
            ],
            "modules": {
                "D": {"id": "uniequip_002_logos", "name": "逻各斯模组D", "type_name": "D", "costs": std_mod},
            },
        },
        "char_1035_wisdel": {
            "char_id": "char_1035_wisdel",
            "name": "维什戴尔",
            "base_name": "维什戴尔",
            "rarity": 6,
            "profession": "SNIPER",
            "sub_profession": "bombarder",
            "max_levels": [50, 80, 90],
            "evolve_costs": [[], [{"id": "30012", "count": 5}], [{"id": "30135", "count": 4}]],
            "all_skill_costs": std_all_skill,
            "skills": [
                {"skill_id": "skchr_wisdel_1", "mastery_costs": std_mastery},
                {"skill_id": "skchr_wisdel_2", "mastery_costs": std_mastery},
                {"skill_id": "skchr_wisdel_3", "mastery_costs": std_mastery},
            ],
            "modules": {
                "X": {"id": "uniequip_002_wisdel", "name": "维什戴尔模组X", "type_name": "X", "costs": std_mod},
            },
        },
        "char_151_myrtle": {
            "char_id": "char_151_myrtle",
            "name": "桃金娘",
            "base_name": "桃金娘",
            "rarity": 4,
            "profession": "PIONEER",
            "sub_profession": "bearer",
            "max_levels": [45, 60, 70],
            "evolve_costs": [[], [{"id": "30012", "count": 3}], [{"id": "30013", "count": 5}]],
            "all_skill_costs": std_all_skill,
            "skills": [
                {"skill_id": "skchr_myrtle_1", "mastery_costs": std_mastery},
                {"skill_id": "skchr_myrtle_2", "mastery_costs": std_mastery},
            ],
            "modules": {},
        },
        "char_4080_lin": {
            "char_id": "char_4080_lin",
            "name": "林",
            "base_name": "林",
            "rarity": 6,
            "profession": "CASTER",
            "sub_profession": "phalanx",
            "max_levels": [50, 80, 90],
            "evolve_costs": [[], [{"id": "30012", "count": 5}], [{"id": "30135", "count": 4}]],
            "all_skill_costs": std_all_skill,
            "skills": [
                {"skill_id": "skchr_lin_1", "mastery_costs": std_mastery},
                {"skill_id": "skchr_lin_2", "mastery_costs": std_mastery},
                {"skill_id": "skchr_lin_3", "mastery_costs": std_mastery},
            ],
            "modules": {
                "X": {"id": "uniequip_002_lin", "name": "林模组X", "type_name": "X", "costs": std_mod},
            },
        },
    }
    formulas = {
        "30013": {"formula_id": "f1", "item_id": "30013", "count": 1, "gold_cost": 200, "formula_type": "F_EVOLVE", "extra_outcome_rate": 0.1, "costs": [{"id": "30012", "count": 5}]},
        "30014": {"formula_id": "f2", "item_id": "30014", "count": 1, "gold_cost": 300, "formula_type": "F_EVOLVE", "extra_outcome_rate": 0.1, "costs": [{"id": "30013", "count": 4}]},
        "30135": {"formula_id": "f3", "item_id": "30135", "count": 1, "gold_cost": 400, "formula_type": "F_EVOLVE", "extra_outcome_rate": 0.1, "costs": [{"id": "30094", "count": 1}, {"id": "30014", "count": 1}]},
        "30145": {"formula_id": "f4", "item_id": "30145", "count": 1, "gold_cost": 400, "formula_type": "F_EVOLVE", "extra_outcome_rate": 0.1, "costs": [{"id": "31034", "count": 1}, {"id": "31014", "count": 2}]},
    }
    return {
        "operators": operators,
        "level_const": level_const,
        "items": items,
        "workshop_formulas": formulas,
    }


@dataclass
class OperatorTrainingTarget:
    """Normalized training target for an operator (fields <= 0 mean unchanged / unspecified)."""

    elite: int = 0
    level: int = 0
    main_skill_lvl: int = 0
    skill1: int = 0
    skill2: int = 0
    skill3: int = 0
    modules: dict[str, int] = field(default_factory=dict)  # e.g. {"X": 3}
    level_pairs: list[tuple[int, int]] = field(default_factory=list)  # Optional per-assignment (elite, level) pairs

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> OperatorTrainingTarget:
        d = data or {}
        raw_mods = d.get("modules") or {}
        mods: dict[str, int] = {}
        if isinstance(raw_mods, dict):
            for k, v in raw_mods.items():
                key = str(k).strip().upper()
                if key.isdigit() and int(key) in MODULE_CODE_TO_TYPE:
                    key = MODULE_CODE_TO_TYPE[int(key)]
                lvl = int(v or 0)
                if key and lvl > 0:
                    mods[key] = max(mods.get(key, 0), min(3, lvl))
        elif isinstance(raw_mods, list):
            for pair in raw_mods:
                if isinstance(pair, dict):
                    t = pair.get("type") or pair.get("name")
                    if isinstance(t, int) or (isinstance(t, str) and t.isdigit()):
                        t = MODULE_CODE_TO_TYPE.get(int(t), "")
                    key = str(t or "").strip().upper()
                    lvl = max(1, int(pair.get("level") or 0))
                    if key:
                        mods[key] = max(mods.get(key, 0), min(3, lvl))
        # Also support module_pairs / module+module_level legacy shapes
        if isinstance(d.get("module_pairs"), list):
            for pair in d["module_pairs"]:
                if isinstance(pair, dict):
                    t = pair.get("type")
                    key = MODULE_CODE_TO_TYPE.get(int(t), "") if isinstance(t, (int, str)) and str(t).isdigit() else str(t or "").strip().upper()
                    lvl = max(1, int(pair.get("level") or 0))
                    if key:
                        mods[key] = max(mods.get(key, 0), min(3, lvl))
        elif d.get("module") is not None:
            mval = d.get("module")
            key = ""
            if isinstance(mval, int) and mval in MODULE_CODE_TO_TYPE:
                key = MODULE_CODE_TO_TYPE[mval]
            elif isinstance(mval, str) and mval.strip():
                ms = mval.strip().upper()
                key = MODULE_CODE_TO_TYPE.get(int(ms), ms) if ms.isdigit() else ms
            if key in MODULE_TYPE_TO_CODE:
                mods[key] = max(mods.get(key, 0), min(3, max(1, int(d.get("module_level") or d.get("moduleLevel") or 1))))

        raw_pairs = d.get("level_pairs") or []
        pairs: list[tuple[int, int]] = []
        if isinstance(raw_pairs, list):
            for p in raw_pairs:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    pairs.append((int(p[0] or 0), int(p[1] or 0)))
                elif isinstance(p, dict):
                    pairs.append((int(p.get("elite") or 0), int(p.get("level") or 0)))

        return cls(
            elite=int(d.get("elite") or 0),
            level=int(d.get("level") or 0),
            main_skill_lvl=int(d.get("main_skill_lvl") or d.get("skill_level") or 0),
            skill1=int(d.get("skill1") or 0),
            skill2=int(d.get("skill2") or 0),
            skill3=int(d.get("skill3") or 0),
            modules=mods,
            level_pairs=pairs,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "elite": self.elite,
            "level": self.level,
            "skill1": self.skill1,
            "skill2": self.skill2,
            "skill3": self.skill3,
            "modules": dict(self.modules),
        }
        if self.main_skill_lvl > 0:
            out["main_skill_lvl"] = self.main_skill_lvl
        return out


@dataclass
class OperatorCostBreakdown:
    char_id: str
    name: str
    rarity: int
    elite_items: dict[str, int] = field(default_factory=dict)
    level_items: dict[str, int] = field(default_factory=dict)
    common_skill_items: dict[str, int] = field(default_factory=dict)
    mastery_items: dict[str, int] = field(default_factory=dict)
    module_items: dict[str, int] = field(default_factory=dict)
    total_items: dict[str, int] = field(default_factory=dict)
    total_exp: int = 0
    total_lmd: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self, item_names: dict[str, str] | None = None) -> dict[str, Any]:
        names = item_names or {}

        def _named(d: dict[str, int]) -> list[dict[str, Any]]:
            return [
                {"id": iid, "name": names.get(iid, iid), "count": cnt}
                for iid, cnt in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))
                if cnt > 0
            ]

        return {
            "char_id": self.char_id,
            "name": self.name,
            "rarity": self.rarity,
            "total_exp": self.total_exp,
            "total_lmd": self.total_lmd,
            "notes": list(self.notes),
            "stages": {
                "elite": _named(self.elite_items),
                "level_up": _named(self.level_items),
                "common_skill": _named(self.common_skill_items),
                "mastery": _named(self.mastery_items),
                "module": _named(self.module_items),
            },
            "total_items": dict(self.total_items),
        }


def _add_count(bucket: dict[str, int], item_id: str, count: int) -> None:
    if item_id and count > 0:
        bucket[item_id] = bucket.get(item_id, 0) + int(count)


def _add_cost_entries(bucket: dict[str, int], entries: list[dict[str, Any]] | None) -> None:
    for entry in entries or []:
        _add_count(bucket, str(entry.get("id") or ""), int(entry.get("count") or 0))


def _merge_item_maps(*maps: dict[str, int]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for m in maps:
        for k, v in (m or {}).items():
            if v > 0:
                merged[k] = merged.get(k, 0) + int(v)
    return merged


def _elite_label(elite: int) -> str:
    return ["精0", "精1", "精2"][elite] if 0 <= elite <= 2 else f"精{elite}"


class ArknightsGameData:
    """CN official ArknightsGameData trimmed cache & 5-stage incremental material calculator."""

    def __init__(
        self,
        cache_dir: str | Path = r"data\arknights_gamedata",
        *,
        mirrors: tuple[str, ...] | list[str] = DEFAULT_GAMEDATA_MIRRORS,
        mock_mode: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.mirrors = tuple(m.rstrip("/") for m in mirrors if str(m).strip())
        self.mock_mode = bool(mock_mode)
        self._external_client = http_client

        self._loaded: bool = False
        self.operators: dict[str, dict[str, Any]] = {}
        self.level_const: dict[str, Any] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.workshop_formulas: dict[str, dict[str, Any]] = {}
        self.meta: dict[str, Any] = {}

        self._name_to_char_id: dict[str, str] = {}
        self._item_name_to_id: dict[str, str] = {}

    @property
    def _operators_path(self) -> Path:
        return self.cache_dir / "operators.json"

    @property
    def _level_const_path(self) -> Path:
        return self.cache_dir / "level_const.json"

    @property
    def _items_path(self) -> Path:
        return self.cache_dir / "items.json"

    @property
    def _formulas_path(self) -> Path:
        return self.cache_dir / "workshop_formulas.json"

    @property
    def _meta_path(self) -> Path:
        return self.cache_dir / "meta.json"

    def has_local_cache(self) -> bool:
        return (
            self._operators_path.is_file()
            and self._level_const_path.is_file()
            and self._items_path.is_file()
            and self._formulas_path.is_file()
        )

    def _rebuild_indexes(self) -> None:
        self._name_to_char_id = {}
        for cid, op in self.operators.items():
            self._name_to_char_id[_normalize_lookup_key(cid)] = cid
            for field_name in ("name", "base_name"):
                val = str(op.get(field_name) or "").strip()
                if val:
                    key = _normalize_lookup_key(val)
                    # Prefer base Amiya for plain "阿米娅"
                    if key not in self._name_to_char_id or cid == "char_002_amiya":
                        self._name_to_char_id[key] = cid
            for alias in _AMIYA_FORM_ALIASES.get(cid, []):
                self._name_to_char_id[_normalize_lookup_key(alias)] = cid

        self._item_name_to_id = {}
        for iid, it in self.items.items():
            self._item_name_to_id[_normalize_lookup_key(iid)] = iid
            name = str(it.get("name") or "").strip()
            if name:
                self._item_name_to_id.setdefault(_normalize_lookup_key(name), iid)

    def load_from_disk(self) -> bool:
        if not self.has_local_cache():
            return False
        self.operators = json.loads(self._operators_path.read_text(encoding="utf-8"))
        self.level_const = json.loads(self._level_const_path.read_text(encoding="utf-8"))
        self.items = json.loads(self._items_path.read_text(encoding="utf-8"))
        self.workshop_formulas = json.loads(self._formulas_path.read_text(encoding="utf-8"))
        self.meta = (
            json.loads(self._meta_path.read_text(encoding="utf-8"))
            if self._meta_path.is_file()
            else {}
        )
        self._rebuild_indexes()
        self._loaded = True
        return True

    def load_trimmed_data(self, trimmed: dict[str, Any], *, source: str = "memory", save: bool = False) -> dict[str, Any]:
        """Populate in-memory tables (and optionally persist to cache_dir) from trimmed dict."""
        self.operators = dict(trimmed.get("operators") or {})
        self.level_const = dict(trimmed.get("level_const") or {})
        self.items = dict(trimmed.get("items") or {})
        self.workshop_formulas = dict(trimmed.get("workshop_formulas") or {})
        self.meta = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "updated_ts": time.time(),
            "source_mirror": source,
            "data_version": str(self.level_const.get("data_version") or ""),
            "operator_count": len(self.operators),
            "item_count": len(self.items),
            "formula_count": len(self.workshop_formulas),
        }
        self._rebuild_indexes()
        self._loaded = True
        if save:
            _atomic_write_json(self._operators_path, self.operators)
            _atomic_write_json(self._level_const_path, self.level_const)
            _atomic_write_json(self._items_path, self.items)
            _atomic_write_json(self._formulas_path, self.workshop_formulas)
            _atomic_write_json(self._meta_path, self.meta)
        return dict(self.meta)

    async def _fetch_excel_file(self, filename: str) -> tuple[dict[str, Any], str]:
        errors: list[str] = []
        for mirror in self.mirrors:
            url = f"{mirror}/{filename}"
            try:
                if self._external_client is not None:
                    resp = await self._external_client.get(url, timeout=60.0)
                    resp.raise_for_status()
                    data = resp.json()
                else:
                    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                        resp = await client.get(url)
                        resp.raise_for_status()
                        data = resp.json()
                if isinstance(data, dict):
                    return data, mirror
                errors.append(f"{mirror}: non-dict JSON")
            except Exception as exc:
                errors.append(f"{mirror}: {type(exc).__name__}: {exc}")
                logger.warning("GameData mirror failed for %s (%s): %s", filename, mirror, exc)
        raise RuntimeError(f"无法从任何镜像拉取国服解包表 {filename}：{' | '.join(errors[:3])}")

    async def refresh(self) -> dict[str, Any]:
        """Download CN official Kengxxiao/ArknightsGameData tables, trim them, and save locally."""
        if self.mock_mode and self._external_client is None:
            return self.load_trimmed_data(_build_builtin_mock_gamedata(), source="mock", save=True)

        raw_tables: dict[str, dict[str, Any]] = {}
        used_mirror = ""
        for fname in REQUIRED_EXCEL_FILES:
            data, mirror = await self._fetch_excel_file(fname)
            raw_tables[fname] = data
            if not used_mirror:
                used_mirror = mirror

        trimmed = trim_raw_gamedata(
            character_table=raw_tables["character_table.json"],
            uniequip_table=raw_tables["uniequip_table.json"],
            gamedata_const=raw_tables["gamedata_const.json"],
            item_table=raw_tables["item_table.json"],
            building_data=raw_tables["building_data.json"],
        )
        meta = self.load_trimmed_data(trimmed, source=used_mirror, save=True)
        logger.info(
            "Updated CN ArknightsGameData cache: %d operators, %d items, %d formulas (version=%s, mirror=%s)",
            meta["operator_count"],
            meta["item_count"],
            meta["formula_count"],
            meta["data_version"],
            used_mirror,
        )
        return meta

    async def ensure_loaded(self, *, force_refresh: bool = False) -> dict[str, Any]:
        if not force_refresh and self._loaded and self.operators:
            return dict(self.meta)
        if not force_refresh and self.load_from_disk():
            return dict(self.meta)
        return await self.refresh()

    def resolve_char_id(self, name_or_id: str) -> str | None:
        key = _normalize_lookup_key(name_or_id)
        if not key:
            return None
        if name_or_id in self.operators:
            return name_or_id
        return self._name_to_char_id.get(key)

    def get_operator(self, name_or_id: str) -> dict[str, Any] | None:
        cid = self.resolve_char_id(name_or_id)
        return self.operators.get(cid) if cid else None

    def item_name(self, item_id: str) -> str:
        it = self.items.get(str(item_id))
        return str(it["name"]) if isinstance(it, dict) and it.get("name") else str(item_id)

    def item_name_map(self) -> dict[str, str]:
        return {iid: str(it.get("name") or iid) for iid, it in self.items.items()}

    def resolve_item_id(self, name_or_id: str) -> str | None:
        raw = str(name_or_id or "").strip()
        if not raw:
            return None
        if raw in self.items:
            return raw
        return self._item_name_to_id.get(_normalize_lookup_key(raw))

    def _max_level_for(self, rarity: int, elite: int, op: dict[str, Any] | None = None) -> int:
        if op and isinstance(op.get("max_levels"), list) and 0 <= elite < len(op["max_levels"]):
            val = int(op["max_levels"][elite] or 0)
            if val > 0:
                return val
        ml = self.level_const.get("max_level")
        if isinstance(ml, list) and 1 <= rarity <= len(ml):
            row = ml[rarity - 1]
            if isinstance(row, list) and 0 <= elite < len(row):
                return int(row[elite] or 0)
        fallback = DEFAULT_MAX_LEVELS.get(rarity) or DEFAULT_MAX_LEVELS[6]
        return fallback[elite] if 0 <= elite < len(fallback) else 0

    def _evolve_gold_for(self, rarity: int, target_elite: int) -> int:
        if target_elite <= 0:
            return 0
        eg = self.level_const.get("evolve_gold_cost")
        if isinstance(eg, list) and 1 <= rarity <= len(eg):
            row = eg[rarity - 1]
            if isinstance(row, list) and 1 <= target_elite <= len(row):
                val = int(row[target_elite - 1])
                if val > 0:
                    return val
        fb = DEFAULT_EVOLVE_GOLD_COST.get(rarity) or [0, 0]
        idx = target_elite - 1
        return fb[idx] if 0 <= idx < len(fb) else 0

    def _compute_level_exp_and_gold(
        self,
        *,
        rarity: int,
        op: dict[str, Any],
        current_elite: int,
        current_level: int,
        target_elite: int,
        target_level: int,
    ) -> tuple[int, int]:
        """Compute exact cumulative EXP and level-up LMD from (current_elite, current_level) to (target_elite, target_level)."""
        if (target_elite, target_level) <= (current_elite, current_level):
            return 0, 0

        exp_map = self.level_const.get("exp_map") or []
        gold_map = self.level_const.get("upgrade_cost_map") or []
        total_exp = 0
        total_gold = 0

        for e in range(current_elite, target_elite + 1):
            max_lv = self._max_level_for(rarity, e, op)
            if max_lv <= 0:
                continue
            start_lv = max(1, current_level) if e == current_elite else 1
            end_lv = min(max(1, target_level), max_lv) if e == target_elite else max_lv
            if end_lv <= start_lv:
                continue
            e_exp = exp_map[e] if e < len(exp_map) and isinstance(exp_map[e], list) else []
            e_gold = gold_map[e] if e < len(gold_map) and isinstance(gold_map[e], list) else []
            # In gamedata_const: index (lv - 1) is the cost to upgrade from lv -> lv + 1
            for lv in range(start_lv, end_lv):
                idx = lv - 1
                if 0 <= idx < len(e_exp) and int(e_exp[idx]) > 0:
                    total_exp += int(e_exp[idx])
                if 0 <= idx < len(e_gold) and int(e_gold[idx]) > 0:
                    total_gold += int(e_gold[idx])
        return total_exp, total_gold

    def calculate_operator_cost(
        self,
        name_or_id: str,
        *,
        current: dict[str, Any] | None = None,
        target: OperatorTrainingTarget | dict[str, Any],
        require_module: bool = True,
    ) -> OperatorCostBreakdown:
        """Compute 5-stage incremental material cost (elite / level / common skill / mastery / module)."""
        op = self.get_operator(name_or_id)
        if op is None:
            raise KeyError(f"未在国服解包数据中找到干员 '{name_or_id}'。")

        char_id = str(op["char_id"])
        name = str(op["name"])
        rarity = int(op["rarity"])
        max_elite = max(0, len(op.get("max_levels") or [30]) - 1)
        num_skills = len(op.get("skills") or [])

        tgt = target if isinstance(target, OperatorTrainingTarget) else OperatorTrainingTarget.from_dict(target)
        cur = current or {}

        cur_elite = max(0, min(max_elite, int(cur.get("elite") or 0)))
        cur_max_lv = self._max_level_for(rarity, cur_elite, op)
        cur_level = max(1, min(cur_max_lv, int(cur.get("level") or 1))) if cur_max_lv > 0 else 1

        # Determine effective target (elite, level) using lexicographic pairs if provided
        if tgt.level_pairs:
            unmet_pairs = [
                (max(0, min(max_elite, int(pe))), max(0, int(pl)))
                for pe, pl in tgt.level_pairs
                if int(pe) > cur_elite or (int(pe) == cur_elite and int(pl) > cur_level)
            ]
            if unmet_pairs:
                unmet_pairs.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
                tgt_elite, tgt_level = unmet_pairs[0]
            else:
                tgt_elite, tgt_level = cur_elite, cur_level
        else:
            tgt_elite = max(0, min(max_elite, int(tgt.elite or 0)))
            tgt_level = int(tgt.level or 0)

        # Ensure implied elite from target skills / masteries / modules is respected
        max_tgt_skill_val = max(tgt.main_skill_lvl, tgt.skill1, tgt.skill2, tgt.skill3)
        if max_tgt_skill_val > 7 or (require_module and any(v > 0 for v in tgt.modules.values())):
            if max_elite >= 2:
                tgt_elite = max(tgt_elite, 2)
        elif max_tgt_skill_val > 4 or tgt.skill2 > 0:
            if max_elite >= 1:
                tgt_elite = max(tgt_elite, 1)
        if tgt.skill3 > 0 and max_elite >= 2:
            tgt_elite = max(tgt_elite, 2)

        tgt_max_lv = self._max_level_for(rarity, tgt_elite, op)
        if tgt_level > 0:
            tgt_level = min(tgt_level, tgt_max_lv) if tgt_max_lv > 0 else tgt_level
        elif tgt_elite > cur_elite:
            tgt_level = 1  # Evolving without explicit level target stops at Lv1 of the new elite phase

        elite_items: dict[str, int] = {}
        level_items: dict[str, int] = {}
        common_skill_items: dict[str, int] = {}
        mastery_items: dict[str, int] = {}
        module_items: dict[str, int] = {}
        notes: list[str] = []

        # --- Stage 1 & 2: Elite promotion + Level-up EXP & LMD ---
        exp_total = 0
        need_evolve_or_level = (tgt_elite > cur_elite) or (tgt_elite == cur_elite and tgt_level > cur_level)
        if need_evolve_or_level:
            evolve_costs = op.get("evolve_costs") or []
            for e in range(cur_elite + 1, tgt_elite + 1):
                if e < len(evolve_costs):
                    _add_cost_entries(elite_items, evolve_costs[e])
                gold = self._evolve_gold_for(rarity, e)
                _add_count(elite_items, "4001", gold)

            exp_total, lv_gold = self._compute_level_exp_and_gold(
                rarity=rarity,
                op=op,
                current_elite=cur_elite,
                current_level=cur_level,
                target_elite=tgt_elite,
                target_level=max(1, tgt_level),
            )
            _add_count(level_items, "4001", lv_gold)
            if exp_total > 0:
                # Standard intermediate battle record equivalent (1000 EXP each)
                _add_count(level_items, "2003", math.ceil(exp_total / 1000))
            notes.append(f"{_elite_label(cur_elite)} Lv.{cur_level} → {_elite_label(tgt_elite)} Lv.{max(1, tgt_level)}")

        # --- Stage 3: Common Skill 1..7 ---
        if num_skills > 0 and rarity >= 3:
            cur_s = [
                int(cur.get("skill1") or 0),
                int(cur.get("skill2") or 0),
                int(cur.get("skill3") or 0),
            ]
            cur_main = int(cur.get("main_skill_lvl") or 0)
            cur_base = min(7, max(cur_main, cur_s[0], cur_s[1], cur_s[2], 1))

            max_skill_cap = 7 if rarity == 3 else 10
            raw_tgt_s = [tgt.skill1, tgt.skill2, tgt.skill3]
            tgt_s: list[int] = []
            for idx in range(3):
                if idx >= num_skills:
                    tgt_s.append(0)
                    continue
                val = raw_tgt_s[idx]
                if val <= 0 and tgt.main_skill_lvl > 0:
                    val = tgt.main_skill_lvl
                val = min(max_skill_cap, val) if val > 0 else cur_s[idx]
                tgt_s.append(max(cur_s[idx], val))

            tgt_base = min(7, max(tgt.main_skill_lvl, tgt_s[0], tgt_s[1], tgt_s[2]))
            all_skill_costs = op.get("all_skill_costs") or []
            if tgt_base > cur_base:
                for lv in range(max(cur_base + 1, 2), tgt_base + 1):
                    idx_cost = lv - 2
                    if 0 <= idx_cost < len(all_skill_costs):
                        _add_cost_entries(common_skill_items, all_skill_costs[idx_cost])

            # --- Stage 4: Skill Masteries M1..M3 (levels 8..10) ---
            skills_meta = op.get("skills") or []
            for s_idx in range(min(3, num_skills)):
                cs = max(7, cur_s[s_idx])
                ts = min(10, tgt_s[s_idx])
                if ts <= cs:
                    continue
                m_costs = skills_meta[s_idx].get("mastery_costs") or []
                for m_lv in range(cs + 1, ts + 1):
                    m_idx = m_lv - 8
                    if 0 <= m_idx < len(m_costs):
                        _add_cost_entries(mastery_items, m_costs[m_idx])

            if any(tgt_s[i] > cur_s[i] for i in range(min(3, num_skills))) or tgt_base > cur_base:
                shown_cur = "/".join(str(max(cur_base, cur_s[i])) for i in range(min(3, num_skills)))
                shown_tgt = "/".join(str(max(tgt_base, tgt_s[i])) for i in range(min(3, num_skills)))
                notes.append(f"技能 {shown_cur} → {shown_tgt}")

        # --- Stage 5: Modules 1..3 ---
        if require_module and tgt.modules and rarity >= 4:
            cur_mods: dict[str, int] = {}
            raw_cur_mods = cur.get("unlocked_modules") or cur.get("modules")
            if isinstance(raw_cur_mods, dict):
                for mk, mv in raw_cur_mods.items():
                    cur_mods[str(mk).strip().upper()] = int(mv or 0)
            elif isinstance(raw_cur_mods, list):
                for m in raw_cur_mods:
                    if isinstance(m, dict) and m.get("name") and not m.get("locked"):
                        mk = str(m["name"]).strip().upper()
                        cur_mods[mk] = max(cur_mods.get(mk, 0), int(m.get("level") or 0))

            op_mods = op.get("modules") or {}
            for mtype, target_mlv in tgt.modules.items():
                mk = str(mtype).strip().upper()
                mod_info = op_mods.get(mk)
                if not isinstance(mod_info, dict):
                    continue
                costs_list = mod_info.get("costs") or []
                from_lv = cur_mods.get(mk, 0)
                to_lv = max(1, min(3, int(target_mlv or 1)))
                if to_lv <= from_lv:
                    continue
                for lv in range(from_lv + 1, to_lv + 1):
                    if 0 <= lv - 1 < len(costs_list):
                        _add_cost_entries(module_items, costs_list[lv - 1])
                notes.append(f"模组{mk} {from_lv}级 → {to_lv}级")

        total_items = _merge_item_maps(
            elite_items,
            level_items,
            common_skill_items,
            mastery_items,
            module_items,
        )
        return OperatorCostBreakdown(
            char_id=char_id,
            name=name,
            rarity=rarity,
            elite_items=elite_items,
            level_items=level_items,
            common_skill_items=common_skill_items,
            mastery_items=mastery_items,
            module_items=module_items,
            total_items=total_items,
            total_exp=exp_total,
            total_lmd=int(total_items.get("4001", 0)),
            notes=notes,
        )

    def calculate_batch_cost(
        self,
        plan_entries: list[dict[str, Any]],
        *,
        box_by_char_id: dict[str, dict[str, Any]] | None = None,
        require_module: bool = True,
    ) -> dict[str, Any]:
        """Compute per-operator and aggregated 5-stage incremental costs across a list of targets."""
        box = box_by_char_id or {}
        breakdowns: list[OperatorCostBreakdown] = []
        skipped: list[dict[str, str]] = []
        total_items: dict[str, int] = {}
        total_exp = 0

        for entry in plan_entries:
            ref = str(entry.get("char_id") or entry.get("operator") or entry.get("name") or "").strip()
            if not ref:
                continue
            cid = self.resolve_char_id(ref)
            if not cid:
                skipped.append({"operator": ref, "reason": "未在国服干员表中找到该干员"})
                continue
            cur = box.get(cid)
            if cur is None and entry.get("current"):
                cur = entry["current"]
            target_obj = entry.get("target") if isinstance(entry.get("target"), (dict, OperatorTrainingTarget)) else entry
            bd = self.calculate_operator_cost(
                cid,
                current=cur,
                target=target_obj,
                require_module=require_module,
            )
            breakdowns.append(bd)
            total_items = _merge_item_maps(total_items, bd.total_items)
            total_exp += bd.total_exp

        names = self.item_name_map()
        return {
            "operators": [bd.to_dict(names) for bd in breakdowns],
            "skipped": skipped,
            "total_exp": total_exp,
            "total_lmd": int(total_items.get("4001", 0)),
            "total_items": total_items,
            "total_items_named": [
                {"id": iid, "name": names.get(iid, iid), "count": cnt}
                for iid, cnt in sorted(total_items.items(), key=lambda kv: (-kv[1], kv[0]))
                if cnt > 0
            ],
        }
