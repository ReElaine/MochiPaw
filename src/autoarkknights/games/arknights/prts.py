from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Suffixes appended by Arknights stages.json for rerun / permanent side stories
_RERUN_SUFFIX_RE = re.compile(r"(_rep|_perm)$", re.IGNORECASE)


def strip_rerun_suffix(stage_id: str) -> str:
    return _RERUN_SUFFIX_RE.sub("", stage_id.strip())


@dataclass
class CopilotSummary:
    copilot_id: int
    stage_name: str
    title: str
    views: int
    rating_level: float
    operators: list[str]
    groups: list[str]
    details: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.copilot_id,
            "stage_name": self.stage_name,
            "title": self.title,
            "views": self.views,
            "rating_level": self.rating_level,
            "operators": self.operators,
            "groups": self.groups,
            "details": self.details,
        }


class PRTSCopilotClient:
    """Async client for PRTS Copilot repository (prts.maa.plus) with rerun-safe stages.json resolver."""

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
        self._stage_map_cache: dict[str, str] | None = None

    def _load_stage_map(self) -> dict[str, str]:
        """Build a case-insensitive mapping from display stage code (e.g. 'OS-10') to stage_id."""
        if self._stage_map_cache is not None:
            return self._stage_map_cache
        mapping: dict[str, str] = {}
        if self.maa_dir is None:
            self._stage_map_cache = mapping
            return mapping

        candidates = [
            self.maa_dir / "resource" / "stages.json",
            self.maa_dir / "cache" / "resource" / "stages.json",
        ]
        for path in candidates:
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except Exception as exc:
                logger.warning("Failed to parse %s: %s", path, exc)
                continue

            if isinstance(data, dict):
                stages_dict = data.get("stages") if isinstance(data.get("stages"), dict) else data
                for stage_id, info in stages_dict.items():
                    if isinstance(info, dict):
                        code = info.get("code") or info.get("stageCode") or info.get("name")
                        if isinstance(code, str) and code.strip():
                            key = code.strip().upper()
                            sid = str(stage_id)
                            # Prefer base stage_id over _rep/_perm if both exist in stages.json
                            if key not in mapping or _RERUN_SUFFIX_RE.search(mapping[key]):
                                mapping[key] = sid
                        mapping[str(stage_id).upper()] = str(stage_id)
            elif isinstance(data, list):
                for info in data:
                    if isinstance(info, dict):
                        sid = info.get("stageId") or info.get("stage_id") or info.get("id")
                        code = info.get("code") or info.get("stageCode")
                        if sid and code:
                            key = str(code).strip().upper()
                            if key not in mapping or _RERUN_SUFFIX_RE.search(mapping[key]):
                                mapping[key] = str(sid)
            if mapping:
                break

        self._stage_map_cache = mapping
        return mapping

    def resolve_stage_keyword(self, stage: str) -> str:
        """Resolve a user-facing stage code (e.g. 'OS-10') to its canonical PRTS stage_id (stripping _rep/_perm)."""
        cleaned = stage.strip()
        if not cleaned:
            return cleaned
        stage_map = self._load_stage_map()
        resolved = stage_map.get(cleaned.upper(), cleaned)
        return strip_rerun_suffix(resolved)

    def stage_candidates(self, stage: str) -> list[str]:
        """Return ordered candidate levelKeywords (base stage_id first, then raw resolved with _rep, then raw code)."""
        cleaned = stage.strip()
        if not cleaned:
            return []
        stage_map = self._load_stage_map()
        raw_resolved = stage_map.get(cleaned.upper(), cleaned)
        stripped = strip_rerun_suffix(raw_resolved)
        ordered: list[str] = []
        for cand in (stripped, raw_resolved, strip_rerun_suffix(cleaned), cleaned):
            if cand and cand not in ordered:
                ordered.append(cand)
        return ordered

    def stage_aliases(self, stage: str) -> set[str]:
        """Return lowercase set of all acceptable stage_name aliases for validation (with and without _rep/_perm)."""
        return {c.lower() for c in self.stage_candidates(stage)}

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
    def _parse_copilot_entries(items: list[dict[str, Any]], allowed_aliases: set[str]) -> tuple[list[dict[str, Any]], int]:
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
            # Client-side guard: verify the copilot actually targets this stage (or its _rep stripped equivalent)
            if allowed_aliases and stage_name:
                sn_lower = stage_name.lower()
                sn_base = strip_rerun_suffix(stage_name).lower()
                if sn_lower not in allowed_aliases and sn_base not in allowed_aliases:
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

            matched.append(
                CopilotSummary(
                    copilot_id=int(entry.get("id", 0)),
                    stage_name=stage_name,
                    title=str(doc.get("title") or f"作业 #{entry.get('id')}"),
                    views=int(entry.get("views") or 0),
                    rating_level=float(entry.get("rating_level") or 0.0),
                    operators=opers,
                    groups=groups,
                    details=details,
                ).to_dict()
            )
        return matched, filtered_out

    async def search(
        self,
        stage: str,
        limit: int = 8,
        order_by: str = "views",
        operator: str | None = None,
    ) -> dict[str, Any]:
        candidates = self.stage_candidates(stage)
        allowed_aliases = self.stage_aliases(stage)
        tried: list[dict[str, Any]] = []

        best_keyword = candidates[0] if candidates else stage
        best_total = 0
        best_results: list[dict[str, Any]] = []
        best_filtered_out = 0
        filter_applied = False

        for cand in candidates or [stage]:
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
            matched, filtered_out = self._parse_copilot_entries(items, allowed_aliases)
            tried.append({"levelKeyword": cand, "upstream_total": total, "matched": len(matched)})

            # Upstream PRTS silently returns the entire catalog (~45,000+) when levelKeyword is unrecognized.
            looks_filtered = (total < 5000 and len(matched) > 0) or (len(matched) > 0 and filtered_out == 0)
            if looks_filtered:
                best_keyword = cand
                best_total = total
                best_results = matched
                best_filtered_out = filtered_out
                filter_applied = True
                break

            if not best_results and matched:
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
        if best_filtered_out > 0:
            out["filtered_out_unrelated"] = best_filtered_out
        if not filter_applied:
            out["warning"] = (
                f"PRTS 上游未匹配到关卡 '{stage}'（已尝试 {candidates}，上游返回全站热榜 total={best_total}），"
                "已自动过滤不相关作业以免误导。请核对关卡代号或尝试传入原版 stage_id（不带 _rep）。"
            )
        return out

    async def download(self, copilot_id: int, expected_stage: str | None = None) -> dict[str, Any]:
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
            allowed = self.stage_aliases(expected_stage)
            sn_lower = stage_name.lower()
            sn_base = strip_rerun_suffix(stage_name).lower()
            if stage_name and sn_lower not in allowed and sn_base not in allowed:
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

        return {
            "copilot_id": int(copilot_id),
            "file_path": str(out_path.resolve()),
            "stage_name": stage_name,
            "title": doc.get("title") or f"作业 #{copilot_id}",
            "details": str(doc.get("details") or "")[:300],
            "operators": opers,
            "action_count": len(actions),
        }
