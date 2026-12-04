from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from mochipaw.games.arknights.gamedata import ArknightsGameData

logger = logging.getLogger(__name__)


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def parse_external_depot_payload(
    raw: Any,
    gamedata: ArknightsGameData | None = None,
) -> dict[str, int]:
    """Parse external depot JSON from Skland, Penguin Statistics, ArkPlanner, MAA, or plain {id_or_name: count}."""
    if isinstance(raw, str):
        raw = json.loads(raw)

    result: dict[str, int] = {}

    def _put(raw_key: Any, raw_val: Any) -> None:
        k = str(raw_key or "").strip()
        if not k:
            return
        try:
            cnt = int(raw_val)
        except (TypeError, ValueError):
            return
        if cnt < 0:
            return
        iid = k
        if gamedata is not None:
            resolved = gamedata.resolve_item_id(k)
            if resolved:
                iid = resolved
        result[iid] = cnt

    if isinstance(raw, dict):
        # Format 1: Penguin / ArkPlanner / Skland list: {"items": [{"id": "30012", "have"|"count": 100}]}
        if isinstance(raw.get("items"), list):
            for entry in raw["items"]:
                if isinstance(entry, dict):
                    val = entry.get("have") if "have" in entry else entry.get("count", entry.get("quantity"))
                    _put(entry.get("id") or entry.get("itemId") or entry.get("name"), val)
            return result
        # Format 2: Nested dict {"items": {"30012": 100}} or {"data": ...}
        if isinstance(raw.get("items"), dict):
            for k, v in raw["items"].items():
                _put(k, v)
            return result
        if "data" in raw:
            sub = raw["data"]
            if isinstance(sub, str) and sub.strip().startswith("{"):
                return parse_external_depot_payload(json.loads(sub), gamedata=gamedata)
            if isinstance(sub, (dict, list)):
                return parse_external_depot_payload(sub, gamedata=gamedata)
        # Format 3: Plain {"30012": 120, "固源岩": 50}
        for k, v in raw.items():
            if isinstance(v, (int, float)) or (isinstance(v, str) and v.strip().isdigit()):
                _put(k, v)
        return result

    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                val = entry.get("have") if "have" in entry else entry.get("count", entry.get("quantity"))
                _put(entry.get("id") or entry.get("itemId") or entry.get("name"), val)
        return result

    raise ValueError("无法识别的外部仓库 JSON 结构，支持 {itemId/名称: 数量}、森空岛导出或企鹅物流导出格式。")


class DepotCacheStore:
    """Lightweight local depot cache supporting Skland real-time snapshots, overrides, and external JSON import."""

    def __init__(self, cache_file: str | Path = r"data\depot_cache.json") -> None:
        self.cache_file = Path(cache_file)

    def load_cache(self) -> dict[str, Any]:
        if not self.cache_file.is_file():
            return {
                "has_cache": False,
                "updated_at": "",
                "updated_ts": 0.0,
                "source": "",
                "items": {},
                "overrides": {},
            }
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("items", {})
                data.setdefault("overrides", {})
                data["has_cache"] = bool(data.get("items") or data.get("overrides"))
                return data
        except Exception as exc:
            logger.warning("Failed to read depot cache %s: %s", self.cache_file, exc)
        return {
            "has_cache": False,
            "updated_at": "",
            "updated_ts": 0.0,
            "source": "",
            "items": {},
            "overrides": {},
        }

    def save_cache(
        self,
        *,
        items: dict[str, int],
        source: str,
        preserve_overrides: bool = False,
    ) -> dict[str, Any]:
        prev = self.load_cache()
        overrides = dict(prev.get("overrides") or {}) if preserve_overrides else {}
        payload = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "updated_ts": time.time(),
            "source": source,
            "item_count": len(items),
            "items": {str(k): int(v) for k, v in items.items() if int(v) >= 0},
            "overrides": overrides,
        }
        _atomic_write_json(self.cache_file, payload)
        payload["has_cache"] = bool(payload["items"] or payload["overrides"])
        return payload

    def import_external_json(
        self,
        source_path_or_data: str | Path | dict[str, Any] | list[Any],
        *,
        gamedata: ArknightsGameData | None = None,
    ) -> dict[str, Any]:
        """Import depot inventory from an external JSON file (e.g. QQ-sent JSON) or object."""
        if isinstance(source_path_or_data, Path) or (
            isinstance(source_path_or_data, str) and not source_path_or_data.strip().startswith(("{", "["))
        ):
            p = Path(source_path_or_data)
            if not p.is_file():
                raise FileNotFoundError(f"未找到仓库 JSON 文件：{p}")
            raw_obj = json.loads(p.read_text(encoding="utf-8-sig"))
            src_label = f"import_file:{p.name}"
        else:
            raw_obj = source_path_or_data
            src_label = "import_json"

        parsed = parse_external_depot_payload(raw_obj, gamedata=gamedata)
        if not parsed:
            raise ValueError("导入的仓库 JSON 中未解析到任何有效物品数量。")
        saved = self.save_cache(items=parsed, source=src_label, preserve_overrides=False)
        return {
            "imported": True,
            "source": src_label,
            "item_count": len(parsed),
            "lmd": parsed.get("4001"),
            "updated_at": saved["updated_at"],
            "cache_file": str(self.cache_file),
        }

    def merge_overrides(
        self,
        base_items: dict[str, int],
        *,
        temp_overrides: dict[str, int] | None = None,
        gamedata: ArknightsGameData | None = None,
    ) -> dict[str, int]:
        merged = {str(k): int(v) for k, v in (base_items or {}).items() if int(v) >= 0}
        for raw_k, raw_v in (temp_overrides or {}).items():
            key = str(raw_k).strip()
            if not key:
                continue
            iid = (gamedata.resolve_item_id(key) if gamedata else None) or key
            merged[iid] = max(0, int(raw_v))
        return merged

    def get_cached_inventory(
        self,
        *,
        temp_overrides: dict[str, int] | None = None,
        gamedata: ArknightsGameData | None = None,
    ) -> tuple[dict[str, int], dict[str, Any]]:
        cache = self.load_cache()
        base = {str(k): int(v) for k, v in (cache.get("items") or {}).items()}
        for k, v in (cache.get("overrides") or {}).items():
            base[str(k)] = int(v)
        merged = self.merge_overrides(base, temp_overrides=temp_overrides, gamedata=gamedata)

        age_hours: float | None = None
        if float(cache.get("updated_ts") or 0.0) > 0:
            age_hours = round(max(0.0, time.time() - float(cache["updated_ts"])) / 3600.0, 2)
        meta = {
            "has_cache": bool(cache.get("has_cache")),
            "updated_at": str(cache.get("updated_at") or ""),
            "age_hours": age_hours,
            "source": str(cache.get("source") or ""),
            "item_count": len(merged),
            "lmd": merged.get("4001"),
            "cache_file": str(self.cache_file),
        }
        return merged, meta
