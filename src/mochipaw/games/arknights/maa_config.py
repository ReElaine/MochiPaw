from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from mochipaw.games.emulator.mumu import is_windows_process_running

# MAA OperatorRole enum names accepted by OperProgress plans (MaaWpfGui OperProgressTask.Plan.Role)
OPER_PROGRESS_ROLES: tuple[str, ...] = (
    "Pioneer",
    "Warrior",
    "Tank",
    "Sniper",
    "Caster",
    "Medic",
    "Support",
    "Special",
)
_ROLE_LOOKUP = {r.lower(): r for r in OPER_PROGRESS_ROLES}


def normalize_oper_role(raw: Any) -> str | None:
    """Normalize a role string (e.g. 'CASTER', 'caster', 'Caster') to MAA OperatorRole enum name."""
    s = str(raw or "").strip().lower()
    if not s:
        return None
    if s not in _ROLE_LOOKUP:
        raise ValueError(f"未知的干员职业 role: {raw}（可选 {', '.join(OPER_PROGRESS_ROLES)}）。")
    return _ROLE_LOOKUP[s]


def summarize_oper_progress_plans(plans: list[Any]) -> list[dict[str, Any]]:
    """Compact, ordered summary of MAA OperProgress Plans (0 elite/skill_level = 不设目标)."""
    out: list[dict[str, Any]] = []
    for idx, pl in enumerate(plans or [], start=1):
        if not isinstance(pl, dict):
            continue
        entry: dict[str, Any] = {
            "order": idx,
            "name": str(pl.get("Name") or ""),
            "role": str(pl.get("Role") or ""),
        }
        elite = int(pl.get("Elite") or 0)
        skill_level = int(pl.get("SkillLevel") or 0)
        if elite > 0:
            entry["elite"] = elite
        if skill_level > 0:
            entry["skill_level"] = skill_level
        mastery = [int(x or 0) for x in (pl.get("SkillMastery") or [0, 0, 0])][:3]
        mastery += [0] * (3 - len(mastery))
        entry["skill_mastery"] = mastery
        out.append(entry)
    return out


def _oper_ref(ref: Any) -> tuple[str, str | None]:
    """Parse a plan reference: 'name' | {'name': ..., 'role': ...}."""
    if isinstance(ref, dict):
        name = str(ref.get("name") or "").strip()
        role = normalize_oper_role(ref.get("role"))
    else:
        name = str(ref or "").strip()
        role = None
    if not name:
        raise ValueError("干员名称不能为空。")
    return name, role


def _match_plan_indices(plans: list[dict[str, Any]], name: str, role: str | None) -> list[int]:
    return [
        i
        for i, pl in enumerate(plans)
        if str(pl.get("Name") or "") == name and (role is None or str(pl.get("Role") or "") == role)
    ]


def _validate_plan_targets(name: str, elite: int, skill_level: int, mastery: list[int]) -> None:
    """Mirror MaaCore OperProgressTask::check_json constraints (0 means 不设目标)."""
    if elite not in (0, 1, 2):
        raise ValueError(f"{name}: elite 只能为 0（不设目标）、1 或 2。")
    if skill_level != 0 and not (2 <= skill_level <= 7):
        raise ValueError(f"{name}: skill_level 只能为 0（不设目标）或 2~7。")
    if len(mastery) != 3 or any(m < 0 or m > 3 for m in mastery):
        raise ValueError(f"{name}: skill_mastery 必须是长度为 3 的数组，每项 0~3（0 表示该技能不专精）。")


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

    def _ensure_maa_not_running(self) -> None:
        if self.guard_maa_gui_process and is_windows_process_running("MAA.exe"):
            raise RuntimeError("MAA.exe 桌面程序正在运行，修改 gui.new.json 可能被覆盖，请等待其退出后再修改。")

    def _atomic_write(self, data: dict[str, Any], has_bom: bool) -> Path:
        """Validate, back up (timestamped .bak) and atomically replace gui.new.json. Returns backup path."""
        ts = time.strftime("%Y%m%d-%H%M%S")
        backup_path = self.config_path.with_name(f"{self.config_path.name}.mochipaw-{ts}.bak")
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
        return backup_path

    def list_backups(self, limit: int = 10) -> list[dict[str, Any]]:
        """List MochiPaw timestamped `.bak` backups of gui.new.json sorted newest-first."""
        cfg_dir = self.config_path.parent
        if not cfg_dir.is_dir():
            return []
        prefix = f"{self.config_path.name}.mochipaw-"
        entries: list[tuple[float, str, Path]] = []
        for p in cfg_dir.iterdir():
            if not p.is_file():
                continue
            name = p.name
            if not (name.startswith(prefix) and name.endswith(".bak")):
                continue
            try:
                st = p.stat()
                entries.append((st.st_mtime, name, p))
            except OSError:
                continue
        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        out: list[dict[str, Any]] = []
        for mtime, name, p in entries[: max(1, int(limit))]:
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            out.append(
                {
                    "filename": name,
                    "path": str(p),
                    "size_bytes": size,
                    "modified_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)),
                }
            )
        return out

    def restore_backup(
        self,
        backup_name: str | None = None,
        *,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Validate and atomically restore gui.new.json from a MochiPaw `.bak` backup."""
        self._ensure_maa_not_running()
        cfg_dir = self.config_path.parent.resolve()
        prefix = f"{self.config_path.name}.mochipaw-"

        chosen_path: Path | None = None
        if backup_name and str(backup_name).strip():
            raw_name = str(backup_name).strip()
            if "/" in raw_name or "\\" in raw_name or ".." in raw_name:
                raise ValueError("backup_name 只能是备份文件名，不允许包含路径分隔符。")
            if not (raw_name.startswith(prefix) and raw_name.endswith(".bak")):
                raise ValueError(f"backup_name 必须是 MochiPaw 生成的备份文件（以 {prefix} 开头且以 .bak 结尾）。")
            cand = (cfg_dir / raw_name).resolve()
            if cand.parent != cfg_dir or not cand.is_file():
                raise FileNotFoundError(f"未找到指定备份文件：{raw_name}")
            chosen_path = cand
        else:
            backups = self.list_backups(limit=1)
            if not backups:
                raise FileNotFoundError("未找到任何可供回滚的 MochiPaw 历史备份（.bak）。")
            chosen_path = Path(backups[0]["path"])

        raw_bytes = chosen_path.read_bytes()
        # Validate JSON integrity before touching target
        json.loads(raw_bytes.decode("utf-8-sig"))

        pre_restore_backup = ""
        if self.config_path.is_file():
            ts = time.strftime("%Y%m%d-%H%M%S")
            pre_path = self.config_path.with_name(f"{self.config_path.name}.mochipaw-prerestore-{ts}.bak")
            pre_path.write_bytes(self.config_path.read_bytes())
            pre_restore_backup = str(pre_path)

        tmp_path = self.config_path.with_name(f"{self.config_path.name}.{os.getpid()}.{int(time.time() * 1000)}.tmp")
        try:
            tmp_path.write_bytes(raw_bytes)
            os.replace(tmp_path, self.config_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        verified = self.get_summary(profile=profile)
        return {
            "restored_from": chosen_path.name,
            "restored_path": str(chosen_path),
            "pre_restore_backup": pre_restore_backup,
            "current_profile": verified["current_profile"],
            "enabled_count": verified["enabled_count"],
            "enabled_tasks": [t["task_type"] for t in verified["tasks"] if t["enabled"]],
        }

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
            elif t_type == "OperProgress":
                plans = summarize_oper_progress_plans(item.get("Plans") or [])
                entry["plan_count"] = len(plans)
                entry["plans"] = plans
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
            "recent_backups": [b["filename"] for b in self.list_backups(limit=5)],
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

        backup_path = self._atomic_write(data, has_bom)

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

    def set_fight_stages(
        self,
        stages: list[str],
        *,
        fight_index: int | None = None,
        enable_fight: bool | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Atomically update a Fight task's StagePlan in gui.new.json with backup and read-back verification."""
        if self.guard_maa_gui_process and is_windows_process_running("MAA.exe"):
            raise RuntimeError("MAA.exe 桌面程序正在运行，修改 gui.new.json 可能被覆盖，请等待其退出后再修改。")

        cleaned_stages = [str(s).strip() for s in (stages or []) if str(s).strip()]
        if not cleaned_stages:
            raise ValueError("fight_stages 不能为空，请至少提供一个有效关卡代号（如 1-7、CE-6、DS-8）。")

        data, has_bom = self._read_raw()
        target_profile = profile or data.get("Current") or "Default"
        configs = data.get("Configurations") or {}
        if target_profile not in configs:
            raise KeyError(f"Profile '{target_profile}' not found.")

        queue = configs[target_profile].get("TaskQueue")
        if not isinstance(queue, list):
            raise ValueError(f"Profile '{target_profile}' does not contain a valid TaskQueue list.")

        fight_indices = [idx for idx, item in enumerate(queue) if item.get("TaskType") == "Fight"]
        if not fight_indices:
            raise ValueError(f"Profile '{target_profile}' 的 TaskQueue 中未找到 Fight（理智作战）任务。")

        if fight_index is not None:
            if fight_index not in fight_indices:
                raise ValueError(f"指定索引 {fight_index} 不是 Fight 任务（可用 Fight 索引：{fight_indices}）。")
            chosen_idx = fight_index
        else:
            # Prefer the first currently enabled Fight slot, else the first Fight slot
            enabled_fights = [idx for idx in fight_indices if queue[idx].get("IsEnable")]
            chosen_idx = enabled_fights[0] if enabled_fights else fight_indices[0]

        item = queue[chosen_idx]
        old_plan = list(item.get("StagePlan") or [])
        old_enable = bool(item.get("IsEnable", False))
        item["StagePlan"] = cleaned_stages
        if enable_fight is not None:
            item["IsEnable"] = bool(enable_fight)

        backup_path = self._atomic_write(data, has_bom)

        verified = self.get_summary(profile=target_profile)
        verified_task = verified["tasks"][chosen_idx]
        return {
            "profile": target_profile,
            "backup_path": str(backup_path),
            "fight_index": chosen_idx,
            "old_stage_plan": old_plan,
            "new_stage_plan": verified_task.get("stage_plan", []),
            "old_enabled": old_enable,
            "new_enabled": verified_task.get("enabled"),
        }


    def update_oper_progress(
        self,
        *,
        upserts: list[dict[str, Any]] | None = None,
        removes: list[Any] | None = None,
        order: list[Any] | None = None,
        enable: bool | None = None,
        task_index: int | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Atomically edit the OperProgress (干员养成) task Plans in gui.new.json.

        Operations are applied in this order: removes -> upserts -> order -> enable.
        - upserts: [{name, role?, elite?, skill_level?, skill_mastery?, show_role?, position?, merge?}]
          Existing entries (matched by Name [+ Role]) only get the provided fields changed
          (merge=True keeps the higher of old/new per field); new entries require role.
        - removes: ["name" | {name, role}]
        - order: ["name" | {name, role}] -> listed entries move to the front in this order,
          the rest keep their relative order (MaaCore executes Plans strictly in list order,
          and the first unmet mastery target occupies the training room).
        Semantics follow MAA: Elite/SkillLevel 0 = 不设目标, SkillMastery[i] 0 = 该技能不专精.
        """
        self._ensure_maa_not_running()
        upserts = list(upserts or [])
        removes = list(removes or [])
        order = list(order or [])
        if not upserts and not removes and not order and enable is None:
            raise ValueError("请至少提供 upsert / remove / order / enable 中的一项干员养成修改。")

        data, has_bom = self._read_raw()
        target_profile = profile or data.get("Current") or "Default"
        configs = data.get("Configurations") or {}
        if target_profile not in configs:
            raise KeyError(f"Profile '{target_profile}' not found.")
        queue = configs[target_profile].get("TaskQueue")
        if not isinstance(queue, list):
            raise ValueError(f"Profile '{target_profile}' does not contain a valid TaskQueue list.")

        op_indices = [i for i, it in enumerate(queue) if isinstance(it, dict) and it.get("TaskType") == "OperProgress"]
        if not op_indices:
            raise ValueError(
                f"Profile '{target_profile}' 的 TaskQueue 中未找到「干员养成」（OperProgress）任务，"
                "请先在 MAA 任务列表中添加该任务后再修改培养计划。"
            )
        if task_index is not None:
            if int(task_index) not in op_indices:
                raise ValueError(f"指定索引 {task_index} 不是 OperProgress 任务（可用索引：{op_indices}）。")
            chosen_idx = int(task_index)
        else:
            enabled = [i for i in op_indices if queue[i].get("IsEnable")]
            chosen_idx = enabled[0] if enabled else op_indices[0]

        task = queue[chosen_idx]
        plans_raw = task.get("Plans")
        if plans_raw is None:
            plans_raw = []
        if not isinstance(plans_raw, list):
            raise ValueError("OperProgress 任务的 Plans 字段格式异常（不是列表）。")
        plans: list[dict[str, Any]] = [dict(p) for p in plans_raw if isinstance(p, dict)]
        old_summary = summarize_oper_progress_plans(plans)
        old_enabled = bool(task.get("IsEnable", False))

        changes: list[dict[str, Any]] = []
        not_found: list[str] = []

        def _label(name: str, role: str | None) -> str:
            return f"{name}({role})" if role else name

        def _resolve_one(name: str, role: str | None, *, action: str) -> int | None:
            hits = _match_plan_indices(plans, name, role)
            if len(hits) > 1:
                roles = sorted({str(plans[i].get("Role") or "") for i in hits})
                raise ValueError(f"{action}：干员「{name}」在养成计划中有多个职业条目 {roles}，请同时指定 role。")
            return hits[0] if hits else None

        # 1. Removes
        for ref in removes:
            name, role = _oper_ref(ref)
            hits = _match_plan_indices(plans, name, role)
            if not hits:
                not_found.append(_label(name, role))
                continue
            if len(hits) > 1 and role is None:
                roles = sorted({str(plans[i].get("Role") or "") for i in hits})
                raise ValueError(f"remove：干员「{name}」在养成计划中有多个职业条目 {roles}，请同时指定 role。")
            for i in sorted(hits, reverse=True):
                removed = plans.pop(i)
                changes.append({"action": "removed", "name": removed.get("Name"), "role": removed.get("Role")})

        # 2. Upserts
        for spec in upserts:
            if not isinstance(spec, dict):
                raise ValueError("upsert 每一项必须是对象，如 {\"name\": \"电弧\", \"elite\": 2, \"skill_mastery\": [0, 3, 0]}。")
            name, role = _oper_ref(spec)
            merge = bool(spec.get("merge", False))
            idx = _resolve_one(name, role, action="upsert")

            def _int_field(key: str) -> int | None:
                val = spec.get(key)
                return None if val is None else int(val)

            new_elite = _int_field("elite")
            new_skill = _int_field("skill_level")
            raw_mastery = spec.get("skill_mastery")
            new_mastery: list[int] | None = None
            if raw_mastery is not None:
                if not isinstance(raw_mastery, (list, tuple)) or len(raw_mastery) != 3:
                    raise ValueError(f"{name}: skill_mastery 必须是长度为 3 的数组，如 [0, 3, 0]。")
                new_mastery = [int(x or 0) for x in raw_mastery]

            if idx is None:
                if role is None:
                    raise ValueError(f"新增干员「{name}」需要提供 role（如 Caster / Warrior / Medic）。")
                elite = new_elite or 0
                skill_level = new_skill or 0
                mastery = new_mastery or [0, 0, 0]
                _validate_plan_targets(name, elite, skill_level, mastery)
                if elite == 0 and skill_level == 0 and not any(mastery):
                    raise ValueError(f"新增干员「{name}」至少需要设置 elite / skill_level / skill_mastery 中的一项目标。")
                record = {
                    "Role": role,
                    "Name": name,
                    "Elite": elite,
                    "SkillLevel": skill_level,
                    "SkillMastery": mastery,
                    "ShowRole": bool(spec.get("show_role", False)),
                }
                pos = spec.get("position")
                if pos is not None:
                    insert_at = max(0, min(len(plans), int(pos) - 1))
                    plans.insert(insert_at, record)
                else:
                    plans.append(record)
                changes.append({"action": "added", "name": name, "role": role})
                continue

            cur = plans[idx]
            before = summarize_oper_progress_plans([cur])[0]
            cur_mastery = [int(x or 0) for x in (cur.get("SkillMastery") or [0, 0, 0])][:3]
            cur_mastery += [0] * (3 - len(cur_mastery))
            elite = int(cur.get("Elite") or 0)
            skill_level = int(cur.get("SkillLevel") or 0)
            mastery = list(cur_mastery)
            if new_elite is not None:
                elite = max(elite, new_elite) if merge else new_elite
            if new_skill is not None:
                skill_level = max(skill_level, new_skill) if merge else new_skill
            if new_mastery is not None:
                mastery = [max(a, b) for a, b in zip(cur_mastery, new_mastery)] if merge else new_mastery
            _validate_plan_targets(name, elite, skill_level, mastery)
            cur["Elite"] = elite
            cur["SkillLevel"] = skill_level
            cur["SkillMastery"] = mastery
            if spec.get("show_role") is not None:
                cur["ShowRole"] = bool(spec["show_role"])
            pos = spec.get("position")
            if pos is not None:
                rec = plans.pop(idx)
                plans.insert(max(0, min(len(plans), int(pos) - 1)), rec)
            after = summarize_oper_progress_plans([cur])[0]
            before.pop("order", None)
            after.pop("order", None)
            if before != after or pos is not None:
                changes.append({"action": "updated", "name": name, "role": cur.get("Role"), "before": before, "after": after})

        # 3. Reorder (listed first, the rest keep relative order)
        if order:
            picked: list[dict[str, Any]] = []
            picked_ids: set[int] = set()
            for ref in order:
                name, role = _oper_ref(ref)
                idx = _resolve_one(name, role, action="order")
                if idx is None:
                    not_found.append(_label(name, role))
                    continue
                if id(plans[idx]) in picked_ids:
                    continue
                picked.append(plans[idx])
                picked_ids.add(id(plans[idx]))
            if picked:
                old_names = [str(p.get("Name") or "") for p in plans]
                plans = picked + [p for p in plans if id(p) not in picked_ids]
                if [str(p.get("Name") or "") for p in plans] != old_names:
                    changes.append({"action": "reordered", "front": [str(p.get("Name") or "") for p in picked]})

        # 4. Enable switch
        if enable is not None and bool(enable) != old_enabled:
            task["IsEnable"] = bool(enable)
            changes.append({"action": "enable", "old": old_enabled, "new": bool(enable)})

        if not changes:
            return {
                "profile": target_profile,
                "task_index": chosen_idx,
                "changed": False,
                "not_found": not_found,
                "enabled": old_enabled,
                "plan_count": len(old_summary),
                "plans": old_summary,
            }

        task["Plans"] = plans
        backup_path = self._atomic_write(data, has_bom)

        # Read-back verification against what we intended to write
        verified = self.get_summary(profile=target_profile)
        verified_task = verified["tasks"][chosen_idx]
        expected_summary = summarize_oper_progress_plans(plans)
        if verified_task.get("plans") != expected_summary:
            raise RuntimeError("gui.new.json 回读校验失败：写入后的干员养成计划与预期不一致，请检查备份文件。")

        return {
            "profile": target_profile,
            "task_index": chosen_idx,
            "changed": True,
            "backup_path": str(backup_path),
            "changes": changes,
            "not_found": not_found,
            "enabled": verified_task.get("enabled"),
            "plan_count": len(expected_summary),
            "plans": expected_summary,
        }
