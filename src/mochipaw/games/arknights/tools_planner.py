from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from mochipaw.core.types import SessionContext, ToolResult
from mochipaw.games.arknights.planner import analyze_training_priority

if TYPE_CHECKING:
    from mochipaw.config import AppConfig
    from mochipaw.games.arknights.depot import DepotCacheStore
    from mochipaw.games.arknights.gamedata import ArknightsGameData
    from mochipaw.games.arknights.planner import PRTSAssignmentRepository, PenguinPlannerClient, TrainingPlanStore
    from mochipaw.games.arknights.skland import SklandClient

logger = logging.getLogger(__name__)


class _ArknightsPlannerToolsMixin:
    """Operator training priority, depot/LP farming planner, Skland status, and gamedata handlers."""

    config: AppConfig
    skland: SklandClient
    gamedata: ArknightsGameData
    assignments: PRTSAssignmentRepository
    plan_store: TrainingPlanStore
    depot: DepotCacheStore
    penguin: PenguinPlannerClient

    async def _tool_training_recommend(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        await self.gamedata.ensure_loaded()
        uploader_id = str(args.get("uploader_id") or self.config.arknights.default_uploader_id or "7661").strip()
        recent_months_raw = args.get("recent_months", 6)
        recent_months = int(recent_months_raw) if recent_months_raw is not None else 6
        if recent_months <= 0:
            recent_months = None
        require_module = bool(args.get("require_module", False))
        standard_mode = bool(args.get("standard_mode", False))
        top_n = max(1, min(50, int(args.get("top_n", 12))))
        save_top_n = max(0, min(30, int(args.get("save_top_n_to_plan", 0))))
        force_box = bool(args.get("force_refresh_box", False))
        force_assign = bool(args.get("force_refresh_assignments", False))

        box = await self.skland.fetch_box(operator_meta=self.gamedata.operators, force_refresh=force_box)
        assign_pack = await self.assignments.get_assignments(uploader_id=uploader_id, force_refresh=force_assign)
        analysis = analyze_training_priority(
            assignments=assign_pack["assignments"],
            box=box,
            gamedata=self.gamedata,
            recent_months=recent_months,
            require_module=require_module,
            standard_mode=standard_mode,
            top_n=top_n,
        )

        saved_plan_names: list[str] = []
        if save_top_n > 0:
            for row in analysis["recommended_owned"][:save_top_n]:
                self.plan_store.add_or_update(
                    operator=row["char_id"] or row["name"],
                    target=row["target"],
                    note=f"作业推荐({assign_pack['uploader']}, score={row['score']})",
                )
                saved_plan_names.append(row["name"])

        out: dict[str, Any] = {
            "account": box.to_summary_dict(),
            "assignment_source": {
                "uploader_id": assign_pack["uploader_id"],
                "uploader": assign_pack["uploader"],
                "source": assign_pack["source"],
                "total_cached": assign_pack["total"],
                "delta_added": assign_pack.get("delta_added", 0),
            },
            "summary": analysis["summary"],
            "recommended_owned": analysis["recommended_owned"],
            "missing_high_frequency": analysis["missing_high_frequency"],
        }
        if assign_pack.get("warning"):
            out["assignment_source"]["warning"] = assign_pack["warning"]
        if saved_plan_names:
            out["saved_to_plan"] = saved_plan_names
        return ToolResult(output=out)

    async def _tool_farming_plan(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        await self.gamedata.ensure_loaded()

        import_path = str(args.get("import_depot_json_path") or "").strip()
        imported_info: dict[str, Any] | None = None
        if import_path:
            imported_info = self.depot.import_external_json(import_path, gamedata=self.gamedata)

        force_box = bool(args.get("force_refresh_box", False))
        box = await self.skland.fetch_box(operator_meta=self.gamedata.operators, force_refresh=force_box)
        box_dict = {op.char_id: op.to_dict() for op in box.operators}

        raw_targets = args.get("targets")
        auto_top_n = max(0, min(20, int(args.get("auto_top_n", 0))))
        has_explicit_targets = isinstance(raw_targets, list) and bool(raw_targets)
        default_require_module = False if (not has_explicit_targets and auto_top_n > 0) else True
        require_module = bool(args.get("require_module", default_require_module))
        target_source = "explicit"
        plan_entries: list[dict[str, Any]] = []

        if has_explicit_targets:
            plan_entries = [t for t in raw_targets if isinstance(t, dict)]
            target_source = "explicit"
        elif auto_top_n > 0:
            uploader_id = str(args.get("uploader_id") or self.config.arknights.default_uploader_id or "7661").strip()
            rm = args.get("recent_months", 6)
            recent_months = int(rm) if rm is not None and int(rm) > 0 else None
            assign_pack = await self.assignments.get_assignments(uploader_id=uploader_id)
            analysis = analyze_training_priority(
                assignments=assign_pack["assignments"],
                box=box,
                gamedata=self.gamedata,
                recent_months=recent_months,
                require_module=require_module,
                top_n=auto_top_n,
            )
            for row in analysis["recommended_owned"][:auto_top_n]:
                plan_entries.append(
                    {
                        "char_id": row["char_id"],
                        "name": row["name"],
                        "target": row["target"],
                    }
                )
            target_source = f"auto_recommend_top_{auto_top_n}"
        else:
            saved = self.plan_store.list_plans()
            plan_entries = list(saved["items"])
            target_source = "saved_plan"

        if not plan_entries:
            return ToolResult(
                output={
                    "error": "当前没有指定目标干员，且本地培养清单为空。请传入 targets、使用 auto_top_n（如 3），或先用 arknights_training_recommend / arknights_plan_manage 添加目标干员。"
                },
                is_error=True,
            )

        cost_result = self.gamedata.calculate_batch_cost(
            plan_entries,
            box_by_char_id=box_dict,
            require_module=require_module,
        )

        temp_overrides = args.get("depot_overrides") if isinstance(args.get("depot_overrides"), dict) else None
        depot_meta: dict[str, Any]
        if imported_info is not None:
            owned_items, depot_meta = self.depot.get_cached_inventory(
                temp_overrides=temp_overrides,
                gamedata=self.gamedata,
            )
        else:
            try:
                depot_snap = await self.skland.fetch_depot(
                    uid=box.uid,
                    fallback_lmd=box.lmd,
                    force_refresh=force_box,
                )
                saved_depot = self.depot.save_cache(
                    items=depot_snap.items,
                    source=depot_snap.source,
                    preserve_overrides=False,
                )
                owned_items = self.depot.merge_overrides(
                    depot_snap.items,
                    temp_overrides=temp_overrides,
                    gamedata=self.gamedata,
                )
                depot_meta = {
                    "has_cache": True,
                    "source": depot_snap.source,
                    "updated_at": saved_depot["updated_at"],
                    "item_count": len(owned_items),
                    "lmd": owned_items.get("4001"),
                    "live_skland": True,
                }
            except Exception as exc:
                logger.warning("Skland live depot fetch failed (%s); falling back to local depot cache.", exc)
                owned_items, depot_meta = self.depot.get_cached_inventory(
                    temp_overrides=temp_overrides,
                    gamedata=self.gamedata,
                )
                depot_meta["live_skland"] = False
                depot_meta["skland_depot_warning"] = f"森空岛实时仓库拉取失败，已回退本地缓存（{exc}）。"

        exclude_stages = [str(s) for s in (args.get("exclude_stages") or []) if str(s).strip()] or None
        plan_solution = await self.penguin.solve(
            required_items=cost_result["total_items"],
            owned_items=owned_items,
            total_exp_required=cost_result["total_exp"],
            gamedata=self.gamedata,
            exp_demand=bool(args.get("exp_demand", True)),
            gold_demand=bool(args.get("gold_demand", True)),
            exclude_stages=exclude_stages,
        )

        out: dict[str, Any] = {
            "account": box.to_summary_dict(),
            "target_source": target_source,
            "operators_cost": [
                {
                    "char_id": op["char_id"],
                    "name": op["name"],
                    "notes": op["notes"],
                    "lmd": op["total_lmd"],
                    "exp": op["total_exp"],
                    "item_types_needed": len(op["total_items"]),
                }
                for op in cost_result["operators"]
            ],
            "skipped_operators": cost_result["skipped"],
            "total_required_summary": {
                "total_lmd": cost_result["total_lmd"],
                "total_exp": cost_result["total_exp"],
                "top_items": cost_result["total_items_named"][:20],
            },
            "depot": depot_meta,
            "plan": plan_solution,
        }
        if imported_info is not None:
            out["depot_imported"] = imported_info
        return ToolResult(output=out)

    async def _tool_get_operator_status(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        await self.gamedata.ensure_loaded()
        force_refresh = bool(args.get("force_refresh", False))
        box = await self.skland.fetch_box(operator_meta=self.gamedata.operators, force_refresh=force_refresh)

        queries: list[str] = []
        if args.get("operator"):
            queries.append(str(args["operator"]).strip())
        if isinstance(args.get("operators"), list):
            for q in args["operators"]:
                s = str(q or "").strip()
                if s and s not in queries:
                    queries.append(s)

        if not queries:
            return ToolResult(output={"account": box.to_summary_dict()})

        by_cid = box.by_char_id()
        by_name = box.by_name()
        found: list[dict[str, Any]] = []
        not_owned: list[dict[str, Any]] = []

        for q in queries:
            cid = self.gamedata.resolve_char_id(q)
            op_state = by_cid.get(cid) if cid else None
            if op_state is None:
                op_state = by_name.get(q) or by_cid.get(q)
            if op_state is not None:
                found.append(op_state.to_dict())
            else:
                meta = self.gamedata.get_operator(cid or q)
                not_owned.append(
                    {
                        "query": q,
                        "char_id": meta["char_id"] if meta else "",
                        "name": meta["name"] if meta else q,
                        "known_in_gamedata": meta is not None,
                        "owned": False,
                    }
                )

        return ToolResult(
            output={
                "account": box.to_summary_dict(),
                "found": found,
                "not_owned": not_owned,
            }
        )

    async def _tool_plan_manage(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        await self.gamedata.ensure_loaded()
        action = str(args.get("action") or "list").strip().lower()

        if action == "list":
            return ToolResult(output=self.plan_store.list_plans())
        if action in ("add", "update"):
            op = str(args.get("operator") or "").strip()
            if not op:
                return ToolResult(output={"error": f"{action} 操作必须提供 operator 参数。"}, is_error=True)
            target = args.get("target") if isinstance(args.get("target"), dict) else {}
            prio = int(args["priority"]) if args.get("priority") is not None else None
            note = str(args.get("note") or "")
            res = self.plan_store.add_or_update(op, target, priority=prio, note=note)
            return ToolResult(output=res)
        if action == "remove":
            op = str(args.get("operator") or "").strip()
            if not op:
                return ToolResult(output={"error": "remove 操作必须提供 operator 参数。"}, is_error=True)
            return ToolResult(output=self.plan_store.remove(op))
        if action == "reorder":
            order = args.get("order")
            if not isinstance(order, list) or not order:
                return ToolResult(output={"error": "reorder 操作必须提供非空 order 干员列表。"}, is_error=True)
            return ToolResult(output=self.plan_store.reorder([str(x) for x in order]))
        if action == "clear":
            return ToolResult(output=self.plan_store.clear())
        return ToolResult(output={"error": f"不支持的 action: {action}"}, is_error=True)

    async def _tool_update_gamedata(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        meta = await self.gamedata.refresh()
        out: dict[str, Any] = {"gamedata": meta}
        if bool(args.get("refresh_assignments", False)):
            uid = str(args.get("uploader_id") or self.config.arknights.default_uploader_id or "7661").strip()
            ap = await self.assignments.get_assignments(uploader_id=uid, force_refresh=True)
            out["assignments"] = {
                "uploader_id": ap["uploader_id"],
                "uploader": ap["uploader"],
                "source": ap["source"],
                "total": ap["total"],
                "delta_added": ap.get("delta_added", 0),
            }
        if bool(args.get("refresh_penguin", False)):
            pm = await self.penguin.ensure_metadata(force_refresh=True)
            out["penguin"] = {
                "planner_item_count": len(pm.get("planner_item_ids") or []),
                "stage_count": len(pm.get("stages") or {}),
                "matrix_entries": len(pm.get("matrix") or []),
            }
        return ToolResult(output=out)
