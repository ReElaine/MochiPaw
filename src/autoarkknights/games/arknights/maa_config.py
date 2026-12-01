from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from autoarkknights.games.emulator.mumu import is_windows_process_running


class MaaConfigManager:
    """Safe reader and atomic editor for MAA 6.x config/gui.new.json."""

    def __init__(self, maa_dir: str | Path, guard_maa_gui_process: bool = True) -> None:
        self.maa_dir = Path(maa_dir)
        self.config_path = self.maa_dir / "config" / "gui.new.json"
        self.guard_maa_gui_process = guard_maa_gui_process

    def _read_raw(self) -> tuple[dict[str, Any], bool]:
        if not self.config_path.is_file():
            raise FileNotFoundError(f"MAA config file not found: {self.config_path}")
        raw_bytes = self.config_path.read_bytes()
        has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
        text = raw_bytes.decode("utf-8-sig")
        data = json.loads(text)
        return data, has_bom

    def get_summary(self, profile: str | None = None) -> dict[str, Any]:
        data, _ = self._read_raw()
        current_profile = profile or data.get("Current") or "Default"
        configs = data.get("Configurations") or {}
        if current_profile not in configs:
            raise KeyError(f"Profile '{current_profile}' not found. Available: {list(configs.keys())}")

        prof = configs[current_profile]
        task_queue = prof.get("TaskQueue") or []
        tasks_summary: list[dict[str, Any]] = []
        for idx, item in enumerate(task_queue):
            t_type = item.get("TaskType", "Unknown")
            entry: dict[str, Any] = {
                "index": idx,
                "task_type": t_type,
                "name": item.get("Name", ""),
                "enabled": bool(item.get("IsEnable", False)),
            }
            if t_type == "Fight":
                entry["stage_plan"] = item.get("StagePlan", [])
                entry["use_expiring_medicine"] = item.get("UseExpiringMedicine")
            elif t_type == "Roguelike":
                entry["theme"] = item.get("Theme")
                entry["mode"] = item.get("Mode")
                entry["squad"] = item.get("Squad")
                entry["roles"] = item.get("Roles")
                entry["start_count"] = item.get("StartCount")
                entry["starting_opers"] = [op.get("Name") for op in (item.get("StartingOpers") or []) if isinstance(op, dict)]
            elif t_type == "Recruit":
                entry["max_times"] = item.get("MaxTimes")
                entry["refresh_level3"] = item.get("RefreshLevel3")
            elif t_type == "Infrast":
                entry["mode"] = item.get("Mode")
                entry["dorm_threshold"] = item.get("DormThreshold")
            elif t_type == "Mall":
                entry["shopping"] = item.get("Shopping")
                entry["visit_friends"] = item.get("VisitFriends")
                entry["credit_fight"] = item.get("CreditFight")
            tasks_summary.append(entry)

        gui = prof.get("Gui") or {}
        connect = gui.get("ConnectSettings") or {}
        startup = gui.get("StartUpSettings") or {}
        timers_raw = (data.get("Timers") or {}).get("List") or []
        enabled_timers = [
            f"{t.get('Hour', 0):02d}:{t.get('Minute', 0):02d} ({t.get('Config', 'Default')})"
            for t in timers_raw
            if t.get("IsEnabled")
        ]

        return {
            "config_path": str(self.config_path),
            "current_profile": current_profile,
            "available_profiles": list(configs.keys()),
            "enabled_count": sum(1 for t in tasks_summary if t["enabled"]),
            "total_tasks": len(tasks_summary),
            "tasks": tasks_summary,
            "connect": {
                "preset": connect.get("Config"),
                "address": connect.get("Address"),
                "adb_path": connect.get("AdbPath"),
                "touch_mode": connect.get("TouchMode"),
                "auto_detect": connect.get("AutoDetect"),
            },
            "startup": {
                "run_directly": startup.get("RunDirectly"),
                "start_emulator": startup.get("StartEmulator"),
                "emulator_wait_seconds": startup.get("EmulatorWaitSeconds"),
            },
            "post_actions": gui.get("PostActions"),
            "enabled_maa_timers": enabled_timers,
        }

    def set_task_switches(
        self,
        by_type: dict[str, bool] | None = None,
        by_index: dict[int, bool] | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Atomically update IsEnable switches in gui.new.json with timestamped backup and read-back verification."""
        if self.guard_maa_gui_process and is_windows_process_running("MAA.exe"):
            raise RuntimeError("MAA.exe 桌面程序正在运行，修改 gui.new.json 可能被覆盖，请等待其退出后再修改。")

        by_type = by_type or {}
        by_index = {int(k): bool(v) for k, v in (by_index or {}).items()}
        if not by_type and not by_index:
            raise ValueError("请至少提供一个需要修改的 task_type 或 task index。")

        data, has_bom = self._read_raw()
        target_profile = profile or data.get("Current") or "Default"
        configs = data.get("Configurations") or {}
        if target_profile not in configs:
            raise KeyError(f"Profile '{target_profile}' not found.")

        queue = configs[target_profile].get("TaskQueue")
        if not isinstance(queue, list):
            raise ValueError(f"Profile '{target_profile}' does not contain a valid TaskQueue list.")

        changes: list[dict[str, Any]] = []
        matched_types: set[str] = set()

        for idx, item in enumerate(queue):
            t_type = item.get("TaskType", "")
            old_val = bool(item.get("IsEnable", False))
            new_val: bool | None = None
            if idx in by_index:
                new_val = by_index[idx]
            elif t_type in by_type:
                new_val = bool(by_type[t_type])
                matched_types.add(t_type)

            if new_val is not None:
                item["IsEnable"] = new_val
                changes.append(
                    {
                        "index": idx,
                        "task_type": t_type,
                        "old": old_val,
                        "new": new_val,
                    }
                )

        unknown_types = set(by_type.keys()) - matched_types
        if unknown_types:
            raise ValueError(f"未在 TaskQueue 中找到任务类型: {sorted(unknown_types)}")

        ts = time.strftime("%Y%m%d-%H%M%S")
        backup_path = self.config_path.with_name(f"{self.config_path.name}.autoark-{ts}.bak")
        tmp_path = self.config_path.with_name(f"{self.config_path.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp")

        serialized = json.dumps(data, ensure_ascii=False, indent=2)
        encoded = serialized.encode("utf-8-sig" if has_bom else "utf-8")

        # Validate serialized JSON before touching target
        json.loads(serialized)
        backup_path.write_bytes(self.config_path.read_bytes())
        try:
            tmp_path.write_bytes(encoded)
            os.replace(tmp_path, self.config_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        # Read-back verification
        verified = self.get_summary(profile=target_profile)
        return {
            "profile": target_profile,
            "backup_path": str(backup_path),
            "changes": changes,
            "enabled_count": verified["enabled_count"],
            "enabled_tasks": [t["task_type"] for t in verified["tasks"] if t["enabled"]],
            "disabled_tasks": [t["task_type"] for t in verified["tasks"] if not t["enabled"]],
        }

    def build_maacore_tasks(
        self,
        include_types: list[str] | None = None,
        exclude_types: list[str] | None = None,
        profile: str | None = None,
        client_type: str = "Bilibili",
    ) -> list[tuple[str, dict[str, Any]]]:
        """Convert enabled TaskQueue entries from gui.new.json into MaaCore AsstAppendTask calls."""
        data, _ = self._read_raw()
        target_profile = profile or data.get("Current") or "Default"
        prof = (data.get("Configurations") or {}).get(target_profile)
        if not prof:
            raise KeyError(f"Profile '{target_profile}' not found.")

        include_set = set(include_types) if include_types else None
        exclude_set = set(exclude_types) if exclude_types else set()

        result: list[tuple[str, dict[str, Any]]] = []
        for item in prof.get("TaskQueue") or []:
            t_type = item.get("TaskType", "")
            enabled = bool(item.get("IsEnable", False))
            if include_set is not None:
                if t_type not in include_set:
                    continue
            else:
                if not enabled:
                    continue
            if t_type in exclude_set:
                continue

            if t_type == "StartUp":
                result.append(("StartUp", {"enable": True, "client_type": client_type, "start_game_enabled": True}))
            elif t_type == "Recruit":
                levels = [
                    lv
                    for lv, key in (
                        (3, "Level3Choose"),
                        (4, "Level4Choose"),
                        (5, "Level5Choose"),
                        (6, "Level6Choose"),
                    )
                    if item.get(key, lv in (3, 4, 5))
                ]
                result.append(
                    (
                        "Recruit",
                        {
                            "enable": True,
                            "refresh": bool(item.get("RefreshLevel3", True)),
                            "select": [4, 5, 6] if 4 in levels else levels,
                            "confirm": levels or [3, 4],
                            "times": int(item.get("MaxTimes", 4) or 4),
                            "set_time": True,
                            "expedite": False,
                        },
                    )
                )
            elif t_type == "Infrast":
                mode_val = 10000 if str(item.get("Mode", "Normal")).lower() == "custom" else 0
                result.append(
                    (
                        "Infrast",
                        {
                            "enable": True,
                            "mode": mode_val,
                            "facility": ["Mfg", "Trade", "Power", "Control", "Reception", "Office", "Dorm"],
                            "drones": "_NotUse",
                            "threshold": float(item.get("DormThreshold", 30) or 30) / 100.0,
                            "replenish": True,
                        },
                    )
                )
            elif t_type == "Fight":
                stages = item.get("StagePlan") or []
                stage = stages[0] if isinstance(stages, list) and stages else ""
                result.append(
                    (
                        "Fight",
                        {
                            "enable": True,
                            "stage": stage,
                            "expiring_medicine": 999 if item.get("UseExpiringMedicine") else 0,
                        },
                    )
                )
            elif t_type == "Mall":
                result.append(
                    (
                        "Mall",
                        {
                            "enable": True,
                            "shopping": bool(item.get("Shopping", True)),
                            "force_shopping_if_credit_full": True,
                        },
                    )
                )
            elif t_type == "Award":
                result.append(("Award", {"enable": True}))
            elif t_type == "Roguelike":
                result.append(
                    (
                        "Roguelike",
                        {
                            "enable": True,
                            "theme": item.get("Theme") or "JieGarden",
                            "mode": 0,
                            "starts_count": int(item.get("StartCount", 1) or 1),
                            "investment_enabled": bool(item.get("Investment", True)),
                            "squad": item.get("Squad") or "指挥分队",
                            "roles": item.get("Roles") or "稳扎稳打",
                        },
                    )
                )
        return result
