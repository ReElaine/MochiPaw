from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mochipaw.bridge.process_utils import terminate_process_tree, terminate_process_tree_sync
from mochipaw.core.task_manager import TaskRecord
from mochipaw.core.types import ImageAttachment, SessionContext, ToolResult
from mochipaw.games.arknights.maa_config import normalize_oper_role
from mochipaw.games.arknights.maa_logs import parse_gui_progress_line
from mochipaw.games.arknights.maacore import MaaEvent
from mochipaw.games.emulator.mumu import is_windows_process_running
from mochipaw.games.emulator.ocr import compact_ocr_payload, run_windows_ocr
from mochipaw.games.runtime.desktop import emulator_device_lock
from mochipaw.games.runtime.process_runner import ExternalProcessRunner

if TYPE_CHECKING:
    from mochipaw.config import AppConfig
    from mochipaw.core.task_manager import TaskManager
    from mochipaw.games.arknights.gamedata import ArknightsGameData
    from mochipaw.games.arknights.maa_config import MaaConfigManager
    from mochipaw.games.arknights.maa_logs import MaaLogReader
    from mochipaw.games.arknights.maa_updater import MaaUpdater
    from mochipaw.games.arknights.maacore import MaaCoreEngine
    from mochipaw.games.arknights.planner import TrainingPlanStore
    from mochipaw.games.arknights.prts import PRTSCopilotClient
    from mochipaw.games.emulator.adb import ADBController

logger = logging.getLogger(__name__)


class _ArknightsMaaToolsMixin:
    """MAA configuration, logs, updater, PRTS copilot, native MAA.exe daily, and background tasks."""

    config: AppConfig
    tasks: TaskManager
    adb: ADBController
    maacore: MaaCoreEngine
    maa_config: MaaConfigManager
    maa_logs: MaaLogReader
    maa_updater: MaaUpdater
    prts: PRTSCopilotClient
    gamedata: ArknightsGameData
    plan_store: TrainingPlanStore
    _maa_exe_command_override: list[str] | None

    async def _tool_maa_config(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        raw_action = str(args.get("action") or "").strip().lower()
        if not raw_action:
            raw_action = "update" if (args.get("by_type") or args.get("by_index") or args.get("fight_stages") or args.get("oper_progress")) else "get"
        if raw_action == "get":
            return await self._tool_get_config(args, ctx)
        if raw_action == "update":
            return await self._tool_update_tasks(args, ctx)
        if raw_action == "restore":
            try:
                res = self.maa_config.restore_backup(
                    backup_name=args.get("backup_name"),
                    profile=args.get("profile"),
                )
            except Exception as exc:
                return ToolResult(output={"error": f"回滚 MAA 配置备份失败：{exc}"}, is_error=True)
            return ToolResult(output=res)
        return ToolResult(output={"error": f"不支持的 arknights_maa_config action: {raw_action}（可选 get/update/restore）"}, is_error=True)

    async def _tool_maa_update(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        action = str(args.get("action") or "check").strip().lower()
        if action == "check":
            return await self._tool_check_maa_update(args, ctx)
        if action == "update":
            return await self._tool_update_maa(args, ctx)
        return ToolResult(output={"error": f"不支持的 arknights_maa_update action: {action}（可选 check/update）"}, is_error=True)

    async def _tool_arknights_copilot(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        raw_action = str(args.get("action") or "").strip().lower()
        if not raw_action:
            if args.get("stage"):
                raw_action = "search"
            elif args.get("copilot_id") is not None:
                raw_action = "run"
            else:
                return ToolResult(output={"error": "请提供 action（search / download / run）及 stage 或 copilot_id。"}, is_error=True)
        if raw_action == "search":
            if not args.get("stage"):
                return ToolResult(output={"error": "action='search' 必须提供 stage 参数。"}, is_error=True)
            return await self._tool_search_copilot(args, ctx)
        if raw_action == "download":
            if args.get("copilot_id") is None:
                return ToolResult(output={"error": "action='download' 必须提供 copilot_id 参数。"}, is_error=True)
            return await self._tool_download_copilot(args, ctx)
        if raw_action == "run":
            if args.get("copilot_id") is None:
                return ToolResult(output={"error": "action='run' 必须提供 copilot_id 参数。"}, is_error=True)
            return await self._tool_run_copilot(args, ctx)
        return ToolResult(output={"error": f"不支持的 arknights_copilot action: {raw_action}"}, is_error=True)

    async def _tool_task_manage(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        action = str(args.get("action") or "status").strip().lower()
        if action == "status":
            return await self._tool_task_status(args, ctx)
        if action == "stop":
            return await self._tool_task_stop(args, ctx)
        if action == "wait":
            return await self._tool_task_wait(args, ctx)
        return ToolResult(output={"error": f"不支持的 task_manage action: {action}（可选 status/stop/wait）"}, is_error=True)

    async def _tool_get_config(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        summary = self.maa_config.get_summary(profile=args.get("profile"))
        return ToolResult(output=summary)

    async def _tool_update_tasks(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        by_type = args.get("by_type")
        by_index = args.get("by_index")
        fight_stages = args.get("fight_stages")
        fight_index = args.get("fight_index")
        profile = args.get("profile")
        oper_progress = args.get("oper_progress") if isinstance(args.get("oper_progress"), dict) else None

        if not by_type and not by_index and not fight_stages and not oper_progress:
            return ToolResult(
                output={"error": "请至少提供 by_type、by_index、fight_stages 或 oper_progress 中的一项参数。"},
                is_error=True,
            )

        out: dict[str, Any] = {}
        if by_type or by_index:
            sw_res = self.maa_config.set_task_switches(
                by_type=by_type,
                by_index=by_index,
                profile=profile,
            )
            out.update(sw_res)
        if fight_stages:
            st_res = self.maa_config.set_fight_stages(
                stages=[str(s) for s in fight_stages],
                fight_index=int(fight_index) if fight_index is not None else None,
                profile=profile,
            )
            if out:
                out["fight_stage_update"] = st_res
            else:
                out.update(st_res)
        if oper_progress:
            try:
                op_res = await self._apply_oper_progress(oper_progress, profile=profile)
            except (ValueError, KeyError, RuntimeError, FileNotFoundError) as exc:
                if out:
                    out["oper_progress_error"] = str(exc)
                    return ToolResult(output=out, is_error=True)
                return ToolResult(output={"error": str(exc)}, is_error=True)
            if out:
                out["oper_progress_update"] = op_res
            else:
                out.update(op_res)
        return ToolResult(output=out)

    # ---------------- MAA OperProgress (干员养成) helpers (Issue #4) ----------------

    def _resolve_oper_progress_ref(self, raw_name: str, raw_role: Any = None) -> dict[str, Any]:
        """Resolve a user-provided operator name/alias to MAA's (Name, Role, ShowRole) via CN gamedata."""
        name = str(raw_name or "").strip()
        if not name:
            raise ValueError("干员名称不能为空。")
        role = normalize_oper_role(raw_role) if raw_role else None
        op = self.gamedata.get_operator(name) if self.gamedata.operators else None
        if op is None:
            return {"name": name, "role": role, "op": None, "show_role": None}

        def _prof_role(o: dict[str, Any]) -> str | None:
            try:
                return normalize_oper_role(o.get("profession"))
            except ValueError:
                return None

        canonical = str(op.get("name") or name)
        same_name = [o for o in self.gamedata.operators.values() if str(o.get("name") or "") == canonical]
        if role is None:
            role = _prof_role(op)
        else:
            for o in same_name:
                if _prof_role(o) == role:
                    op = o
                    break
        return {"name": canonical, "role": role, "op": op, "show_role": len(same_name) > 1}

    def _check_oper_progress_targets(self, ref: dict[str, Any], elite: int, mastery: list[int]) -> list[str]:
        """Validate targets against gamedata (rarity / skill count). Returns soft warnings; raises on hard errors."""
        op = ref.get("op")
        if op is None:
            return [f"「{ref['name']}」未在国服解包数据中找到，已按原名写入；若 MAA 不认识该名称将导致整个干员养成任务参数校验失败。"]
        rarity = int(op.get("rarity") or 0)
        skill_count = len(op.get("skills") or [])
        if elite >= 1 and rarity <= 2:
            raise ValueError(f"{ref['name']}（{rarity}★）无法精英化。")
        if elite >= 2 and rarity <= 3:
            raise ValueError(f"{ref['name']}（{rarity}★）最高只能精英一。")
        for i, lvl in enumerate(mastery):
            if lvl > 0:
                if rarity <= 3:
                    raise ValueError(f"{ref['name']}（{rarity}★）没有技能专精。")
                if i + 1 > skill_count:
                    raise ValueError(f"{ref['name']} 只有 {skill_count} 个技能，无法设置技能 {i + 1} 的专精目标。")
        return []

    @staticmethod
    def _training_target_to_maa(target: dict[str, Any]) -> tuple[int, int, list[int]]:
        """Map a MochiPaw training target (skillN: 1~7 技能等级 / 8~10 专精) to MAA (Elite, SkillLevel, SkillMastery)."""
        elite = max(0, min(2, int(target.get("elite") or 0)))
        skills = [int(target.get(f"skill{i}") or 0) for i in (1, 2, 3)]
        mastery = [max(0, min(3, s - 7)) for s in skills]
        skill_level = int(target.get("main_skill_lvl") or 0)
        skill_level = max(skill_level, min(7, max(skills)))
        if any(mastery):
            skill_level = 7
        if skill_level < 2:
            skill_level = 0
        return elite, skill_level, mastery

    async def _apply_oper_progress(self, spec: dict[str, Any], *, profile: str | None) -> dict[str, Any]:
        try:
            await self.gamedata.ensure_loaded()
        except Exception as exc:
            logger.warning("GameData unavailable for OperProgress name resolution: %s", exc)

        warnings: list[str] = []
        upserts: list[dict[str, Any]] = []
        order_refs: list[dict[str, Any]] = []

        def _ref_dict(ref: dict[str, Any]) -> dict[str, Any] | str:
            return {"name": ref["name"], "role": ref["role"]} if ref.get("role") else ref["name"]

        for raw in spec.get("upsert") or []:
            if not isinstance(raw, dict):
                raise ValueError("oper_progress.upsert 每一项必须是对象。")
            ref = self._resolve_oper_progress_ref(raw.get("name") or "", raw.get("role"))
            mastery_raw = raw.get("skill_mastery")
            mastery_chk = [int(x or 0) for x in mastery_raw] if isinstance(mastery_raw, (list, tuple)) else [0, 0, 0]
            warnings += self._check_oper_progress_targets(ref, int(raw.get("elite") or 0), mastery_chk[:3])
            item: dict[str, Any] = {"name": ref["name"], "role": ref["role"]}
            for key in ("elite", "skill_level", "skill_mastery", "position", "merge"):
                if raw.get(key) is not None:
                    item[key] = raw[key]
            if ref.get("show_role") is not None:
                item["show_role"] = ref["show_role"]
            upserts.append(item)

        removes = [
            _ref_dict(self._resolve_oper_progress_ref(str(n)))
            for n in (spec.get("remove") or [])
            if str(n or "").strip()
        ]

        synced: list[str] = []
        if bool(spec.get("sync_from_training_plan", False)):
            saved = self.plan_store.list_plans()
            ignored_notes: set[str] = set()
            for row in saved.get("items") or []:
                target = row.get("target") if isinstance(row.get("target"), dict) else {}
                elite, skill_level, mastery = self._training_target_to_maa(target)
                ref = self._resolve_oper_progress_ref(str(row.get("char_id") or row.get("name") or ""))
                if int(target.get("level") or 0) > 0 or target.get("modules"):
                    ignored_notes.add("等级/模组")
                if elite == 0 and skill_level == 0 and not any(mastery):
                    warnings.append(f"「{ref['name']}」在培养清单中没有 MAA 可执行的精英化/技能/专精目标，已跳过。")
                    continue
                try:
                    warnings += self._check_oper_progress_targets(ref, elite, mastery)
                except ValueError as exc:
                    warnings.append(f"跳过：{exc}")
                    continue
                item = {
                    "name": ref["name"],
                    "role": ref["role"],
                    "elite": elite,
                    "skill_level": skill_level,
                    "skill_mastery": mastery,
                    "merge": True,
                }
                if ref.get("show_role") is not None:
                    item["show_role"] = ref["show_role"]
                upserts.append(item)
                order_refs.append(ref)
                synced.append(ref["name"])
            if ignored_notes:
                warnings.append("MAA 干员养成仅支持精英化 / 技能等级 / 技能专精，培养清单中的等级与模组目标已忽略。")

        for n in spec.get("order") or []:
            if str(n or "").strip():
                order_refs.append(self._resolve_oper_progress_ref(str(n)))

        enable = spec.get("enable")
        task_index = spec.get("task_index")
        res = self.maa_config.update_oper_progress(
            upserts=upserts,
            removes=removes,
            order=[_ref_dict(r) for r in order_refs],
            enable=bool(enable) if enable is not None else None,
            task_index=int(task_index) if task_index is not None else None,
            profile=profile,
        )
        if synced:
            res["synced_from_training_plan"] = synced
        if warnings:
            res["warnings"] = list(dict.fromkeys(warnings))
        return res

    async def _tool_read_logs(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        res = self.maa_logs.read_logs(
            log_name=str(args.get("log_name", "both")),
            tail_lines=int(args.get("tail_lines", 60)),
            only_errors=bool(args.get("only_errors", False)),
            keyword=args.get("keyword"),
        )
        return ToolResult(output=res)

    async def _tool_check_maa_update(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        channel = str(args.get("channel") or "stable")
        res = await self.maa_updater.check_updates(channel=channel)
        return ToolResult(output=res)

    async def _tool_update_maa(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        active = self.tasks.active_task()
        if active is not None:
            return ToolResult(
                output={
                    "error": f"当前有后台 MAA 任务正在运行（[{active.task_id}] {active.name}），请先等待结束或停止后再更新 MAA。"
                },
                is_error=True,
            )
        target = str(args.get("target") or "auto")
        channel = str(args.get("channel") or "stable")
        force = bool(args.get("force", False))

        self.maacore.destroy()
        res = await self.maa_updater.update(target=target, channel=channel, force=force)
        if res.get("updated"):
            self.maacore.destroy()
            self.prts.invalidate_cache(reset_prts_levels=True)
            res["reloaded_caches"] = True
        return ToolResult(output=res)

    async def _tool_search_copilot(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        res = await self.prts.search(
            stage=str(args["stage"]),
            limit=int(args.get("limit", 8)),
            order_by=str(args.get("order_by", "views")),
            operator=args.get("operator"),
            activity=args.get("activity"),
        )
        return ToolResult(output=res)

    async def _tool_download_copilot(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        res = await self.prts.download(
            copilot_id=int(args["copilot_id"]),
            expected_stage=args.get("expected_stage"),
            activity=args.get("activity"),
        )
        return ToolResult(output=res)

    async def _tool_run_copilot(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        conflict = self.maacore.check_gui_conflict()
        if conflict:
            return ToolResult(output={"error": conflict}, is_error=True)

        copilot_id = int(args["copilot_id"])
        dl = await self.prts.download(copilot_id=copilot_id)
        stage_label = str(args.get("stage_label") or dl["stage_name"] or f"#{copilot_id}")

        params = {
            "filename": dl["file_path"],
            "formation": bool(args.get("formation", True)),
            "formation_index": int(args.get("formation_index", 1)),
            "support_unit_usage": int(args.get("support_unit_usage", 1)),
            "ignore_requirements": False,
            "use_sanity_potion": bool(args.get("use_sanity_potion", False)),
            "loop_times": max(1, int(args.get("loop_times", 1))),
        }

        async def _runner(record: TaskRecord, cancel_event: asyncio.Event) -> str:
            async def _on_evt(evt: MaaEvent) -> None:
                if evt.msg_id in (10001, 10002, 10000, 20000, 10004, 3):
                    record.add_progress(f"{evt.name}: {evt.raw[:120]}")

            summary = await self.maacore.run_tasks(
                [("Copilot", params)],
                on_event=_on_evt,
                cancel_event=cancel_event,
            )
            images: list[ImageAttachment] = []
            try:
                if summary.ok and not summary.stopped and not self.config.arknights.mock_mode:
                    await asyncio.sleep(2.5)
                cap = await self.adb.capture_settled_screen(
                    max_width=self.config.runtime.vision_max_width,
                    jpeg_quality=80,
                    draw_grid=False,
                    save=True,
                    max_attempts=10,
                    interval_s=0.7,
                    require_stable=(summary.ok and not summary.stopped and not self.config.arknights.mock_mode),
                    stable_threshold=1.8,
                )
                images.append(ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="copilot_end"))
                if cap.saved_path is not None:
                    record.metadata["settlement_screenshot_path"] = str(cap.saved_path.resolve())
                    try:
                        ocr_res = compact_ocr_payload(
                            await run_windows_ocr(cap.saved_path, mock_mode=self.config.arknights.mock_mode)
                        )
                        if ocr_res.get("ok"):
                            record.metadata["settlement_ocr_texts"] = [
                                it["text"] for it in ocr_res.get("items") or [] if it.get("text")
                            ][:30]
                    except Exception:
                        pass
            except Exception as exc:
                logger.warning("Post-copilot screenshot failed: %s", exc)
            record.metadata["copilot_id"] = copilot_id
            record.metadata["stage_label"] = stage_label
            record.metadata["maa_ok"] = summary.ok
            if summary.errors:
                record.metadata["maa_errors"] = list(summary.errors[:3])

            if summary.stopped:
                msg = f"⏹️ 抄作业任务 [{record.task_id}] {stage_label} (#{copilot_id}) 已中止（耗时 {summary.duration_seconds:.1f}s）。"
            elif summary.ok:
                msg = f"✅ 抄作业任务 [{record.task_id}] {stage_label} (#{copilot_id}) 已结束（耗时 {summary.duration_seconds:.1f}s），请查看结算截图确认通关。"
            else:
                err_txt = "; ".join(summary.errors[:3]) or "未知错误"
                msg = f"⚠️ 抄作业任务 [{record.task_id}] {stage_label} (#{copilot_id}) 出现异常（耗时 {summary.duration_seconds:.1f}s）：{err_txt}"

            await ctx.notify(msg, images=images)
            return msg

        emu_lock = emulator_device_lock(self.config.emulator.mumu_index)
        rec = self.tasks.start_background_task(
            name=f"抄作业 {stage_label} (#{copilot_id})",
            runner=_runner,
            ctx=ctx,
            exclusive=True,
            locks=[emu_lock],
            on_cancel_hook=self.maacore.stop_now,
        )
        return ToolResult(
            output={
                "started": True,
                "task_id": rec.task_id,
                "copilot_id": copilot_id,
                "stage": stage_label,
                "title": dl["title"],
                "file_path": dl["file_path"],
                "note": "任务已在后台运行，完成后会自动发送结果与结算截图到当前会话。",
            }
        )

    @staticmethod
    async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
        """Gracefully terminate a spawned process (e.g. MAA.exe), escalating to taskkill/kill if needed."""
        await terminate_process_tree(proc, graceful_timeout=5.0, taskkill_timeout=10.0, kill_timeout=5.0)

    async def _tool_run_daily(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        emu_lock = emulator_device_lock(self.config.emulator.mumu_index)
        conflict = self.tasks.check_lock_conflict([emu_lock])
        if conflict is not None:
            lk, active = conflict
            return ToolResult(
                output={
                    "error": f"当前已有运行中的后台任务占用 [{lk}]：[{active.task_id}] {active.name}，请等待结束或先调用 task_manage(action='stop')。"
                },
                is_error=True,
            )

        if not self.config.arknights.mock_mode and self._maa_exe_command_override is None:
            if is_windows_process_running("MAA.exe"):
                return ToolResult(
                    output={"error": "检测到桌面版 MAA.exe 已在运行中，为避免重复拉起已拒绝本次启动。"},
                    is_error=True,
                )

        maa_dir = Path(self.config.arknights.maa_dir)
        maa_exe = maa_dir / "MAA.exe"
        if not self.config.arknights.mock_mode and self._maa_exe_command_override is None and not maa_exe.is_file():
            return ToolResult(
                output={"error": f"未找到 MAA 可执行文件: {maa_exe}，请检查 config.yaml 中的 arknights.maa_dir。"},
                is_error=True,
            )

        timeout_minutes = float(args.get("timeout_minutes", 45.0) or 45.0)
        timeout_minutes = max(0.05, min(180.0, timeout_minutes))
        timeout_seconds = timeout_minutes * 60.0
        stall_minutes = float(args.get("stall_minutes", 15.0) if args.get("stall_minutes") is not None else 15.0)
        stall_seconds = max(0.0, min(timeout_seconds, stall_minutes * 60.0)) if stall_minutes > 0 else 0.0

        enabled_preview: list[str] = []
        try:
            if self.maa_config.config_path.is_file():
                cfg_sum = self.maa_config.get_summary()
                enabled_preview = [t["name"] or t["task_type"] for t in cfg_sum.get("tasks", []) if t.get("enabled")]
        except Exception:
            pass

        proc_holder: dict[str, asyncio.subprocess.Process | None] = {"proc": None}

        def _on_cancel() -> None:
            proc = proc_holder.get("proc")
            if proc is None or proc.returncode is not None:
                return
            try:
                proc.terminate()
            except Exception:
                pass
            terminate_process_tree_sync(proc.pid)

        async def _runner(record: TaskRecord, cancel_event: asyncio.Event) -> str:
            t0 = time.monotonic()
            launch_dt = datetime.now()
            gui_log_path = self.maa_logs.debug_dir / "gui.log"
            asst_log_path = self.maa_logs.debug_dir / "asst.log"
            start_offset = gui_log_path.stat().st_size if gui_log_path.is_file() else 0

            stopped = False
            timed_out = False
            stalled = False
            exit_code: int | None = 0

            if self.config.arknights.mock_mode and self._maa_exe_command_override is None:
                record.add_progress("Mock 启动 MAA.exe 日常任务")
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=0.15)
                    stopped = True
                except asyncio.TimeoutError:
                    pass
                duration = time.monotonic() - t0
                log_summary = (
                    self.maa_logs.summarize_gui_run(since_dt=launch_dt, start_offset=start_offset)
                    if gui_log_path.is_file()
                    else {
                        "completed_tasks": enabled_preview or ["开始唤醒", "自动公招", "基建换班", "领取奖励"],
                        "skipped_tasks": [],
                        "selected_stages": [],
                        "errors": [],
                        "completed_cleanly": True,
                        "summary_text": "已完成: " + "、".join(enabled_preview or ["开始唤醒", "自动公招", "基建换班", "领取奖励"]),
                    }
                )
            else:
                cmd = self._maa_exe_command_override or [str(maa_exe)]
                cwd = str(maa_dir) if maa_dir.is_dir() else None
                record.add_progress(f"已启动 MAA.exe: {cmd[0]}")

                def _on_started(proc: asyncio.subprocess.Process) -> None:
                    proc_holder["proc"] = proc
                    record.metadata["maa_pid"] = proc.pid

                # Only enable stall detection when actual MAA.exe runs against its debug directory
                # (avoid false positives on synthetic command overrides with tiny timeout unless explicitly requested).
                eff_stall = stall_seconds if (self._maa_exe_command_override is None or args.get("stall_minutes") is not None) else 0.0
                ext_runner = ExternalProcessRunner(
                    cmd,
                    cwd=cwd,
                    timeout_seconds=timeout_seconds,
                    stall_timeout_seconds=eff_stall,
                    log_file=gui_log_path,
                    activity_files=[gui_log_path, asst_log_path],
                    log_tail_interval=2.0,
                    log_line_parser=parse_gui_progress_line,
                    on_progress=record.add_progress,
                    on_process_started=_on_started,
                    terminate_fn=self._terminate_process_tree,
                )
                try:
                    ext_res = await ext_runner.run(cancel_event=cancel_event)
                finally:
                    proc_holder["proc"] = None

                start_offset = ext_res.start_offset
                stopped = ext_res.stopped
                timed_out = ext_res.timed_out
                stalled = ext_res.stalled
                exit_code = ext_res.exit_code
                duration = ext_res.duration_seconds
                if timed_out:
                    record.add_progress(f"MAA.exe 运行超过 {timeout_minutes:.1f} 分钟，已超时终止")
                elif stalled:
                    record.add_progress(f"MAA.exe 超过 {stall_minutes:.1f} 分钟无日志进展，疑似卡死已终止")
                elif stopped:
                    record.add_progress("收到中止指令，已结束 MAA.exe")
                await asyncio.sleep(0.3)
                log_summary = self.maa_logs.summarize_gui_run(since_dt=launch_dt, start_offset=start_offset)

            errors = list(log_summary.get("errors") or [])
            if timed_out:
                errors.insert(0, f"MAA.exe 执行超时（超过 {timeout_minutes:.1f} 分钟已自动终止）")
            elif stalled:
                errors.insert(0, f"MAA.exe 超过 {stall_minutes:.1f} 分钟无日志进展，疑似卡死已自动终止")
            elif not stopped and exit_code not in (0, None):
                errors.append(f"MAA.exe 非零退出码: {exit_code}")

            maa_ok = (not stopped) and (not timed_out) and (not stalled) and (not errors)

            record.metadata["daily_runner"] = "maa_exe"
            record.metadata["maa_exit_code"] = exit_code
            record.metadata["maa_ok"] = maa_ok
            record.metadata["completed_tasks"] = list(log_summary.get("completed_tasks") or [])
            record.metadata["skipped_tasks"] = list(log_summary.get("skipped_tasks") or [])
            record.metadata["selected_stages"] = list(log_summary.get("selected_stages") or [])
            record.metadata["gui_log_summary"] = str(log_summary.get("summary_text") or "")
            if errors:
                record.metadata["maa_errors"] = errors[:5]

            images: list[ImageAttachment] = []
            try:
                if self.config.arknights.mock_mode or await self.adb.is_connected():
                    cap = await self.adb.capture_settled_screen(
                        max_width=self.config.runtime.vision_max_width,
                        jpeg_quality=80,
                        draw_grid=False,
                        save=True,
                        max_attempts=3,
                        interval_s=0.5,
                    )
                    images.append(ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="daily_end"))
                    if cap.saved_path is not None:
                        record.metadata["settlement_screenshot_path"] = str(cap.saved_path.resolve())
            except Exception:
                pass

            summary_txt = str(log_summary.get("summary_text") or "")
            if stopped:
                msg = f"⏹️ MAA.exe 日常任务 [{record.task_id}] 已中止（耗时 {duration:.1f}s）。"
                if summary_txt:
                    msg += f"\n日志摘要：{summary_txt}"
            elif timed_out:
                msg = f"⚠️ MAA.exe 日常任务 [{record.task_id}] 运行超时（>{timeout_minutes:.1f} 分钟已强制终止，耗时 {duration:.1f}s）。"
                if summary_txt:
                    msg += f"\n日志摘要：{summary_txt}"
            elif stalled:
                msg = f"⚠️ MAA.exe 日常任务 [{record.task_id}] 长时间无日志进展疑似卡死（>{stall_minutes:.1f} 分钟已终止，耗时 {duration:.1f}s）。"
                if summary_txt:
                    msg += f"\n日志摘要：{summary_txt}"
            elif maa_ok:
                msg = f"✅ MAA.exe 日常任务 [{record.task_id}] 已完成（耗时 {duration:.1f}s）。\n{summary_txt}"
            else:
                err_txt = "; ".join(errors[:3]) or "未知错误"
                msg = f"⚠️ MAA.exe 日常任务 [{record.task_id}] 结束但含异常（耗时 {duration:.1f}s）：{err_txt}"
                if summary_txt:
                    msg += f"\n日志摘要：{summary_txt}"

            await ctx.notify(msg, images=images)
            return msg

        rec = self.tasks.start_background_task(
            name="明日方舟日常 (MAA.exe)",
            runner=_runner,
            ctx=ctx,
            exclusive=True,
            locks=[emu_lock],
            on_cancel_hook=_on_cancel,
        )
        return ToolResult(
            output={
                "started": True,
                "runner": "maa_exe",
                "task_id": rec.task_id,
                "resource_locks": list(rec.resource_locks),
                "maa_exe": str(maa_exe),
                "timeout_minutes": timeout_minutes,
                "enabled_tasks_preview": enabled_preview,
                "note": "已原生拉起 MAA.exe 在后台执行日常任务，运行中将实时追踪 debug/gui.log 进度，退出后自动回调汇报。",
            }
        )

    async def _tool_task_status(self, _args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        active = self.tasks.active_task()
        active_list = [r.to_dict() for r in self.tasks.active_tasks()]
        return ToolResult(
            output={
                "active_task": active.to_dict() if active else None,
                "active_tasks": active_list,
                "active_locks": self.tasks.active_locks(),
                "recent_tasks": self.tasks.list_recent(limit=6),
            }
        )

    async def _tool_task_stop(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        ok, msg = await self.tasks.cancel_task(args.get("task_id"))
        return ToolResult(output={"stopped": ok, "message": msg}, is_error=not ok)

    async def _tool_task_wait(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        task_id = args.get("task_id")
        timeout_seconds = max(1, min(180, int(args.get("timeout_seconds", 45))))
        capture_screenshot = bool(args.get("capture_screenshot", True))
        include_image = bool(args.get("include_image", False))

        rec, completed = await self.tasks.wait_for_task(task_id=task_id, timeout_seconds=float(timeout_seconds))
        if rec is None:
            return ToolResult(output={"found": False, "message": "未找到对应的后台任务。"}, is_error=True)

        payload: dict[str, Any] = {
            "completed": completed,
            "task": rec.to_dict(),
        }
        images: list[ImageAttachment] = []
        if capture_screenshot:
            try:
                cap = await self.adb.capture_settled_screen(
                    max_width=self.config.runtime.vision_max_width,
                    jpeg_quality=self.config.runtime.vision_jpeg_quality,
                    draw_grid=False,
                    save=True,
                    max_attempts=10,
                    interval_s=0.7,
                    render_jpeg=include_image,
                )
                payload["screenshot_path"] = str(cap.saved_path.resolve()) if cap.saved_path else None
                payload["resolution"] = f"{cap.width}x{cap.height}"
                payload["image_included"] = include_image
                if cap.saved_path is not None:
                    raw_ocr = await run_windows_ocr(
                        cap.saved_path,
                        mock_mode=self.config.arknights.mock_mode,
                    )
                    payload["ocr"] = compact_ocr_payload(raw_ocr)
                if include_image and cap.vision_jpeg_bytes:
                    images.append(ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="task_wait_shot"))
            except Exception as exc:
                payload["screenshot_error"] = str(exc)

        return ToolResult(output=payload, images_for_llm=images)
