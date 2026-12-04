from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from mochipaw.core.task_manager import TaskManager, TaskRecord
from mochipaw.core.types import SessionContext
from mochipaw.games.arknights.gamedata import ArknightsGameData
from mochipaw.games.arknights.maacore import MaaCoreEngine, MaaEvent
from mochipaw.games.emulator.adb import ADBController
from mochipaw.games.emulator.mumu import MuMuController, is_windows_process_running

logger = logging.getLogger(__name__)

# Mock depot inventory emitted during mock_mode scans
_MOCK_DEPOT_ITEMS: dict[str, int] = {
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
}


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def parse_hhmm(time_str: str) -> tuple[int, int]:
    """Parse 'HH:MM' 24-hour string into (hour, minute)."""
    raw = str(time_str or "18:30").strip()
    parts = raw.split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"无效的定时盘点时间格式 '{time_str}'，应为 HH:MM（如 18:30）。")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"定时盘点时间超出范围 '{time_str}'，小时应为 0-23、分钟为 0-59。")
    return hour, minute


def infer_maa_client_type(arknights_package: str) -> str:
    pkg = str(arknights_package or "").strip().lower()
    if "bilibili" in pkg:
        return "Bilibili"
    if "txwy" in pkg or "tw" in pkg:
        return "txwy"
    if "yostar" in pkg:
        if "jp" in pkg:
            return "YoStarJP"
        if "kr" in pkg:
            return "YoStarKR"
        return "YoStarEN"
    return "Official"


def parse_depot_info_event(evt: MaaEvent) -> tuple[dict[str, int] | None, bool]:
    """Extract (items_dict, done_flag) from a MaaCore SubTaskExtraInfo (msg_id=20003) DepotInfo event."""
    if int(evt.msg_id) != 20003:
        return None, False
    details = evt.details if isinstance(evt.details, dict) else {}
    what = str(details.get("what") or "")
    if what != "DepotInfo":
        return None, False

    inner = details.get("details")
    if not isinstance(inner, dict):
        return None, False
    done = bool(inner.get("done", False))
    raw_data = inner.get("data")

    parsed_map: Any = None
    if isinstance(raw_data, dict):
        parsed_map = raw_data
    elif isinstance(raw_data, str) and raw_data.strip():
        try:
            parsed_map = json.loads(raw_data)
        except json.JSONDecodeError:
            logger.warning("Failed to parse MaaCore DepotInfo details.data JSON.")
            return None, done

    if not isinstance(parsed_map, dict):
        return None, done

    items: dict[str, int] = {}
    for k, v in parsed_map.items():
        iid = str(k).strip()
        if not iid:
            continue
        try:
            cnt = int(v)
        except (TypeError, ValueError):
            continue
        if cnt >= 0:
            items[iid] = cnt
    return items, done


def detect_depot_anomalies(
    new_items: dict[str, int],
    previous_items: dict[str, int] | None = None,
) -> list[str]:
    """Detect common MAA Depot OCR glitches (notably truncated long LMD / 4001 digits)."""
    warnings: list[str] = []
    if not new_items:
        warnings.append("本次仓库识别结果为空，请检查游戏是否停留在主界面或仓库识别模板是否最新。")
        return warnings

    prev = previous_items or {}
    lmd_new = new_items.get("4001")
    lmd_prev = prev.get("4001")

    if lmd_new is None:
        warnings.append("本次仓库识别未包含龙门币（4001），如需要精确龙门币缺口估算请口头告知当前龙门币或使用 overrides 补充。")
    else:
        if len(new_items) >= 10 and lmd_new < 5000:
            warnings.append(
                f"检测到龙门币识别值异常偏低（{lmd_new:,}），可能发生了 MAA OCR 超长位数截断，建议核对实际龙门币并通过 overrides 临时修正。"
            )
        elif isinstance(lmd_prev, int) and lmd_prev >= 100000 and lmd_new < int(lmd_prev * 0.2):
            warnings.append(
                f"龙门币识别值较上次大幅骤降（{lmd_prev:,} → {lmd_new:,}），若未刚大额消耗，可能发生了 MAA OCR 位数截断，请核实。"
            )
    return warnings


def parse_external_depot_payload(
    raw: Any,
    gamedata: ArknightsGameData | None = None,
) -> dict[str, int]:
    """Parse external depot JSON from MAA, Penguin Statistics, ArkPlanner, Yituliu, or plain {id_or_name: count}."""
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
        # Format 1: Penguin / ArkPlanner config: {"@type": ..., "items": [{"id": "30012", "have": 100}]}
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

    raise ValueError("无法识别的外部仓库 JSON 结构，支持 {itemId/名称: 数量}、MAA Depot JSON 或企鹅物流导出格式。")


class DepotManager:
    """Manages MaaCore StartUp+Depot automatic inventory scanning, caching, overrides, and external imports."""

    def __init__(
        self,
        *,
        cache_file: str | Path = r"data\depot_cache.json",
        mumu: MuMuController,
        adb: ADBController,
        maacore: MaaCoreEngine,
        arknights_package: str = "com.hypergryph.arknights.bilibili",
        close_emulator_if_launched: bool = True,
        mock_mode: bool = False,
    ) -> None:
        self.cache_file = Path(cache_file)
        self.mumu = mumu
        self.adb = adb
        self.maacore = maacore
        self.arknights_package = arknights_package
        self.close_emulator_if_launched = bool(close_emulator_if_launched)
        self.mock_mode = bool(mock_mode)

    def load_cache(self) -> dict[str, Any]:
        if not self.cache_file.is_file():
            return {
                "has_cache": False,
                "updated_at": "",
                "updated_ts": 0.0,
                "source": "",
                "items": {},
                "overrides": {},
                "warnings": [],
                "scan_duration_seconds": 0.0,
                "last_scheduled_date": "",
            }
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("items", {})
                data.setdefault("overrides", {})
                data.setdefault("warnings", [])
                data.setdefault("last_scheduled_date", "")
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
            "warnings": [],
            "scan_duration_seconds": 0.0,
            "last_scheduled_date": "",
        }

    def save_cache(
        self,
        *,
        items: dict[str, int],
        source: str,
        warnings: list[str] | None = None,
        scan_duration_seconds: float = 0.0,
        preserve_overrides: bool = False,
        last_scheduled_date: str | None = None,
    ) -> dict[str, Any]:
        prev = self.load_cache()
        overrides = dict(prev.get("overrides") or {}) if preserve_overrides else {}
        sched_date = last_scheduled_date if last_scheduled_date is not None else str(prev.get("last_scheduled_date") or "")
        payload = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "updated_ts": time.time(),
            "source": source,
            "item_count": len(items),
            "items": {str(k): int(v) for k, v in items.items() if int(v) >= 0},
            "overrides": overrides,
            "warnings": list(warnings or []),
            "scan_duration_seconds": round(float(scan_duration_seconds), 2),
            "last_scheduled_date": sched_date,
        }
        _atomic_write_json(self.cache_file, payload)
        payload["has_cache"] = bool(payload["items"] or payload["overrides"])
        return payload

    def set_overrides(
        self,
        overrides: dict[str, int],
        *,
        gamedata: ArknightsGameData | None = None,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        """Persist manual user corrections (e.g. fixing truncated LMD count) over scanned depot cache."""
        cache = self.load_cache()
        merged = {} if replace_all else dict(cache.get("overrides") or {})
        applied: dict[str, int] = {}
        for raw_k, raw_v in (overrides or {}).items():
            key = str(raw_k).strip()
            if not key:
                continue
            iid = (gamedata.resolve_item_id(key) if gamedata else None) or key
            cnt = max(0, int(raw_v))
            merged[iid] = cnt
            applied[iid] = cnt

        payload = {
            "updated_at": cache.get("updated_at") or time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "updated_ts": cache.get("updated_ts") or time.time(),
            "source": cache.get("source") or "manual_override",
            "item_count": len(cache.get("items") or {}),
            "items": cache.get("items") or {},
            "overrides": merged,
            "warnings": cache.get("warnings") or [],
            "scan_duration_seconds": cache.get("scan_duration_seconds") or 0.0,
            "last_scheduled_date": cache.get("last_scheduled_date") or "",
        }
        _atomic_write_json(self.cache_file, payload)
        return {
            "applied_overrides": applied,
            "total_overrides": len(merged),
            "cache_file": str(self.cache_file),
        }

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
        prev = self.load_cache().get("items") or {}
        warnings = detect_depot_anomalies(parsed, prev)
        saved = self.save_cache(items=parsed, source=src_label, warnings=warnings, preserve_overrides=False)
        return {
            "imported": True,
            "source": src_label,
            "item_count": len(parsed),
            "lmd": parsed.get("4001"),
            "warnings": warnings,
            "updated_at": saved["updated_at"],
            "cache_file": str(self.cache_file),
        }

    def get_effective_inventory(
        self,
        *,
        temp_overrides: dict[str, int] | None = None,
        gamedata: ArknightsGameData | None = None,
    ) -> tuple[dict[str, int], dict[str, Any]]:
        """Return merged effective inventory dict (scanned items + persistent overrides + one-off temp overrides) and metadata."""
        cache = self.load_cache()
        merged: dict[str, int] = {str(k): int(v) for k, v in (cache.get("items") or {}).items()}
        for k, v in (cache.get("overrides") or {}).items():
            merged[str(k)] = int(v)
        for raw_k, raw_v in (temp_overrides or {}).items():
            key = str(raw_k).strip()
            if not key:
                continue
            iid = (gamedata.resolve_item_id(key) if gamedata else None) or key
            merged[iid] = max(0, int(raw_v))

        age_hours: float | None = None
        if float(cache.get("updated_ts") or 0.0) > 0:
            age_hours = round(max(0.0, time.time() - float(cache["updated_ts"])) / 3600.0, 2)

        meta = {
            "has_cache": bool(cache.get("has_cache")),
            "updated_at": str(cache.get("updated_at") or ""),
            "age_hours": age_hours,
            "source": str(cache.get("source") or ""),
            "item_count": len(merged),
            "persistent_override_count": len(cache.get("overrides") or {}),
            "warnings": list(cache.get("warnings") or []),
            "cache_file": str(self.cache_file),
        }
        return merged, meta

    async def _is_emulator_running(self) -> bool:
        if self.mock_mode:
            info = await self.mumu.get_info()
            return bool(info.get("is_android_started") or info.get("is_process_started"))
        if await self.adb.is_connected():
            return True
        info = await self.mumu.get_info()
        return bool(info.get("is_android_started") or info.get("is_process_started"))

    async def run_full_auto_scan(
        self,
        *,
        record: TaskRecord | None = None,
        cancel_event: asyncio.Event | None = None,
        close_emulator_if_launched: bool | None = None,
        emulator_wait_seconds: int = 90,
        scan_timeout_seconds: float = 480.0,
        scheduled_date: str | None = None,
    ) -> dict[str, Any]:
        """Run end-to-end automated depot scan: start MuMu if closed -> StartUp + Depot via MaaCore -> cache -> restore MuMu."""
        conflict = self.maacore.check_gui_conflict()
        if conflict:
            raise RuntimeError(conflict)

        t0 = time.monotonic()
        should_close = self.close_emulator_if_launched if close_emulator_if_launched is None else bool(close_emulator_if_launched)
        launched_emulator = False

        def _prog(msg: str) -> None:
            if record is not None:
                record.add_progress(msg)
            logger.info("[depot-scan] %s", msg)

        try:
            was_running = await self._is_emulator_running()
            if not was_running:
                _prog("模拟器未运行，正在自动拉起 MuMu 12...")
                await self.mumu.start(package=None)
                launched_emulator = True
                if not self.mock_mode:
                    waited = 0
                    connected = False
                    while waited < emulator_wait_seconds:
                        if cancel_event and cancel_event.is_set():
                            raise asyncio.CancelledError("Depot scan cancelled while waiting for emulator.")
                        ok, _ = await self.adb.connect()
                        if ok and await self.adb.is_connected():
                            connected = True
                            break
                        await asyncio.sleep(3.0)
                        waited += 3
                    if not connected:
                        raise RuntimeError(f"拉起 MuMu 12 后等待 {emulator_wait_seconds}s 仍未能连上 ADB（{self.adb.address}）。")
                    # Wait briefly for Android launcher readiness before StartUp
                    await asyncio.sleep(5.0)
                _prog("MuMu 12 已就绪，ADB 连接正常。")
            else:
                _prog("检测到 MuMu 12 已在运行，直接连接 MaaCore。")

            client_type = infer_maa_client_type(self.arknights_package)
            tasks = [
                (
                    "StartUp",
                    {
                        "enable": True,
                        "client_type": client_type,
                        "start_game_enabled": True,
                    },
                ),
                ("Depot", {"enable": True}),
            ]

            captured_items: dict[str, int] = {}
            depot_done = False

            async def _on_event(evt: MaaEvent) -> None:
                nonlocal captured_items, depot_done
                if evt.msg_id in (10001, 10002, 10000, 20000, 10004, 3):
                    _prog(f"{evt.name}: {evt.raw[:120]}")
                parsed_items, is_done = parse_depot_info_event(evt)
                if parsed_items is not None:
                    captured_items = parsed_items
                    if is_done:
                        depot_done = True
                        _prog(f"收到完整 DepotInfo 回调：共识别 {len(parsed_items)} 种物品。")

            _prog(f"开始执行 MaaCore 任务链：StartUp ({client_type}) → Depot...")
            summary = await self.maacore.run_tasks(
                tasks,
                on_event=_on_event,
                cancel_event=cancel_event,
                timeout_seconds=scan_timeout_seconds,
            )

            if self.mock_mode and not captured_items and summary.ok and not summary.stopped:
                captured_items = dict(_MOCK_DEPOT_ITEMS)
                depot_done = True

            duration = time.monotonic() - t0
            if summary.stopped:
                return {
                    "ok": False,
                    "stopped": True,
                    "item_count": len(captured_items),
                    "duration_seconds": round(duration, 2),
                    "launched_emulator": launched_emulator,
                }
            if not summary.ok and not captured_items:
                err_txt = "; ".join(summary.errors[:3]) or "MaaCore 仓库识别失败且未返回 DepotInfo 数据"
                raise RuntimeError(err_txt)

            prev_items = self.load_cache().get("items") or {}
            warnings = detect_depot_anomalies(captured_items, prev_items)
            if not depot_done and captured_items:
                warnings.append("MaaCore 未触发 done=true 终态回调，当前已保存最近一次完整中间快照。")

            saved = self.save_cache(
                items=captured_items,
                source="maacore_depot_scheduled" if scheduled_date else "maacore_depot",
                warnings=warnings,
                scan_duration_seconds=duration,
                preserve_overrides=False,
                last_scheduled_date=scheduled_date,
            )
            return {
                "ok": True,
                "stopped": False,
                "depot_done": depot_done,
                "item_count": len(captured_items),
                "lmd": captured_items.get("4001"),
                "warnings": warnings,
                "updated_at": saved["updated_at"],
                "cache_file": str(self.cache_file),
                "duration_seconds": round(duration, 2),
                "launched_emulator": launched_emulator,
                "maa_errors": list(summary.errors[:3]),
            }
        finally:
            if launched_emulator and should_close:
                try:
                    _prog("仓库盘点结束，正在恢复关闭此前自动拉起的 MuMu 12...")
                    await self.mumu.stop()
                except Exception as exc:
                    logger.warning("Failed to close auto-launched MuMu after depot scan: %s", exc)


class NightlyDepotScheduler:
    """Daily background scheduler that triggers automatic MaaCore StartUp+Depot scan (default 18:30)."""

    def __init__(
        self,
        *,
        depot: DepotManager,
        task_manager: TaskManager,
        scan_time: str = "18:30",
        window_minutes: int = 150,
        poll_interval_seconds: float = 30.0,
        busy_retry_seconds: float = 180.0,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self.depot = depot
        self.tasks = task_manager
        self.scan_time = scan_time
        self.hour, self.minute = parse_hhmm(scan_time)
        self.window_minutes = max(10, int(window_minutes))
        self.poll_interval_seconds = max(1.0, float(poll_interval_seconds))
        self.busy_retry_seconds = max(5.0, float(busy_retry_seconds))
        self._now = now_provider or datetime.now
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_attempt_date: str = ""

    def is_due(self, now: datetime) -> bool:
        today = now.strftime("%Y-%m-%d")
        cache = self.depot.load_cache()
        if str(cache.get("last_scheduled_date") or "") == today:
            return False
        if self._last_attempt_date == today:
            return False
        target_min = self.hour * 60 + self.minute
        cur_min = now.hour * 60 + now.minute
        return target_min <= cur_min < (target_min + self.window_minutes)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="arknights:depot_scheduler")
        logger.info("Started nightly Arknights Depot scheduler (daily at %02d:%02d).", self.hour, self.minute)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None

    async def trigger_once_if_ready(self) -> TaskRecord | None:
        now = self._now()
        if not self.is_due(now):
            return None

        # Avoid colliding with active background task or desktop MAA.exe (e.g. 18:00 daily still running)
        if self.tasks.active_task() is not None:
            logger.info("Nightly depot scan deferred: another background task is active.")
            return None
        if not self.depot.mock_mode and is_windows_process_running("MAA.exe"):
            logger.info("Nightly depot scan deferred: desktop MAA.exe is still running.")
            return None

        today = now.strftime("%Y-%m-%d")
        self._last_attempt_date = today
        ctx = SessionContext(session_id="scheduler:depot")

        async def _runner(record: TaskRecord, cancel_event: asyncio.Event) -> str:
            record.metadata["skip_reverse_wakeup"] = True
            record.metadata["scheduled_depot_date"] = today
            res = await self.depot.run_full_auto_scan(
                record=record,
                cancel_event=cancel_event,
                scheduled_date=today,
            )
            record.metadata["depot_item_count"] = res.get("item_count", 0)
            record.metadata["depot_warnings"] = res.get("warnings") or []
            if res.get("ok"):
                return f"定时仓库盘点完成：识别 {res['item_count']} 种物品（耗时 {res['duration_seconds']:.1f}s）。"
            return "定时仓库盘点已中止。"

        return self.tasks.start_background_task(
            name=f"定时仓库盘点 ({self.scan_time})",
            runner=_runner,
            ctx=ctx,
            exclusive=True,
            on_cancel_hook=self.depot.maacore.stop_now,
        )

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            sleep_for = self.poll_interval_seconds
            try:
                now = self._now()
                if self.is_due(now):
                    rec = await self.trigger_once_if_ready()
                    if rec is None:
                        # Busy (MAA.exe or task active) -> retry later within the window
                        sleep_for = self.busy_retry_seconds
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Nightly depot scheduler tick error: %s", exc)
                sleep_for = self.busy_retry_seconds

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_for)
            except asyncio.TimeoutError:
                pass
