from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

SKLAND_BASE_URL = "https://zonai.skland.com"
HYPERGRYPH_GRANT_URL = "https://as.hypergryph.com/user/oauth2/v2/grant"
SKLAND_APP_CODE = "4ca99fa6b56cc2ba"

BINDING_PATH = "/api/v1/game/player/binding"
PLAYER_INFO_PATH = "/api/v1/game/player/info"
CULTIVATE_PLAYER_PATH = "/api/v1/game/cultivate/player"
GENERATE_CRED_PATH = "/api/v1/user/auth/generate_cred_by_code"

DEFAULT_WEB_PLATFORM = "3"
DEFAULT_WEB_VNAME = "1.2.0"
DEFAULT_WEB_DID = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/118.0"
DEFAULT_USER_AGENT = "Skland/1.5.1 (com.hypergryph.skland; build:100001014; Android 31; ) Okhttp/4.11.0"

# Skland error codes indicating expired / invalid cred or token
_AUTH_EXPIRED_CODES = {10001, 10002, 10003, 10004}


class SklandError(RuntimeError):
    """Error raised when communicating with Skland / Hypergryph OAuth APIs."""

    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = int(code)


class SklandAuthError(SklandError):
    """Authentication or credential format error (never includes raw secrets)."""


def redact_secret(value: str | None) -> str:
    """Mask sensitive credential strings for safe logging or status display."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) <= 6:
        return "***"
    return f"{raw[:2]}***{raw[-2:]}"


_INVALID_CRED_SENTINELS = {"null", "undefined", "none", "nil", "nan"}


def _validate_cred_part(value: str, label: str) -> str:
    if not value or value.lower() in _INVALID_CRED_SENTINELS:
        raise SklandAuthError(
            f"森空岛凭证缺少有效的 {label}（检测到空值或 '{value or '空'}'）："
            "请确认已在浏览器登录 https://www.skland.com 后再读取 SK_OAUTH_CRED_KEY 与 SK_TOKEN_CACHE_KEY，"
            "或改用鹰角通行证 skland_hg_token。"
        )
    return value


def parse_cred_token(raw_cred: str, sign_token: str = "") -> tuple[str, str]:
    """Parse Skland credentials from either 'cred,token' or separate (cred, sign_token)."""
    cleaned_cred = "".join(str(raw_cred or "").split()).replace('"', "").replace("'", "")
    cleaned_tok = "".join(str(sign_token or "").split()).replace('"', "").replace("'", "")

    if "," in cleaned_cred:
        parts = [p for p in cleaned_cred.split(",") if p]
        if len(parts) < 2:
            raise SklandAuthError("森空岛凭证格式不正确：应为 'cred,token'，或分别配置 skland_cred 与 skland_sign_token。")
        return _validate_cred_part(parts[0], "cred"), _validate_cred_part(parts[1], "sign_token")

    if cleaned_cred and cleaned_tok:
        return _validate_cred_part(cleaned_cred, "cred"), _validate_cred_part(cleaned_tok, "sign_token")

    if cleaned_cred and not cleaned_tok:
        raise SklandAuthError(
            "仅配置了 skland_cred 而缺少签名 token：请使用 'cred,token' 格式，或补充配置 skland_sign_token / skland_hg_token。"
        )
    raise SklandAuthError("未配置森空岛凭证（skland_cred 或 skland_hg_token）。")


def compute_skland_sign(
    path: str,
    query_or_body: str,
    sign_token: str,
    *,
    timestamp: str | None = None,
    platform: str = DEFAULT_WEB_PLATFORM,
    d_id: str = DEFAULT_WEB_DID,
    v_name: str = DEFAULT_WEB_VNAME,
    now_seconds: float | None = None,
) -> tuple[str, str, dict[str, str]]:
    """Compute Skland API HMAC-SHA256 + MD5 signature matching official web/app clients."""
    if timestamp is None:
        base_now = time.time() if now_seconds is None else float(now_seconds)
        # Slight negative skew guard matching Skland web clients
        timestamp = str(int(base_now - 0.3))

    header_ca = {
        "platform": str(platform),
        "timestamp": str(timestamp),
        "dId": str(d_id),
        "vName": str(v_name),
    }
    header_ca_str = json.dumps(header_ca, separators=(",", ":"), ensure_ascii=False)
    sign_text = f"{path}{query_or_body or ''}{timestamp}{header_ca_str}"
    hmac_hex = hmac.new(
        sign_token.encode("utf-8"),
        sign_text.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    final_sign = hashlib.md5(hmac_hex.encode("utf-8")).hexdigest()
    return timestamp, final_sign, header_ca


def build_skland_headers(
    path: str,
    query_or_body: str,
    cred: str,
    sign_token: str,
    *,
    timestamp: str | None = None,
    platform: str = DEFAULT_WEB_PLATFORM,
    d_id: str = DEFAULT_WEB_DID,
    v_name: str = DEFAULT_WEB_VNAME,
    now_seconds: float | None = None,
) -> dict[str, str]:
    """Build signed HTTP headers for zonai.skland.com requests."""
    _ts, sign, header_ca = compute_skland_sign(
        path=path,
        query_or_body=query_or_body,
        sign_token=sign_token,
        timestamp=timestamp,
        platform=platform,
        d_id=d_id,
        v_name=v_name,
        now_seconds=now_seconds,
    )
    return {
        **header_ca,
        "cred": cred,
        "sign": sign,
        "User-Agent": DEFAULT_USER_AGENT,
    }


def _parse_rarity(raw: Any) -> int:
    if isinstance(raw, int):
        # ArknightsGameData legacy int rarity is 0-5, while normalized rarity is 1-6; handle carefully elsewhere.
        return raw
    s = str(raw or "").strip().upper()
    if s.startswith("TIER_"):
        try:
            return int(s.split("_", 1)[1])
        except ValueError:
            return 0
    if s.isdigit():
        return int(s)
    return 0


@dataclass
class ModuleState:
    equip_id: str
    type_name: str  # "X" / "Y" / "A" / "D" / "B" / "" (for original badge)
    level: int
    locked: bool
    display_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.equip_id,
            "name": self.type_name,
            "display_name": self.display_name,
            "level": self.level,
            "locked": self.locked,
        }


@dataclass
class OperatorBoxState:
    char_id: str
    name: str
    rarity: int
    profession: str
    elite: int
    level: int
    main_skill_lvl: int
    skill1: int
    skill2: int
    skill3: int
    modules: list[ModuleState] = field(default_factory=list)
    max_module_level: int = 0
    potential: int = 0
    favor_percent: int = 0

    @property
    def unlocked_modules(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for m in self.modules:
            if m.type_name and not m.locked and m.level > 0:
                out[m.type_name.upper()] = max(out.get(m.type_name.upper(), 0), m.level)
        return out

    def skill_level(self, skill_index: int) -> int:
        if skill_index == 1:
            return self.skill1
        if skill_index == 2:
            return self.skill2
        if skill_index == 3:
            return self.skill3
        return 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "char_id": self.char_id,
            "name": self.name,
            "rarity": self.rarity,
            "profession": self.profession,
            "elite": self.elite,
            "level": self.level,
            "main_skill_lvl": self.main_skill_lvl,
            "skill1": self.skill1,
            "skill2": self.skill2,
            "skill3": self.skill3,
            "modules": [m.to_dict() for m in self.modules],
            "unlocked_modules": self.unlocked_modules,
            "max_module_level": self.max_module_level,
            "potential": self.potential,
            "favor_percent": self.favor_percent,
        }


@dataclass
class SklandBinding:
    uid: str
    nick_name: str
    channel_name: str
    channel_master_id: int
    is_official: bool
    is_default: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "nick_name": self.nick_name,
            "channel_name": self.channel_name,
            "channel_master_id": self.channel_master_id,
            "is_official": self.is_official,
            "is_default": self.is_default,
        }


@dataclass
class SklandBoxSnapshot:
    uid: str
    nick_name: str
    channel_name: str
    is_official: bool
    player_level: int
    fetched_at: float
    operators: list[OperatorBoxState]
    bindings: list[SklandBinding] = field(default_factory=list)
    sanity_current: int | None = None
    sanity_max: int | None = None
    lmd: int | None = None

    def by_char_id(self) -> dict[str, OperatorBoxState]:
        return {op.char_id: op for op in self.operators}

    def by_name(self) -> dict[str, OperatorBoxState]:
        return {op.name: op for op in self.operators if op.name}

    def to_summary_dict(self) -> dict[str, Any]:
        e2_count = sum(1 for op in self.operators if op.elite >= 2)
        m3_skills = sum(
            (1 if op.skill1 >= 10 else 0) + (1 if op.skill2 >= 10 else 0) + (1 if op.skill3 >= 10 else 0)
            for op in self.operators
        )
        mod_unlocked = sum(len(op.unlocked_modules) for op in self.operators)
        summary: dict[str, Any] = {
            "uid": self.uid,
            "nick_name": self.nick_name,
            "channel_name": self.channel_name,
            "is_official": self.is_official,
            "player_level": self.player_level,
            "sanity_current": self.sanity_current,
            "sanity_max": self.sanity_max,
            "total_operators": len(self.operators),
            "elite2_count": e2_count,
            "mastery3_skill_count": m3_skills,
            "unlocked_module_count": mod_unlocked,
            "fetched_at": self.fetched_at,
        }
        if self.lmd is not None:
            summary["lmd"] = self.lmd
        return summary


@dataclass
class SklandDepotSnapshot:
    uid: str
    fetched_at: float
    items: dict[str, int]
    source: str = "skland_cultivate"

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "source": self.source,
            "item_count": len(self.items),
            "lmd": self.items.get("4001"),
            "fetched_at": self.fetched_at,
        }


def parse_cultivate_items(data: dict[str, Any] | None) -> dict[str, int]:
    """Parse official Skland /api/v1/game/cultivate/player depot items into {itemId: count}."""
    if not isinstance(data, dict):
        return {}
    items: dict[str, int] = {}
    raw_items = data.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            iid = str(entry.get("id") or entry.get("itemId") or "").strip()
            if not iid:
                continue
            try:
                cnt = int(entry.get("count") if "count" in entry else entry.get("quantity", 0))
            except (TypeError, ValueError):
                continue
            if cnt >= 0:
                items[iid] = cnt
    elif isinstance(raw_items, dict):
        for k, v in raw_items.items():
            iid = str(k or "").strip()
            if not iid:
                continue
            try:
                cnt = int(v)
            except (TypeError, ValueError):
                continue
            if cnt >= 0:
                items[iid] = cnt

    # Supplement LMD (4001) if exposed as top-level gold/lmd field
    if "4001" not in items:
        for key in ("gold", "lmd", "4001"):
            val = data.get(key)
            if isinstance(val, (int, float)) and val >= 0:
                items["4001"] = int(val)
                break
    return items


def _build_mock_depot() -> SklandDepotSnapshot:
    return SklandDepotSnapshot(
        uid="80000001",
        fetched_at=time.time(),
        items={
            "4001": 650000,
            "2003": 120,
            "2004": 45,
            "30011": 40,
            "30012": 85,
            "30013": 12,
            "30014": 2,
            "30022": 30,
            "30052": 20,
            "30053": 15,
            "30064": 3,
            "30074": 4,
            "30094": 5,
            "30115": 2,
            "30135": 2,
            "30145": 1,
            "31014": 6,
            "31034": 3,
            "3261": 5,
            "3263": 2,
            "3301": 40,
            "3302": 35,
            "3303": 20,
            "mod_unlock_token": 8,
            "mod_update_token_1": 80,
            "mod_update_token_2": 30,
        },
        source="skland_cultivate_mock",
    )


def choose_binding(
    bindings: list[SklandBinding],
    *,
    preferred_uid: str = "",
    preferred_channel: str = "auto",
    arknights_package: str = "",
) -> SklandBinding | None:
    """Select the target Arknights account binding (supports Official & Bilibili)."""
    if not bindings:
        return None
    uid_q = str(preferred_uid or "").strip()
    if uid_q:
        for b in bindings:
            if b.uid == uid_q:
                return b

    ch = str(preferred_channel or "auto").strip().lower()
    if ch == "auto":
        if "bilibili" in str(arknights_package or "").lower():
            ch = "bilibili"
        else:
            ch = "default"

    if ch in ("bilibili", "b", "b服"):
        for b in bindings:
            if not b.is_official or b.channel_master_id == 2 or "b" in b.channel_name.lower():
                return b
    elif ch in ("official", "官服"):
        for b in bindings:
            if b.is_official or b.channel_master_id == 1:
                return b
    else:
        for b in bindings:
            if b.is_default:
                return b
        for b in bindings:
            if b.is_official:
                return b

    return bindings[0]


def format_skland_characters(
    chars: list[dict[str, Any]],
    *,
    operator_meta: dict[str, dict[str, Any]] | None = None,
    equipment_info_map: dict[str, dict[str, Any]] | None = None,
    char_info_map: dict[str, dict[str, Any]] | None = None,
) -> list[OperatorBoxState]:
    """Normalize raw Skland player/info `chars` list into OperatorBoxState entries."""
    op_meta = operator_meta or {}
    eq_map = equipment_info_map or {}
    ci_map = char_info_map or {}

    def _parse_single(
        char_id: str,
        raw_skills: list[dict[str, Any]],
        raw_equips: list[dict[str, Any]],
        *,
        elite: int,
        level: int,
        main_skill_lvl: int,
        potential: int,
        favor_percent: int,
    ) -> OperatorBoxState:
        meta = op_meta.get(char_id) or {}
        ci = ci_map.get(char_id) or {}
        name = str(meta.get("name") or ci.get("name") or char_id)
        rarity = int(meta.get("rarity") or 0)
        if rarity <= 0:
            raw_r = ci.get("rarity")
            if isinstance(raw_r, int) and 0 <= raw_r <= 5:
                rarity = raw_r + 1
            else:
                rarity = _parse_rarity(raw_r)
        profession = str(meta.get("profession") or ci.get("profession") or "")

        def _skill_at(idx: int) -> int:
            if idx >= len(raw_skills):
                return 0
            sk = raw_skills[idx] if isinstance(raw_skills[idx], dict) else {}
            explicit = sk.get("level")
            if explicit is not None and explicit != "":
                try:
                    val = int(explicit)
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    pass
            spec = int(sk.get("specializeLevel") or 0)
            return main_skill_lvl + spec if main_skill_lvl > 0 else spec

        modules: list[ModuleState] = []
        real_unlocked_levels: list[int] = []
        meta_mods = meta.get("modules") if isinstance(meta.get("modules"), dict) else {}
        equip_id_to_type: dict[str, str] = {}
        for tname, mobj in meta_mods.items():
            if isinstance(mobj, dict) and mobj.get("id"):
                equip_id_to_type[str(mobj["id"])] = str(tname).upper()

        for eq in raw_equips:
            if not isinstance(eq, dict):
                continue
            eid = str(eq.get("id") or "").strip()
            if not eid:
                continue
            eq_info = eq_map.get(eid)
            type_name = ""
            display_name = ""
            if isinstance(eq_info, dict):
                type_name = str(eq_info.get("typeName2") or "").strip().upper()
                display_name = str(eq_info.get("name") or "").strip()
            elif eid in equip_id_to_type:
                type_name = equip_id_to_type[eid]

            lvl = int(eq.get("level") or 0)
            locked = bool(eq.get("locked", False))
            modules.append(
                ModuleState(
                    equip_id=eid,
                    type_name=type_name,
                    level=lvl,
                    locked=locked,
                    display_name=display_name,
                )
            )
            # Only unlocked real modules (with typeName2 like X/Y/A/D/B, excluding original badges) count
            is_real = bool(type_name) if (eq_info is not None or equip_id_to_type) else True
            if not locked and is_real and lvl > 0:
                real_unlocked_levels.append(lvl)

        return OperatorBoxState(
            char_id=char_id,
            name=name,
            rarity=rarity,
            profession=profession,
            elite=elite,
            level=level,
            main_skill_lvl=main_skill_lvl,
            skill1=_skill_at(0),
            skill2=_skill_at(1),
            skill3=_skill_at(2),
            modules=modules,
            max_module_level=max(real_unlocked_levels) if real_unlocked_levels else 0,
            potential=potential,
            favor_percent=favor_percent,
        )

    results: list[OperatorBoxState] = []
    seen_ids: set[str] = set()
    for ch in chars or []:
        if not isinstance(ch, dict):
            continue
        char_id = str(ch.get("charId") or ch.get("id") or "").strip()
        if not char_id:
            continue
        elite = int(ch.get("evolvePhase") or 0)
        level = int(ch.get("level") or 0)
        main_skill_lvl = int(ch.get("mainSkillLvl") or 0)
        potential = int(ch.get("potentialRank") or 0)
        favor = int(ch.get("favorPercent") or 0)
        raw_skills = ch.get("skills") if isinstance(ch.get("skills"), list) else []
        raw_equips = ch.get("equip") if isinstance(ch.get("equip"), list) else (
            ch.get("equips") if isinstance(ch.get("equips"), list) else []
        )

        # Handle multi-form characters like Amiya (`tmpl` dict with Guard/Medic forms)
        tmpl = ch.get("tmpl")
        if isinstance(tmpl, dict) and tmpl:
            for tmpl_cid, tmpl_data in tmpl.items():
                tcid = str(tmpl_cid or "").strip()
                if not tcid or tcid in seen_ids or not isinstance(tmpl_data, dict):
                    continue
                t_skills = tmpl_data.get("skills") if isinstance(tmpl_data.get("skills"), list) else raw_skills
                t_equips = tmpl_data.get("equip") if isinstance(tmpl_data.get("equip"), list) else raw_equips
                results.append(
                    _parse_single(
                        tcid,
                        t_skills,
                        t_equips,
                        elite=elite,
                        level=level,
                        main_skill_lvl=main_skill_lvl,
                        potential=potential,
                        favor_percent=favor,
                    )
                )
                seen_ids.add(tcid)
            if char_id in seen_ids:
                continue

        if char_id not in seen_ids:
            results.append(
                _parse_single(
                    char_id,
                    raw_skills,
                    raw_equips,
                    elite=elite,
                    level=level,
                    main_skill_lvl=main_skill_lvl,
                    potential=potential,
                    favor_percent=favor,
                )
            )
            seen_ids.add(char_id)

    return results


def _build_mock_box() -> SklandBoxSnapshot:
    """Realistic mock Bilibili Box snapshot for --mock mode and unit testing."""
    ops = [
        OperatorBoxState(
            char_id="char_4133_logos",
            name="逻各斯",
            rarity=6,
            profession="CASTER",
            elite=2,
            level=60,
            main_skill_lvl=7,
            skill1=7,
            skill2=7,
            skill3=10,
            modules=[ModuleState("uniequip_002_logos", "D", 3, False, "逻各斯模组D")],
            max_module_level=3,
            potential=1,
            favor_percent=200,
        ),
        OperatorBoxState(
            char_id="char_1035_wisdel",
            name="维什戴尔",
            rarity=6,
            profession="SNIPER",
            elite=2,
            level=90,
            main_skill_lvl=7,
            skill1=7,
            skill2=7,
            skill3=10,
            modules=[ModuleState("uniequip_002_wisdel", "X", 3, False, "维什戴尔模组X")],
            max_module_level=3,
            potential=2,
            favor_percent=200,
        ),
        OperatorBoxState(
            char_id="char_003_kalts",
            name="凯尔希",
            rarity=6,
            profession="MEDIC",
            elite=1,
            level=50,
            main_skill_lvl=7,
            skill1=7,
            skill2=7,
            skill3=7,
            modules=[],
            max_module_level=0,
            potential=1,
            favor_percent=100,
        ),
        OperatorBoxState(
            char_id="char_4087_ines",
            name="伊内丝",
            rarity=6,
            profession="PIONEER",
            elite=2,
            level=60,
            main_skill_lvl=7,
            skill1=7,
            skill2=8,
            skill3=7,
            modules=[ModuleState("uniequip_002_ines", "Y", 1, True, "伊内丝模组Y")],
            max_module_level=0,
            potential=0,
            favor_percent=150,
        ),
        OperatorBoxState(
            char_id="char_151_myrtle",
            name="桃金娘",
            rarity=4,
            profession="PIONEER",
            elite=2,
            level=70,
            main_skill_lvl=7,
            skill1=10,
            skill2=7,
            skill3=0,
            modules=[],
            max_module_level=0,
            potential=5,
            favor_percent=200,
        ),
    ]
    binding = SklandBinding(
        uid="80000001",
        nick_name="MockDoctor",
        channel_name="B服",
        channel_master_id=2,
        is_official=False,
        is_default=True,
    )
    return SklandBoxSnapshot(
        uid=binding.uid,
        nick_name=binding.nick_name,
        channel_name=binding.channel_name,
        is_official=False,
        player_level=120,
        fetched_at=time.time(),
        operators=ops,
        bindings=[binding],
        sanity_current=112,
        sanity_max=135,
        lmd=650000,
    )


class SklandClient:
    """Async Skland (森空岛) client supporting cred,token and Hypergryph OAuth token exchange."""

    def __init__(
        self,
        *,
        cred: str = "",
        sign_token: str = "",
        hg_token: str = "",
        uid: str = "",
        channel: str = "auto",
        arknights_package: str = "",
        base_url: str = SKLAND_BASE_URL,
        grant_url: str = HYPERGRYPH_GRANT_URL,
        cache_ttl_seconds: float = 120.0,
        mock_mode: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._raw_cred = str(cred or "").strip()
        self._raw_sign_token = str(sign_token or "").strip()
        self._hg_token = str(hg_token or "").strip()
        self.preferred_uid = str(uid or "").strip()
        self.preferred_channel = str(channel or "auto").strip()
        self.arknights_package = str(arknights_package or "").strip()
        self.base_url = base_url.rstrip("/")
        self.grant_url = grant_url
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self.mock_mode = bool(mock_mode)
        self._external_client = http_client

        # Cached exchanged cred+sign_token (from hg_token) and snapshots
        self._cached_cred: str = ""
        self._cached_sign_token: str = ""
        self._box_cache: dict[str, SklandBoxSnapshot] = {}
        self._depot_cache: dict[str, SklandDepotSnapshot] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self._raw_cred or self._hg_token)

    def auth_mode_summary(self) -> str:
        if self._raw_cred:
            return f"cred+token ({redact_secret(self._raw_cred.split(',')[0])})"
        if self._hg_token:
            return f"hypergryph_token ({redact_secret(self._hg_token)})"
        return "未配置"

    def invalidate_cache(self) -> None:
        self._box_cache.clear()
        self._depot_cache.clear()

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if self._external_client is not None:
            resp = await self._external_client.request(method, url, headers=headers, content=content, timeout=20.0)
            return resp.status_code, resp.json()

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.request(method, url, headers=headers, content=content)
            return resp.status_code, resp.json()

    async def exchange_hg_token(self, hg_token: str | None = None) -> tuple[str, str]:
        """Exchange a Hypergryph official account token for Skland (cred, sign_token)."""
        token = str(hg_token or self._hg_token).strip()
        if not token:
            raise SklandAuthError("未配置鹰角通行证 token（skland_hg_token）。")

        # Step 1: OAuth2 grant code
        grant_body = json.dumps(
            {"appCode": SKLAND_APP_CODE, "token": token, "type": 0},
            separators=(",", ":"),
        ).encode("utf-8")
        status, grant_payload = await self._request_json(
            "POST",
            self.grant_url,
            headers={"Content-Type": "application/json", "User-Agent": DEFAULT_USER_AGENT},
            content=grant_body,
        )
        if status >= 400 or grant_payload.get("status") not in (0, None):
            msg = str(grant_payload.get("msg") or grant_payload.get("message") or f"HTTP {status}")
            raise SklandAuthError(f"鹰角通行证 OAuth 授权失败：{msg}")
        grant_code = str(((grant_payload.get("data") or {}).get("code")) or "").strip()
        if not grant_code:
            raise SklandAuthError("鹰角通行证 OAuth 未返回有效的 grant code，请检查 token 是否过期。")

        # Step 2: Generate Skland cred & sign_token
        cred_body_str = json.dumps({"kind": 1, "code": grant_code}, separators=(",", ":"))
        status2, cred_payload = await self._request_json(
            "POST",
            f"{self.base_url}{GENERATE_CRED_PATH}",
            headers={
                "Content-Type": "application/json",
                "User-Agent": DEFAULT_USER_AGENT,
                "platform": DEFAULT_WEB_PLATFORM,
                "vName": "1.0.0",
                "dId": "",
            },
            content=cred_body_str.encode("utf-8"),
        )
        if status2 >= 400 or int(cred_payload.get("code", -1)) != 0:
            msg2 = str(cred_payload.get("message") or f"HTTP {status2}")
            raise SklandAuthError(f"森空岛换取 cred 失败：{msg2}", code=int(cred_payload.get("code") or 0))
        data = cred_payload.get("data") or {}
        cred = str(data.get("cred") or "").strip()
        sign_tok = str(data.get("token") or "").strip()
        if not cred or not sign_tok:
            raise SklandAuthError("森空岛 generate_cred_by_code 返回缺少 cred 或 token。")

        self._cached_cred = cred
        self._cached_sign_token = sign_tok
        logger.info("Exchanged Hypergryph token for Skland cred (%s).", redact_secret(cred))
        return cred, sign_tok

    async def _resolve_credentials(self, *, force_exchange: bool = False) -> tuple[str, str]:
        if not force_exchange and self._cached_cred and self._cached_sign_token:
            return self._cached_cred, self._cached_sign_token
        if not force_exchange and self._raw_cred:
            return parse_cred_token(self._raw_cred, self._raw_sign_token)
        if self._hg_token:
            return await self.exchange_hg_token(self._hg_token)
        raise SklandAuthError(
            "尚未配置森空岛凭证。请在 config.yaml 的 arknights.skland_cred 填入 'cred,token'，"
            "或配置 arknights.skland_hg_token（或环境变量 SKLAND_CRED / SKLAND_HG_TOKEN）。"
        )

    async def _signed_get(self, path: str, query: str = "") -> dict[str, Any]:
        cred, sign_tok = await self._resolve_credentials(force_exchange=False)
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")

        for attempt in range(2):
            headers = build_skland_headers(path, query, cred, sign_tok)
            status, payload = await self._request_json("GET", url, headers=headers)
            code = int(payload.get("code", -1)) if isinstance(payload, dict) else -1
            if status == 200 and code == 0:
                return payload
            is_auth_fail = status in (401, 403) or code in _AUTH_EXPIRED_CODES
            if is_auth_fail and attempt == 0 and self._hg_token:
                logger.info("Skland cred expired (code=%s); refreshing via Hypergryph token.", code)
                cred, sign_tok = await self._resolve_credentials(force_exchange=True)
                continue
            msg = str(payload.get("message") if isinstance(payload, dict) else "") or f"HTTP {status}"
            if is_auth_fail:
                raise SklandAuthError(f"森空岛鉴权失败（code={code}）：{msg}，请更新 cred,token 或通行证 token。", code=code)
            raise SklandError(f"森空岛接口请求失败（{path}, code={code}）：{msg}", code=code)

        raise SklandAuthError("森空岛鉴权重试后仍然失败。")

    async def fetch_bindings(self) -> list[SklandBinding]:
        if self.mock_mode:
            return _build_mock_box().bindings
        payload = await self._signed_get(BINDING_PATH)
        apps = (payload.get("data") or {}).get("list") or []
        bindings: list[SklandBinding] = []
        for app in apps:
            if not isinstance(app, dict) or app.get("appCode") != "arknights":
                continue
            for item in app.get("bindingList") or []:
                if not isinstance(item, dict) or not item.get("uid"):
                    continue
                bindings.append(
                    SklandBinding(
                        uid=str(item["uid"]).strip(),
                        nick_name=str(item.get("nickName") or "").strip(),
                        channel_name=str(item.get("channelName") or ("官服" if item.get("isOfficial") else "B服")).strip(),
                        channel_master_id=int(item.get("channelMasterId") or (1 if item.get("isOfficial") else 2)),
                        is_official=bool(item.get("isOfficial", False)),
                        is_default=bool(item.get("isDefault", False)),
                    )
                )
        return bindings

    async def fetch_box(
        self,
        *,
        uid: str = "",
        channel: str = "",
        operator_meta: dict[str, dict[str, Any]] | None = None,
        force_refresh: bool = False,
    ) -> SklandBoxSnapshot:
        """Fetch the player's full Arknights operator box from Skland."""
        if self.mock_mode:
            return _build_mock_box()

        target_uid = str(uid or self.preferred_uid).strip()
        cache_key = target_uid or f"auto:{channel or self.preferred_channel}"
        if not force_refresh and self.cache_ttl_seconds > 0:
            cached = self._box_cache.get(cache_key)
            if cached is not None and (time.time() - cached.fetched_at) < self.cache_ttl_seconds:
                return cached

        bindings = await self.fetch_bindings()
        chosen = choose_binding(
            bindings,
            preferred_uid=target_uid,
            preferred_channel=channel or self.preferred_channel,
            arknights_package=self.arknights_package,
        )
        if not target_uid:
            if chosen is None:
                raise SklandError("未在森空岛账号下找到绑定的《明日方舟》角色，请确认已在森空岛绑定官服或 B 服账号。")
            target_uid = chosen.uid

        query = f"uid={quote(target_uid, safe='')}"
        payload = await self._signed_get(PLAYER_INFO_PATH, query=query)
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise SklandError("森空岛 player/info 返回数据结构异常。")

        chars = data.get("chars") if isinstance(data.get("chars"), list) else []
        equip_map = data.get("equipmentInfoMap") if isinstance(data.get("equipmentInfoMap"), dict) else {}
        char_info_map = data.get("charInfoMap") if isinstance(data.get("charInfoMap"), dict) else {}
        operators = format_skland_characters(
            chars,
            operator_meta=operator_meta,
            equipment_info_map=equip_map,
            char_info_map=char_info_map,
        )

        status = data.get("status") if isinstance(data.get("status"), dict) else {}
        ap = status.get("ap") if isinstance(status.get("ap"), dict) else {}
        sanity_cur = int(ap["current"]) if isinstance(ap.get("current"), (int, float)) else None
        sanity_max = int(ap["max"]) if isinstance(ap.get("max"), (int, float)) else None
        lmd_val = int(status["gold"]) if isinstance(status.get("gold"), (int, float)) else None

        snap = SklandBoxSnapshot(
            uid=target_uid,
            nick_name=str(status.get("name") or (chosen.nick_name if chosen else "")),
            channel_name=chosen.channel_name if chosen else ("B服" if "bilibili" in self.arknights_package.lower() else "未知"),
            is_official=chosen.is_official if chosen else ("bilibili" not in self.arknights_package.lower()),
            player_level=int(status.get("level") or 0),
            fetched_at=time.time(),
            operators=operators,
            bindings=bindings,
            sanity_current=sanity_cur,
            sanity_max=sanity_max,
            lmd=lmd_val,
        )
        self._box_cache[cache_key] = snap
        self._box_cache[target_uid] = snap
        return snap

    async def fetch_depot(
        self,
        *,
        uid: str = "",
        channel: str = "",
        fallback_lmd: int | None = None,
        force_refresh: bool = False,
    ) -> SklandDepotSnapshot:
        """Fetch real-time official depot inventory via Skland /api/v1/game/cultivate/player."""
        if self.mock_mode:
            return _build_mock_depot()

        target_uid = str(uid or self.preferred_uid).strip()
        cache_key = target_uid or f"auto:{channel or self.preferred_channel}"
        if not force_refresh and self.cache_ttl_seconds > 0:
            cached = self._depot_cache.get(cache_key)
            if cached is not None and (time.time() - cached.fetched_at) < self.cache_ttl_seconds:
                return cached

        if not target_uid:
            bindings = await self.fetch_bindings()
            chosen = choose_binding(
                bindings,
                preferred_uid=target_uid,
                preferred_channel=channel or self.preferred_channel,
                arknights_package=self.arknights_package,
            )
            if chosen is None:
                raise SklandError("未在森空岛账号下找到绑定的《明日方舟》角色，无法拉取仓库物资。")
            target_uid = chosen.uid

        query = f"uid={quote(target_uid, safe='')}"
        payload = await self._signed_get(CULTIVATE_PLAYER_PATH, query=query)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise SklandError("森空岛 cultivate/player 返回数据结构异常。")

        items = parse_cultivate_items(data)
        if "4001" not in items and fallback_lmd is not None and fallback_lmd >= 0:
            items["4001"] = int(fallback_lmd)

        snap = SklandDepotSnapshot(
            uid=target_uid,
            fetched_at=time.time(),
            items=items,
            source="skland_cultivate",
        )
        self._depot_cache[cache_key] = snap
        self._depot_cache[target_uid] = snap
        return snap
