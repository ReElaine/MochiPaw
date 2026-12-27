from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from mochipaw.core.types import ImageAttachment, SessionContext, ToolResult
from mochipaw.games.emulator.mumu import is_windows_process_running
from mochipaw.games.emulator.ocr import compact_ocr_payload, find_ocr_matches, run_windows_ocr
from mochipaw.games.emulator.system_info import get_system_time_and_schedule

if TYPE_CHECKING:
    from mochipaw.config import AppConfig
    from mochipaw.core.task_manager import TaskManager
    from mochipaw.games.emulator.adb import ADBController
    from mochipaw.games.emulator.mumu import MuMuController


class _ArknightsScreenToolsMixin:
    """Emulator control, OCR-first screen capture, and ADB interaction tool handlers."""

    config: AppConfig
    tasks: TaskManager
    adb: ADBController
    mumu: MuMuController

    async def _tool_emulator_control(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        action = str(args.get("action") or "status").strip().lower()
        if action == "status":
            return await self._tool_emulator_status(args, ctx)
        if action == "start":
            return await self._tool_emulator_start(args, ctx)
        if action == "stop":
            return await self._tool_emulator_stop(args, ctx)
        return ToolResult(output={"error": f"不支持的 emulator_control action: {action}（可选 status/start/stop）"}, is_error=True)

    async def _tool_emulator_status(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        default_task_name = (self.config.arknights.scheduled_task_name or "").strip()
        raw_task_name = args["scheduled_task_name"] if "scheduled_task_name" in args else default_task_name
        task_name = str(raw_task_name).strip() if raw_task_name else ""
        mumu_info, sched_info = await asyncio.gather(
            self.mumu.get_info(),
            get_system_time_and_schedule(
                scheduled_task_name=task_name or None,
                mock_mode=self.config.arknights.mock_mode,
            ),
        )
        adb_connected = await self.adb.is_connected()
        fg = await self.adb.current_foreground_app() if adb_connected else "not_connected"
        resolution = await self.adb.get_resolution() if adb_connected else (0, 0)
        maa_gui_running = False if self.config.arknights.mock_mode else is_windows_process_running("MAA.exe")
        active = self.tasks.active_task()
        return ToolResult(
            output={
                "mock_mode": self.config.arknights.mock_mode,
                "mumu": mumu_info,
                "adb_address": self.adb.address,
                "adb_connected": adb_connected,
                "resolution": f"{resolution[0]}x{resolution[1]}",
                "foreground_app": fg,
                "maa_gui_exe_running": maa_gui_running,
                "active_background_task": active.to_dict() if active else None,
                "system_time": sched_info,
            }
        )

    async def _tool_emulator_start(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        launch_game = bool(args.get("launch_game", True))
        wait_seconds = max(0, min(120, int(args.get("wait_seconds", 30))))
        pkg = self.config.emulator.arknights_package if launch_game else None

        if not self.config.arknights.mock_mode:
            if await self.adb.is_connected():
                fg = await self.adb.current_foreground_app()
                if not launch_game or (pkg and pkg in fg):
                    return ToolResult(
                        output={
                            "already_running": True,
                            "adb_connected": True,
                            "foreground_app": fg,
                            "waited_seconds": 0,
                        }
                    )

        start_res = await self.mumu.start(package=pkg)

        connected = False
        waited = 0
        if self.config.arknights.mock_mode:
            connected = True
        else:
            while waited < wait_seconds:
                ok, _ = await self.adb.connect()
                if ok and await self.adb.is_connected():
                    connected = True
                    break
                await asyncio.sleep(3)
                waited += 3

        return ToolResult(
            output={
                "start_result": start_res,
                "adb_connected": connected,
                "waited_seconds": waited,
            }
        )

    async def _tool_emulator_stop(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        force = bool(args.get("force", False))
        if not force:
            active = self.tasks.active_task()
            if active is not None:
                return ToolResult(
                    output={"error": f"当前有后台任务 [{active.task_id}] {active.name} 正在运行，已拒绝关闭模拟器（如需强制请传 force=true）。"},
                    is_error=True,
                )
            if not self.config.arknights.mock_mode and is_windows_process_running("MAA.exe"):
                return ToolResult(
                    output={"error": "检测到桌面版 MAA.exe 正在运行，已拒绝关闭模拟器（如需强制请传 force=true）。"},
                    is_error=True,
                )
        stop_res = await self.mumu.stop()
        return ToolResult(output=stop_res)

    async def _tool_screen_act(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        raw_action = str(args.get("action") or "").strip().lower()
        if not raw_action:
            if args.get("text"):
                raw_action = "tap_text"
            elif args.get("key"):
                raw_action = "key"
            elif args.get("x2") is not None and args.get("y2") is not None:
                raw_action = "swipe"
            elif args.get("x") is not None and args.get("y") is not None:
                raw_action = "tap"
            else:
                return ToolResult(
                    output={"error": "请提供 action（tap_text / tap / swipe / key）及对应参数。"},
                    is_error=True,
                )

        if raw_action == "tap_text":
            if not args.get("text"):
                return ToolResult(output={"error": "action='tap_text' 必须提供 text 参数。"}, is_error=True)
            return await self._tool_screen_tap_text(args, ctx)
        if raw_action == "tap":
            if args.get("x") is None or args.get("y") is None:
                return ToolResult(output={"error": "action='tap' 必须提供 x 和 y 坐标。"}, is_error=True)
            return await self._tool_screen_tap(args, ctx)
        if raw_action == "swipe":
            sx = args.get("x1") if args.get("x1") is not None else args.get("x")
            sy = args.get("y1") if args.get("y1") is not None else args.get("y")
            if sx is None or sy is None or args.get("x2") is None or args.get("y2") is None:
                return ToolResult(output={"error": "action='swipe' 必须提供起点 (x,y 或 x1,y1) 与终点 (x2,y2)。"}, is_error=True)
            swipe_args = {**args, "x1": sx, "y1": sy}
            return await self._tool_screen_swipe(swipe_args, ctx)
        if raw_action == "key":
            if not args.get("key"):
                return ToolResult(output={"error": "action='key' 必须提供 key 参数（如 BACK/HOME/ENTER）。"}, is_error=True)
            return await self._tool_screen_keyevent(args, ctx)
        return ToolResult(output={"error": f"不支持的 screen_act action: {raw_action}"}, is_error=True)

    async def _capture_with_optional_ocr(
        self,
        include_image: bool = False,
        draw_grid: bool = True,
        include_ocr: bool = True,
        send_to_qq: bool = False,
        settle_attempts: int = 4,
    ) -> tuple[dict[str, Any], list[ImageAttachment], list[ImageAttachment]]:
        cap = await self.adb.capture_settled_screen(
            max_width=self.config.runtime.vision_max_width,
            jpeg_quality=self.config.runtime.vision_jpeg_quality,
            draw_grid=draw_grid if include_image else False,
            save=True,
            max_attempts=settle_attempts,
            interval_s=0.6,
            render_jpeg=include_image,
        )
        llm_imgs: list[ImageAttachment] = (
            [ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="vision_capture")]
            if include_image and cap.vision_jpeg_bytes
            else []
        )
        user_imgs: list[ImageAttachment] = []
        if send_to_qq:
            if include_image and not draw_grid and cap.vision_jpeg_bytes:
                user_imgs.append(ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="qq_capture"))
            else:
                from mochipaw.games.emulator.adb import render_vision_image

                _, _, clean_jpeg = render_vision_image(
                    cap.raw_png_bytes,
                    max_width=self.config.runtime.vision_max_width,
                    jpeg_quality=85,
                    draw_grid=False,
                )
                user_imgs.append(ImageAttachment(data=clean_jpeg, mime_type="image/jpeg", label="qq_capture"))

        payload: dict[str, Any] = {
            "resolution": f"{cap.width}x{cap.height}",
            "image_included": include_image,
            "saved_path": str(cap.saved_path.resolve()) if cap.saved_path else None,
        }
        if include_image:
            payload["draw_grid"] = draw_grid
        if send_to_qq:
            payload["sent_to_qq"] = True
        if include_ocr and cap.saved_path is not None:
            raw_ocr = await run_windows_ocr(
                cap.saved_path,
                mock_mode=self.config.arknights.mock_mode,
            )
            payload["ocr"] = compact_ocr_payload(raw_ocr)
        return payload, llm_imgs, user_imgs

    async def _tool_screen_capture(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        include_image = bool(args.get("include_image", False))
        draw_grid = bool(args.get("draw_grid", True))
        include_ocr = bool(args.get("include_ocr", True))
        send_to_qq = bool(args.get("send_to_qq", False))
        payload, llm_imgs, user_imgs = await self._capture_with_optional_ocr(
            include_image=include_image,
            draw_grid=draw_grid,
            include_ocr=include_ocr,
            send_to_qq=send_to_qq,
        )
        return ToolResult(output=payload, images_for_llm=llm_imgs, images_for_user=user_imgs)

    async def _tool_screen_tap(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        x = float(args["x"])
        y = float(args["y"])
        normalized = bool(args.get("normalized", True))
        wait_after_ms = max(0, min(5000, int(args.get("wait_after_ms", 900))))
        capture_after = bool(args.get("capture_after", True))
        include_image = bool(args.get("include_image", False))
        px, py = await self.adb.tap(x, y, normalized=normalized)
        if wait_after_ms > 0 and not self.config.arknights.mock_mode:
            await asyncio.sleep(wait_after_ms / 1000.0)

        w, h = self.adb._cached_resolution
        output: dict[str, Any] = {
            "tapped_pixel": [px, py],
            "resolution": f"{w}x{h}",
            "normalized_input": normalized,
        }
        llm_imgs: list[ImageAttachment] = []
        if capture_after:
            after_payload, llm_imgs, _ = await self._capture_with_optional_ocr(
                include_image=include_image,
                draw_grid=True,
                include_ocr=True,
            )
            output["after_screen"] = after_payload
        return ToolResult(output=output, images_for_llm=llm_imgs)

    async def _tool_screen_tap_text(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        query = str(args["text"]).strip()
        exact = bool(args.get("exact", False))
        occurrence = max(1, int(args.get("occurrence", 1)))
        offset_x = float(args.get("offset_x", 0.0))
        offset_y = float(args.get("offset_y", 0.0))
        wait_after_ms = max(0, min(5000, int(args.get("wait_after_ms", 900))))
        capture_after = bool(args.get("capture_after", True))
        include_image = bool(args.get("include_image", False))

        before_payload, before_imgs, _ = await self._capture_with_optional_ocr(
            include_image=include_image,
            draw_grid=True,
            include_ocr=True,
        )
        ocr_data = before_payload.get("ocr") or {}
        if not ocr_data.get("ok"):
            return ToolResult(
                output={"matched": False, "error": ocr_data.get("error", "OCR failed"), "before_screen": before_payload},
                images_for_llm=before_imgs,
                is_error=True,
            )

        items = ocr_data.get("items") or []
        matches = find_ocr_matches(items, query, exact=exact)
        if not matches:
            return ToolResult(
                output={
                    "matched": False,
                    "query": query,
                    "message": (
                        f"未在当前画面 OCR 中找到文字 '{query}'，请查看返回的 ocr.items 改用已有文字或坐标；"
                        "若目标为无文字图标再调用 screen_capture(include_image=True)。"
                    ),
                    "before_screen": before_payload,
                },
                images_for_llm=before_imgs,
                is_error=True,
            )

        pick_idx = min(len(matches) - 1, occurrence - 1)
        chosen = matches[pick_idx]
        target_x = max(0.0, min(1000.0, float(chosen["x"]) + offset_x))
        target_y = max(0.0, min(1000.0, float(chosen["y"]) + offset_y))
        px, py = await self.adb.tap(target_x, target_y, normalized=True)
        if wait_after_ms > 0 and not self.config.arknights.mock_mode:
            await asyncio.sleep(wait_after_ms / 1000.0)

        w, h = self.adb._cached_resolution
        output: dict[str, Any] = {
            "matched": True,
            "query": query,
            "matched_item": {"text": chosen.get("text", ""), "x": chosen.get("x", 0), "y": chosen.get("y", 0)},
            "match_count": len(matches),
            "tapped_norm": [round(target_x, 1), round(target_y, 1)],
            "tapped_pixel": [px, py],
            "resolution": f"{w}x{h}",
        }
        llm_imgs: list[ImageAttachment] = []
        if capture_after:
            after_payload, llm_imgs, _ = await self._capture_with_optional_ocr(
                include_image=include_image,
                draw_grid=True,
                include_ocr=True,
            )
            output["after_screen"] = after_payload
        return ToolResult(output=output, images_for_llm=llm_imgs)

    async def _tool_screen_swipe(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        p1, p2 = await self.adb.swipe(
            float(args["x1"]),
            float(args["y1"]),
            float(args["x2"]),
            float(args["y2"]),
            duration_ms=int(args.get("duration_ms", 350)),
            normalized=bool(args.get("normalized", True)),
        )
        return ToolResult(output={"from_pixel": list(p1), "to_pixel": list(p2)})

    async def _tool_screen_keyevent(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        code = await self.adb.keyevent(args["key"])
        return ToolResult(output={"keyevent_sent": code})
