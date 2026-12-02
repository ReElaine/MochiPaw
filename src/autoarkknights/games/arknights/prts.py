from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Suffixes appended by Arknights stages.json for rerun / permanent side stories (even before #f#/#s)
_RERUN_SUFFIX_RE = re.compile(r"(_rep|_perm)(?=(#.*)?$)", re.IGNORECASE)
# Mode suffixes used in PRTS /arknights/level stage_id (#f# = 突袭/Challenge, #s = 标准/Story variant)
_MODE_SUFFIX_RE = re.compile(r"(#f#|#s)$", re.IGNORECASE)
# Trailing parenthetical mode tags in PRTS cat_three, e.g. 'H12-4（标准）', '12-4（磨难）'
_PAREN_TAG_RE = re.compile(r"[（(]\s*(标准|磨难|简单|突袭)\s*[）)]\s*$")
# Trailing space/inline Chinese mode tags typed by user/AI, e.g. 'OS-EX-1 突袭', '12-4磨难'
_TRAILING_MODE_RE = re.compile(r"(?:\s*[（(]?\s*(突袭|磨难|标准|简单)\s*[）)]?)\s*$")
# Extract numeric event sequence from stage_id like 'act56side_01', 'act6bossrush_01', 'act3break_04'
_ACT_NUM_RE = re.compile(r"^act(\d+)", re.IGNORECASE)

_DIFFICULTY_LABELS: dict[int, str] = {
    1: "仅普通",
    2: "仅突袭",
    3: "普通+突袭",
}

# Keep PRTS /arknights/level cache relatively fresh (2h) so Day-1 new events are picked up quickly
_PRTS_LEVELS_CACHE_TTL_S = 2 * 3600
_PRTS_LEVELS_REFRESH_COOLDOWN_S = 300


def strip_rerun_suffix(stage_id: str) -> str:
    return _RERUN_SUFFIX_RE.sub("", stage_id.strip())


def strip_mode_suffix(stage_id: str) -> str:
    return _MODE_SUFFIX_RE.sub("", stage_id.strip())


def canonical_stage_id(stage_id: str) -> str:
    """Return canonical base stage_id without _rep/_perm or #f#/#s suffixes."""
    return strip_mode_suffix(strip_rerun_suffix(stage_id))


def _normalize_code_key(text: str) -> str:
    """Normalize display stage code for case-insensitive lookup with unified half-width parentheses and dashes."""
    s = text.strip().upper()
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"[－—–]", "-", s)
    s = re.sub(r"\s+", "", s)
    return s


def _parse_stage_query(stage: str) -> tuple[str, bool, str | None]:
    """Parse user stage query into (cleaned_code, wants_hard, explicit_paren_tag).

    Examples:
        'OS-EX-1' -> ('OS-EX-1', False, None)
        'OS-EX-1 突袭' -> ('OS-EX-1', True, None)
        'act46side_ex01#f#' -> ('act46side_ex01#f#', True, None)
        '12-4 磨难' -> ('12-4', False, '磨难')
        'H12-4（标准）' -> ('H12-4', False, '标准')
    """
    raw = stage.strip()
    if not raw:
        return "", False, None

    wants_hard = raw.lower().endswith("#f#")
    explicit_tag: str | None = None

    m = _TRAILING_MODE_RE.search(raw)
    if m:
        tag = m.group(1)
        base = raw[: m.start()].strip()
        if base:
            if tag == "突袭":
                wants_hard = True
                raw = base
            else:
                explicit_tag = tag
                raw = base
    return raw, wants_hard, explicit_tag


def _extract_activity_num(stage_id: str) -> int:
    m = _ACT_NUM_RE.match(stage_id.strip())
    return int(m.group(1)) if m else 0


def _stage_id_priority(
    stage_id: str,
    paren_tag: str | None = None,
    cat_two: str = "",
    active_activity_name: str = "",
) -> tuple[int, int, int, int, int, int]:
    """Lower tuple = higher priority as default stage_id for a display stage code.

    Priority order:
      1. Matches current active event in MAA resource/version.json (if known)
      2. Untagged / 标准 over 简单 / 磨难
      3. Base stage_id over #f# / #s
      4. Clean stage_id over _rep / _perm
      5. Non-tough_ over tough_
      6. Newer event number (higher actNN, e.g. act56side_01 > act1dp_s01; act6bossrush > act1bossrush)
    """
    sid_low = stage_id.lower()
    active_rank = 1
    if active_activity_name and cat_two:
        a = active_activity_name.strip().lower()
        c = cat_two.strip().lower()
        if a and c and (a == c or a in c or c in a):
            active_rank = 0

    has_rerun = 1 if _RERUN_SUFFIX_RE.search(sid_low) else 0
    has_mode = 1 if _MODE_SUFFIX_RE.search(sid_low) else 0
    if paren_tag in (None, "", "标准"):
        tag_rank = 0
    elif paren_tag == "简单":
        tag_rank = 1
    else:
        tag_rank = 2
    is_tough = 1 if sid_low.startswith("tough_") else 0
    neg_act_num = -_extract_activity_num(sid_low)
    return (active_rank, tag_rank, has_mode, has_rerun, is_tough, neg_act_num)


def _format_difficulty(val: Any) -> str | None:
    if isinstance(val, int) and val in _DIFFICULTY_LABELS:
        return _DIFFICULTY_LABELS[val]
    return None


@dataclass
class CopilotSummary:
    copilot_id: int
    stage_name: str
    title: str
    views: int
    rating_level: float
    difficulty: str | None
    operators: list[str]
    groups: list[str]
    details: str

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.copilot_id,
            "stage_name": self.stage_name,
            "title": self.title,
            "views": self.views,
            "rating_level": self.rating_level,
            "operators": self.operators,
            "groups": self.groups,
            "details": self.details,
        }
        if self.difficulty is not None:
            out["difficulty"] = self.difficulty
        return out


class PRTSCopilotClient:
    """Async client for PRTS Copilot repository (prts.maa.plus) with full /arknights/level + stages.json resolver."""

    def __init__(
        self,
        base_url: str = "https://prts.maa.plus",
        cache_dir: str | Path = "data/copilots",
        maa_dir: str | Path | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cache_dir = Path(cache_dir)
        self.maa_dir = Path(maa_dir) if maa_dir else None
        self._external_client = http_client

        # Indexed stage_id candidates (ordered by priority, deduplicated)
        self._code_map: dict[str, list[str]] | None = None
        self._name_map: dict[str, list[str]] | None = None
        self._level_meta: dict[str, dict[str, str]] = {}
        self._prts_levels_data: list[dict[str, Any]] | None = None
        self._prts_levels_loaded: bool = False
        self._last_levels_fetch_ts: float = 0.0

    @property
    def _levels_cache_path(self) -> Path:
        return self.cache_dir / "prts_levels.json"

    def _invalidate_stage_index(self) -> None:
        self._code_map = None
        self._name_map = None
        self._level_meta = {}

    def invalidate_cache(self, reset_prts_levels: bool = True) -> None:
        """Clear in-memory stage index (and optionally force next query to refresh /arknights/level)."""
        self._invalidate_stage_index()
        if reset_prts_levels:
            self._prts_levels_data = None
            self._prts_levels_loaded = False
            self._last_levels_fetch_ts = 0.0

    def _load_current_activity_name(self) -> str:
        """Read current active event name from MAA resource/version.json if available."""
        if self.maa_dir is None:
            return ""
        for p in (
            self.maa_dir / "resource" / "version.json",
            self.maa_dir / "cache" / "resource" / "version.json",
        ):
            if not p.is_file():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    act = data.get("activity")
                    if isinstance(act, dict) and act.get("name"):
                        return str(act["name"]).strip()
            except Exception:
                continue
        return ""

    def _load_disk_prts_levels(self) -> tuple[list[dict[str, Any]] | None, bool]:
        """Load cached /arknights/level JSON from disk. Returns (levels, is_fresh)."""
        path = self._levels_cache_path
        if not path.is_file():
            return None, False
        try:
            age_s = max(0.0, time.time() - path.stat().st_mtime)
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            items = raw.get("data") if isinstance(raw, dict) else raw
            if isinstance(items, list) and items:
                return items, (age_s < _PRTS_LEVELS_CACHE_TTL_S)
        except Exception as exc:
            logger.warning("Failed to load cached PRTS levels from %s: %s", path, exc)
        return None, False

    async def _ensure_prts_levels(self, force_refresh: bool = False) -> None:
        """Ensure PRTS's complete /arknights/level index (EX/S/H/MO/Main/Event/CC...) is loaded."""
        if not force_refresh and self._prts_levels_loaded:
            return

        if not force_refresh and self._prts_levels_data is None:
            cached, is_fresh = self._load_disk_prts_levels()
            if cached is not None:
                self._prts_levels_data = cached
                self._invalidate_stage_index()
                if is_fresh:
                    self._prts_levels_loaded = True
                    return

        now = time.monotonic()
        if force_refresh and (now - self._last_levels_fetch_ts) < _PRTS_LEVELS_REFRESH_COOLDOWN_S:
            return

        self._last_levels_fetch_ts = now
        try:
            payload = await self._get_json("/arknights/level")
            data = payload.get("data") if isinstance(payload, dict) else payload
            if isinstance(data, list) and data:
                self._prts_levels_data = data
                self._prts_levels_loaded = True
                self._invalidate_stage_index()
                try:
                    self.cache_dir.mkdir(parents=True, exist_ok=True)
                    self._levels_cache_path.write_text(
                        json.dumps({"data": data}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                except Exception as exc:
                    logger.warning("Failed to save PRTS levels cache: %s", exc)
                logger.info("Loaded %d levels from PRTS /arknights/level", len(data))
                return
        except Exception as exc:
            logger.warning("Could not fetch PRTS /arknights/level (falling back to local cache/stages.json): %s", exc)

        self._prts_levels_loaded = True

    def _build_stage_index(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """Build case-insensitive lookup maps combining PRTS /arknights/level (complete) + MAA stages.json (fallback)."""
        if self._code_map is not None and self._name_map is not None:
            return self._code_map, self._name_map

        if self._prts_levels_data is None:
            cached, _ = self._load_disk_prts_levels()
            if cached is not None:
                self._prts_levels_data = cached

        active_activity = self._load_current_activity_name()

        # Temporary buckets storing (priority_tuple, stage_id)
        code_buckets: dict[str, list[tuple[tuple[int, int, int, int, int, int], str]]] = {}
        name_buckets: dict[str, list[tuple[tuple[int, int, int, int, int, int], str]]] = {}
        level_meta: dict[str, dict[str, str]] = {}

        def _add(
            bucket: dict[str, list[tuple[tuple[int, int, int, int, int, int], str]]],
            key: str,
            sid: str,
            prio: tuple[int, int, int, int, int, int],
        ) -> None:
            if not key or not sid:
                return
            bucket.setdefault(key, []).append((prio, sid))

        # 1. Primary source: PRTS /arknights/level (all 3500+ stages including EX, S, H, MO, TR, CC, etc.)
        for entry in self._prts_levels_data or []:
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("stage_id") or "").strip()
            if not sid:
                continue
            base_sid = canonical_stage_id(sid)
            cat_one = str(entry.get("cat_one") or "").strip()
            cat_two = str(entry.get("cat_two") or "").strip()
            cat_three = str(entry.get("cat_three") or "").strip()
            stage_title = str(entry.get("name") or "").strip()

            meta_obj = {
                "stage_id": base_sid,
                "cat_one": cat_one,
                "cat_two": cat_two,
                "cat_three": cat_three,
                "name": stage_title,
            }
            level_meta.setdefault(base_sid.lower(), meta_obj)
            level_meta.setdefault(sid.lower(), meta_obj)

            # Direct stage_id self-mapping
            _add(code_buckets, _normalize_code_key(sid), sid, (0, 0, 0, 0, 0, -_extract_activity_num(sid)))
            if base_sid and base_sid != sid:
                _add(code_buckets, _normalize_code_key(base_sid), base_sid, (0, 0, 0, 0, 0, -_extract_activity_num(base_sid)))

            if cat_three:
                m_tag = _PAREN_TAG_RE.search(cat_three)
                paren_tag = m_tag.group(1) if m_tag else None
                exact_key = _normalize_code_key(cat_three)
                prio_exact = _stage_id_priority(sid, None, cat_two=cat_two, active_activity_name=active_activity)
                _add(code_buckets, exact_key, base_sid, (prio_exact[0], prio_exact[1], 0, prio_exact[3], prio_exact[4], prio_exact[5]))
                if sid != base_sid:
                    _add(code_buckets, exact_key, sid, prio_exact)

                if m_tag:
                    base_code = _normalize_code_key(cat_three[: m_tag.start()])
                    prio_base = _stage_id_priority(sid, paren_tag, cat_two=cat_two, active_activity_name=active_activity)
                    _add(code_buckets, base_code, base_sid, (prio_base[0], prio_base[1], 0, prio_base[3], prio_base[4], prio_base[5]))
                    if sid != base_sid:
                        _add(code_buckets, base_code, sid, prio_base)

            if stage_title:
                title_key = _normalize_code_key(stage_title)
                prio_name = _stage_id_priority(sid, None, cat_two=cat_two, active_activity_name=active_activity)
                _add(name_buckets, title_key, base_sid, (prio_name[0], prio_name[1], 0, prio_name[3], prio_name[4], prio_name[5]))

        # 2. Secondary source: MAA resource/stages.json (drop stages + brand-new rerun _rep IDs)
        if self.maa_dir is not None:
            for path in (
                self.maa_dir / "resource" / "stages.json",
                self.maa_dir / "cache" / "resource" / "stages.json",
            ):
                if not path.is_file():
                    continue
                try:
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                except Exception as exc:
                    logger.warning("Failed to parse %s: %s", path, exc)
                    continue

                entries: list[tuple[str, str]] = []
                if isinstance(data, dict):
                    stages_dict = data.get("stages") if isinstance(data.get("stages"), dict) else data
                    for stage_id, info in stages_dict.items():
                        if isinstance(info, dict):
                            code = info.get("code") or info.get("stageCode") or info.get("name")
                            if isinstance(code, str) and code.strip():
                                entries.append((str(stage_id).strip(), code.strip()))
                            else:
                                entries.append((str(stage_id).strip(), ""))
                elif isinstance(data, list):
                    for info in data:
                        if isinstance(info, dict):
                            sid = info.get("stageId") or info.get("stage_id") or info.get("id")
                            code = info.get("code") or info.get("stageCode")
                            if sid:
                                entries.append((str(sid).strip(), str(code or "").strip()))

                for sid, code in entries:
                    if not sid:
                        continue
                    base_sid = canonical_stage_id(sid)
                    prio = _stage_id_priority(sid, None)
                    _add(code_buckets, _normalize_code_key(sid), sid, prio)
                    if code:
                        ckey = _normalize_code_key(code)
                        if base_sid and base_sid != sid:
                            _add(code_buckets, ckey, base_sid, (prio[0], prio[1], 0, 0, prio[4], prio[5]))
                        _add(code_buckets, ckey, sid, prio)
                if entries:
                    break

        def _finalize(buckets: dict[str, list[tuple[tuple[int, int, int, int, int, int], str]]]) -> dict[str, list[str]]:
            result: dict[str, list[str]] = {}
            for key, pairs in buckets.items():
                pairs.sort(key=lambda item: item[0])
                dedup: list[str] = []
                for _, sid in pairs:
                    if sid not in dedup:
                        dedup.append(sid)
                result[key] = dedup
            return result

        self._code_map = _finalize(code_buckets)
        self._name_map = _finalize(name_buckets)
        self._level_meta = level_meta
        return self._code_map, self._name_map

    def _lookup_mapped_ids(self, stage: str, activity: str | None = None) -> list[str]:
        """Resolve stage code / name / stage_id to ordered mapped stage_ids from index."""
        code_map, name_map = self._build_stage_index()
        cleaned, _, explicit_tag = _parse_stage_query(stage)
        if not cleaned:
            return []

        raw_key = _normalize_code_key(stage)
        clean_key = _normalize_code_key(cleaned)

        keys_to_try: list[str] = []
        if explicit_tag:
            keys_to_try.append(_normalize_code_key(f"{cleaned}({explicit_tag})"))
        keys_to_try.extend([raw_key, clean_key])

        matched: list[str] = []
        for key in keys_to_try:
            if key in code_map:
                matched = list(code_map[key])
                break

        if not matched and clean_key in name_map:
            matched = list(name_map[clean_key])

        if matched and activity and activity.strip():
            act_q = activity.strip().lower()
            filtered = []
            for sid in matched:
                meta = self._level_meta.get(canonical_stage_id(sid).lower()) or self._level_meta.get(sid.lower()) or {}
                hay = f"{meta.get('cat_two', '')} {meta.get('name', '')} {sid}".lower()
                if act_q in hay:
                    filtered.append(sid)
            if filtered:
                return filtered

        return matched

    def _distinct_mapped_bases(self, mapped: list[str]) -> list[str]:
        bases: list[str] = []
        for sid in mapped:
            b = canonical_stage_id(sid)
            if b and b not in bases:
                bases.append(b)
        return bases

    def resolve_stage_keyword(self, stage: str, activity: str | None = None) -> str:
        """Resolve a user-facing stage code (e.g. 'OS-10', 'OS-EX-1', 'DS-1', 'H12-4') to its canonical PRTS stage_id."""
        cleaned, _, _ = _parse_stage_query(stage)
        if not cleaned:
            return stage.strip()
        mapped = self._lookup_mapped_ids(stage, activity=activity)
        if mapped:
            return canonical_stage_id(mapped[0])
        return canonical_stage_id(cleaned)

    def stage_candidates(self, stage: str, activity: str | None = None) -> list[str]:
        """Return ordered candidate levelKeywords for the PRIMARY resolved stage (never silently falling back to an unrelated activity)."""
        cleaned, wants_hard, _ = _parse_stage_query(stage)
        if not cleaned:
            return []

        mapped = self._lookup_mapped_ids(stage, activity=activity)
        ordered: list[str] = []

        def _push(val: str) -> None:
            v = val.strip()
            if v and v not in ordered:
                ordered.append(v)

        if mapped:
            # Lock to the top-ranked stage's canonical base so e.g. DS-1 (act56side_01) never silently mixes in act1dp_s01
            primary_base = canonical_stage_id(mapped[0])
            _push(primary_base)
            for sid in mapped:
                if canonical_stage_id(sid).lower() == primary_base.lower():
                    _push(strip_rerun_suffix(sid))
                    _push(sid)
            if wants_hard:
                _push(f"{primary_base}#f#")
        else:
            _push(canonical_stage_id(cleaned))
            _push(strip_rerun_suffix(cleaned))
            _push(cleaned)

        return ordered[:5]

    def stage_aliases(self, stage: str, activity: str | None = None) -> set[str]:
        """Return lowercase set of all acceptable stage_name aliases for download validation."""
        aliases: set[str] = set()
        cleaned, _, _ = _parse_stage_query(stage)
        mapped = self._lookup_mapped_ids(stage, activity=activity)
        for sid in mapped:
            aliases.add(sid.lower())
            aliases.add(strip_rerun_suffix(sid).lower())
            aliases.add(canonical_stage_id(sid).lower())
        for cand in (cleaned, strip_rerun_suffix(cleaned), canonical_stage_id(cleaned)):
            if cand:
                aliases.add(cand.lower())
        return {a for a in aliases if a}

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if self._external_client is not None:
            resp = await self._external_client.get(url, params=params, timeout=20.0)
            resp.raise_for_status()
            return resp.json()

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    def _parse_copilot_entries(
        items: list[dict[str, Any]],
        allowed_aliases: set[str],
        wants_hard: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        matched: list[dict[str, Any]] = []
        filtered_out = 0
        for entry in items:
            if entry.get("available") is False:
                continue
            raw_content = entry.get("content")
            parsed: dict[str, Any] = {}
            if isinstance(raw_content, str) and raw_content.strip():
                try:
                    parsed = json.loads(raw_content)
                except json.JSONDecodeError:
                    parsed = {}
            elif isinstance(raw_content, dict):
                parsed = raw_content

            stage_name = str(parsed.get("stage_name") or "").strip()
            # Client-side guard: verify the copilot actually targets this specific stage
            if allowed_aliases and stage_name:
                sn_lower = stage_name.lower()
                sn_no_rep = strip_rerun_suffix(stage_name).lower()
                sn_canon = canonical_stage_id(stage_name).lower()
                if sn_lower not in allowed_aliases and sn_no_rep not in allowed_aliases and sn_canon not in allowed_aliases:
                    filtered_out += 1
                    continue

            doc = parsed.get("doc") or {}
            opers = [
                str(op.get("name", ""))
                for op in (parsed.get("opers") or [])
                if isinstance(op, dict) and op.get("name")
            ]
            groups = [
                str(gr.get("name", ""))
                for gr in (parsed.get("groups") or [])
                if isinstance(gr, dict) and gr.get("name")
            ]
            details = str(doc.get("details") or "").strip()
            if len(details) > 180:
                details = details[:180] + "..."

            diff_val = parsed.get("difficulty")
            matched.append(
                CopilotSummary(
                    copilot_id=int(entry.get("id", 0)),
                    stage_name=stage_name,
                    title=str(doc.get("title") or f"作业 #{entry.get('id')}"),
                    views=int(entry.get("views") or 0),
                    rating_level=float(entry.get("rating_level") or 0.0),
                    difficulty=_format_difficulty(diff_val),
                    operators=opers,
                    groups=groups,
                    details=details,
                ).to_dict()
            )

        if wants_hard and len(matched) > 1:
            def _hard_rank(item: dict[str, Any]) -> int:
                d = item.get("difficulty")
                if d in ("仅突袭", "普通+突袭"):
                    return 0
                if d is None:
                    return 1
                return 2

            matched.sort(key=_hard_rank)

        return matched, filtered_out

    async def search(
        self,
        stage: str,
        limit: int = 8,
        order_by: str = "views",
        operator: str | None = None,
        activity: str | None = None,
    ) -> dict[str, Any]:
        await self._ensure_prts_levels()
        # Refresh once if stage wasn't found OR if user specified an activity that didn't match cached levels
        mapped_initial = self._lookup_mapped_ids(stage, activity=activity)
        if not mapped_initial:
            await self._ensure_prts_levels(force_refresh=True)
            mapped_initial = self._lookup_mapped_ids(stage, activity=activity)

        _, wants_hard, _ = _parse_stage_query(stage)
        candidates = self.stage_candidates(stage, activity=activity)
        tried: list[dict[str, Any]] = []

        best_keyword = candidates[0] if candidates else stage
        best_total = 0
        best_results: list[dict[str, Any]] = []
        best_filtered_out = 0
        filter_applied = False

        for cand in candidates or [stage]:
            # Strict per-candidate alias set so unrelated activities sharing the same code are NEVER mixed in
            cand_aliases = {
                cand.lower(),
                strip_rerun_suffix(cand).lower(),
                canonical_stage_id(cand).lower(),
            }
            params: dict[str, Any] = {
                "page": 1,
                "limit": max(1, min(25, int(limit))),
                "desc": "true",
                "orderBy": order_by,
                "levelKeyword": cand,
            }
            if operator:
                params["operator"] = operator

            payload = await self._get_json("/copilot/query", params=params)
            data = payload.get("data") or {}
            items = data.get("data") or []
            total = int(data.get("total") or 0)
            matched, filtered_out = self._parse_copilot_entries(items, cand_aliases, wants_hard=wants_hard)
            tried.append({"levelKeyword": cand, "upstream_total": total, "matched": len(matched)})

            # Recognize valid filtered response (including genuine total == 0 on a newly opened stage)
            looks_filtered = (total < 5000 and len(matched) > 0) or (len(matched) > 0 and filtered_out == 0)
            if looks_filtered:
                best_keyword = cand
                best_total = total
                best_results = matched
                best_filtered_out = filtered_out
                filter_applied = True
                break

            if total == 0 and filtered_out == 0 and not filter_applied:
                best_keyword = cand
                best_total = 0
                best_results = []
                best_filtered_out = 0
                filter_applied = True
            elif not best_results and matched:
                best_keyword = cand
                best_total = total
                best_results = matched
                best_filtered_out = filtered_out
                filter_applied = True
            elif not filter_applied:
                best_keyword = cand
                best_total = total
                best_filtered_out = filtered_out

        out: dict[str, Any] = {
            "query_stage": stage,
            "resolved_stage_id": best_keyword,
            "filter_applied": filter_applied,
            "total": best_total if filter_applied else 0,
            "results": best_results,
            "tried_keywords": tried,
        }
        primary_meta = self._level_meta.get(canonical_stage_id(best_keyword).lower())
        if primary_meta:
            if primary_meta.get("cat_two"):
                out["resolved_activity"] = primary_meta["cat_two"]
            if primary_meta.get("name"):
                out["resolved_stage_title"] = primary_meta["name"]

        # Surface any other activities sharing the same display code (e.g. DS-1 -> 星星不愿入睡 vs 逐影集趣)
        distinct_bases = self._distinct_mapped_bases(mapped_initial)
        primary_base_low = canonical_stage_id(best_keyword).lower()
        others: list[dict[str, str]] = []
        for b in distinct_bases:
            if b.lower() == primary_base_low:
                continue
            m = self._level_meta.get(b.lower()) or {}
            others.append(
                {
                    "stage_id": b,
                    "activity": m.get("cat_two", ""),
                    "title": m.get("name", ""),
                }
            )
            if len(others) >= 6:
                break
        if others:
            out["other_matching_stages"] = others
            out["disambiguation_note"] = (
                f"代号 '{stage}' 存在多个同名活动关卡，已优先匹配最新/当前活动 '{out.get('resolved_activity', best_keyword)}' ({best_keyword})；"
                "如需其他活动请传 activity 参数或直接传对应 stage_id。"
            )

        if wants_hard:
            out["mode_hint"] = "突袭（已优先排序支持突袭的作业，请留意 difficulty 字段）"
        if best_filtered_out > 0:
            out["filtered_out_unrelated"] = best_filtered_out
        if not filter_applied:
            out["warning"] = (
                f"PRTS 上游未匹配到关卡 '{stage}'（已尝试 {candidates}，上游返回 total={best_total}），"
                "已自动过滤不相关作业以免误导。请核对关卡代号或直接传入 PRTS stage_id（如 act56side_01）。"
            )
        return out

    async def download(
        self,
        copilot_id: int,
        expected_stage: str | None = None,
        activity: str | None = None,
    ) -> dict[str, Any]:
        if expected_stage:
            await self._ensure_prts_levels()
            if not self._lookup_mapped_ids(expected_stage, activity=activity):
                await self._ensure_prts_levels(force_refresh=True)

        payload = await self._get_json(f"/copilot/get/{int(copilot_id)}")
        status_code = payload.get("status_code")
        if status_code is not None and int(status_code) != 200:
            raise RuntimeError(f"PRTS API returned status_code={status_code} for copilot #{copilot_id}")

        data = payload.get("data") or {}
        raw_content = data.get("content")
        if isinstance(raw_content, dict):
            parsed = raw_content
            json_text = json.dumps(raw_content, ensure_ascii=False, indent=2)
        elif isinstance(raw_content, str) and raw_content.strip():
            parsed = json.loads(raw_content)
            json_text = json.dumps(parsed, ensure_ascii=False, indent=2)
        else:
            raise ValueError(f"Copilot #{copilot_id} has empty content.")

        stage_name = str(parsed.get("stage_name") or "").strip()
        actions = parsed.get("actions") or []
        if not actions:
            raise ValueError(f"Copilot #{copilot_id} contains no battle actions.")

        if expected_stage:
            allowed = self.stage_aliases(expected_stage, activity=activity)
            sn_lower = stage_name.lower()
            sn_no_rep = strip_rerun_suffix(stage_name).lower()
            sn_canon = canonical_stage_id(stage_name).lower()
            if stage_name and sn_lower not in allowed and sn_no_rep not in allowed and sn_canon not in allowed:
                raise ValueError(
                    f"Copilot #{copilot_id} stage mismatch: expected one of {sorted(allowed)}, got '{stage_name}'."
                )

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.cache_dir / f"copilot_{int(copilot_id)}.json"
        out_path.write_text(json_text, encoding="utf-8")

        doc = parsed.get("doc") or {}
        opers = [
            {
                "name": op.get("name"),
                "skill": op.get("skill"),
                "skill_usage": op.get("skill_usage"),
            }
            for op in (parsed.get("opers") or [])
            if isinstance(op, dict)
        ]

        out_dl: dict[str, Any] = {
            "copilot_id": int(copilot_id),
            "file_path": str(out_path.resolve()),
            "stage_name": stage_name,
            "title": doc.get("title") or f"作业 #{copilot_id}",
            "details": str(doc.get("details") or "")[:300],
            "operators": opers,
            "action_count": len(actions),
        }
        diff_label = _format_difficulty(parsed.get("difficulty"))
        if diff_label is not None:
            out_dl["difficulty"] = diff_label
        return out_dl
