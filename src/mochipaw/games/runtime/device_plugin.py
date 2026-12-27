from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from mochipaw.config import AppConfig
from mochipaw.core.plugin import MochiPlugin
from mochipaw.core.registry import ToolRegistry, ToolSpec
from mochipaw.core.task_manager import TaskManager
from mochipaw.core.types import ImageAttachment, SessionContext, ToolResult
from mochipaw.games.emulator.adb import ADBController, render_vision_image
from mochipaw.games.emulator.mumu import MuMuController, is_windows_process_running
from mochipaw.games.emulator.ocr import compact_ocr_payload, find_ocr_matches, run_windows_ocr
from mochipaw.games.emulator.system_info import get_system_time_and_schedule
from mochipaw.games.runtime.desktop import (
    DESKTOP_FOREGROUND_LOCK,
    capture_desktop_or_window,
    emulator_device_lock,
    list_visible_windows,
)

HOST_DEVICE_PROMPT = """【宿主机设备与后台任务通用指南（模拟器 + PC 端）】
1. 共享资源锁保护：所有后台游戏任务（模拟器或 PC 端）共用全局资源锁（如 `device:mumu:0`、`desktop:foreground`）。操作设备前先用 `task_manage(action="status")` 或 `emulator_control(action="status")` 查看是否已被其他任务占用。
2. 画面截屏支持模拟器（默认 `target="emulator"`）与 Windows PC 窗口/桌面（`target="desktop"`，可传 `window_title` 过滤窗口），均默认 OCR 优先、按需传 `include_image=true`。
3. QQ 模式下启动后台任务后无需调用 `task_manage(action="wait")` 阻塞等待，完成后系统会自动反向回调唤醒对应 Bot 汇报结果。"""


class HostDevicePlugin(MochiPlugin):
    """Cross-game shared host infrastructure plugin: emulator/PC screen capture, ADB actions, and task manager."""

    def __init__(
        self,
        config: AppConfig,
        task_manager: TaskManager,
        *,
        adb: ADBController | None = None,
        mumu: MuMuController | None = None,
    ) -> None:
        self.config = config
        self.tasks = task_manager
        mock = config.arknights.mock_mode
        self.adb = adb or ADBController(
            adb_path=config.emulator.adb_path,
            address=config.emulator.adb_address,
            screenshot_dir=config.runtime.screenshot_dir,
            mock_mode=mock,
        )
        self.mumu = mumu or MuMuController(
            manager_path=config.emulator.mumu_manager_path,
            main_path=config.emulator.mumu_main_path,
            index=config.emulator.mumu_index,
            mock_mode=mock,
        )

    @property
    def name(self) -> str:
        return "host_device"

    @property
    def description(self) -> str:
        return "跨游戏通用设备与后台任务底座（MuMu 12 / ADB / Windows PC 窗口截屏 OCR / 共享资源锁任务调度）"

    @property
    def system_prompt_addon(self) -> str:
        return HOST_DEVICE_PROMPT

    @property
    def emulator_lock(self) -> str:
        return emulator_device_lock(self.config.emulator.mumu_index)

    def ensure_directories(self) -> None:
        Path(self.config.runtime.screenshot_dir).mkdir(parents=True, exist_ok=True)

    def is_mock_mode(self) -> bool:
        return bool(self.config.arknights.mock_mode)

    def help_summary(self) -> str:
        return "管理模拟器/PC 窗口截屏与后台游戏任务"

    def _check_emulator_busy(self, *, force: bool = False) -> ToolResult | None:
        if force:
            return None
        conflict = self.tasks.check_lock_conflict([self.emulator_lock])
        if conflict is not None:
            lk, active = conflict
            return ToolResult(
                output={
                    "error": (
                        f"模拟器资源 [{lk}] 正被后台任务 [{active.task_id}] {active.name} 占用，"
                        "已拒绝直接操作（如需强制请传 force=true，或先调用 task_manage(action='stop')）。"
                    )
                },
                is_error=True,
            )
        return None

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
        active_list = [r.to_dict() for r in self.tasks.active_tasks()]
        return ToolResult(
            output={
                "mock_mode": self.config.arknights.mock_mode,
                "emulator_lock": self.emulator_lock,
                "mumu": mumu_info,
                "adb_address": self.adb.address,
                "adb_connected": adb_connected,
                "resolution": f"{resolution[0]}x{resolution[1]}",
                "foreground_app": fg,
                "maa_gui_exe_running": maa_gui_running,
                "active_background_task": active.to_dict() if active else None,
                "active_background_tasks": active_list,
                "active_locks": self.tasks.active_locks(),
                "system_time": sched_info,
            }
        )

    async def _tool_emulator_start(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        launch_game = bool(args.get("launch_game", True))
        wait_seconds = max(0, min(120, int(args.get("wait_seconds", 30))))
        custom_pkg = str(args.get("package") or "").strip()
        pkg = (custom_pkg or self.config.emulator.arknights_package) if launch_game else None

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
        busy = self._check_emulator_busy(force=force)
        if busy is not None:
            return busy
        if not force and not self.config.arknights.mock_mode and is_windows_process_running("MAA.exe"):
            return ToolResult(
                output={"error": "检测到桌面版 MAA.exe 正在运行，已拒绝关闭模拟器（如需强制请传 force=true）。"},
                is_error=True,
            )
        stop_res = await self.mumu.stop()
        return ToolResult(output=stop_res)

    async def _capture_emulator_with_ocr(
        self,
        *,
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
                _, _, clean_jpeg = render_vision_image(
                    cap.raw_png_bytes,
                    max_width=self.config.runtime.vision_max_width,
                    jpeg_quality=85,
                    draw_grid=False,
                )
                user_imgs.append(ImageAttachment(data=clean_jpeg, mime_type="image/jpeg", label="qq_capture"))

        payload: dict[str, Any] = {
            "target": "emulator",
            "resolution": f"{cap.width}x{cap.height}",
            "image_included": include_image,
            "saved_path": str(cap.saved_path.resolve()) if cap.saved_path else None,
        }
        if include_image:
            payload["draw_grid"] = draw_grid
        if send_to_qq:
            payload["sent_to_qq"] = True
        if include_ocr and cap.saved_path is not None:
            raw_ocr = await run_windows_ocr(cap.saved_path, mock_mode=self.config.arknights.mock_mode)
            payload["ocr"] = compact_ocr_payload(raw_ocr)
        return payload, llm_imgs, user_imgs

    async def _capture_desktop_with_ocr(
        self,
        *,
        window_title: str = "",
        include_image: bool = False,
        draw_grid: bool = True,
        include_ocr: bool = True,
        send_to_qq: bool = False,
    ) -> tuple[dict[str, Any], list[ImageAttachment], list[ImageAttachment]]:
        shot_dir = Path(self.config.runtime.screenshot_dir)
        shot_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        save_path = shot_dir / f"desktop_{stamp}_{int(time.time() * 1000) % 1000:03d}.png"
        cap = await asyncio.to_thread(
            capture_desktop_or_window,
            save_path,
            title_substring=window_title,
            mock_mode=self.config.arknights.mock_mode,
        )
        raw_png = cap["raw_png_bytes"]
        llm_imgs: list[ImageAttachment] = []
        user_imgs: list[ImageAttachment] = []
        if include_image:
            _, _, vision_jpeg = render_vision_image(
                raw_png,
                max_width=self.config.runtime.vision_max_width,
                jpeg_quality=self.config.runtime.vision_jpeg_quality,
                draw_grid=draw_grid,
            )
            llm_imgs.append(ImageAttachment(data=vision_jpeg, mime_type="image/jpeg", label="desktop_capture"))
        if send_to_qq:
            _, _, clean_jpeg = render_vision_image(
                raw_png,
                max_width=self.config.runtime.vision_max_width,
                jpeg_quality=85,
                draw_grid=False,
            )
            user_imgs.append(ImageAttachment(data=clean_jpeg, mime_type="image/jpeg", label="qq_desktop_capture"))

        payload: dict[str, Any] = {
            "target": "desktop",
            "window_title": cap.get("window_title") or "Desktop",
            "resolution": f"{cap['width']}x{cap['height']}",
            "image_included": include_image,
            "saved_path": cap["saved_path"],
        }
        if include_image:
            payload["draw_grid"] = draw_grid
        if send_to_qq:
            payload["sent_to_qq"] = True
        if include_ocr:
            raw_ocr = await run_windows_ocr(Path(cap["saved_path"]), mock_mode=self.config.arknights.mock_mode)
            payload["ocr"] = compact_ocr_payload(raw_ocr)
        return payload, llm_imgs, user_imgs

    async def _tool_screen_capture(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        target = str(args.get("target") or "emulator").strip().lower()
        include_image = bool(args.get("include_image", False))
        draw_grid = bool(args.get("draw_grid", True))
        include_ocr = bool(args.get("include_ocr", True))
        send_to_qq = bool(args.get("send_to_qq", False))
        window_title = str(args.get("window_title") or "").strip()

        if target in ("desktop", "pc", "window") or window_title:
            if bool(args.get("list_windows", False)):
                wins = await asyncio.to_thread(
                    list_visible_windows,
                    window_title,
                    mock_mode=self.config.arknights.mock_mode,
                )
                return ToolResult(output={"target": "desktop", "windows": wins[:30], "desktop_lock": DESKTOP_FOREGROUND_LOCK})
            try:
                payload, llm_imgs, user_imgs = await self._capture_desktop_with_ocr(
                    window_title=window_title,
                    include_image=include_image,
                    draw_grid=draw_grid,
                    include_ocr=include_ocr,
                    send_to_qq=send_to_qq,
                )
            except Exception as exc:
                return ToolResult(output={"error": str(exc)}, is_error=True)
            return ToolResult(output=payload, images_for_llm=llm_imgs, images_for_user=user_imgs)

        payload, llm_imgs, user_imgs = await self._capture_emulator_with_ocr(
            include_image=include_image,
            draw_grid=draw_grid,
            include_ocr=include_ocr,
            send_to_qq=send_to_qq,
        )
        return ToolResult(output=payload, images_for_llm=llm_imgs, images_for_user=user_imgs)

    async def _tool_screen_act(self, args: dict[str, Any], ctx: SessionContext) -> ToolResult:
        force = bool(args.get("force", False))
        busy = self._check_emulator_busy(force=force)
        if busy is not None:
            return busy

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
            return await self._tool_screen_swipe({**args, "x1": sx, "y1": sy}, ctx)
        if raw_action == "key":
            if not args.get("key"):
                return ToolResult(output={"error": "action='key' 必须提供 key 参数（如 BACK/HOME/ENTER）。"}, is_error=True)
            return await self._tool_screen_keyevent(args, ctx)
        return ToolResult(output={"error": f"不支持的 screen_act action: {raw_action}"}, is_error=True)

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
            after_payload, llm_imgs, _ = await self._capture_emulator_with_ocr(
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

        before_payload, before_imgs, _ = await self._capture_emulator_with_ocr(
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
            after_payload, llm_imgs, _ = await self._capture_emulator_with_ocr(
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

    async def _tool_task_manage(self, args: dict[str, Any], _ctx: SessionContext) -> ToolResult:
        action = str(args.get("action") or "status").strip().lower()
        if action == "status":
            active = self.tasks.active_task()
            active_list = [r.to_dict() for r in self.tasks.active_tasks()]
            return ToolResult(
                output={
                    "active_task": active.to_dict() if active else None,
                    "active_tasks": active_list,
                    "active_locks": self.tasks.active_locks(),
                    "recent_tasks": self.tasks.list_recent(limit=8),
                }
            )
        if action == "stop":
            if bool(args.get("stop_all", False)):
                cnt, msgs = await self.tasks.cancel_all_tasks()
                return ToolResult(
                    output={"stopped": cnt > 0, "stopped_count": cnt, "message": " ".join(msgs) or "当前没有正在运行的后台任务。"},
                    is_error=cnt == 0,
                )
            ok, msg = await self.tasks.cancel_task(args.get("task_id"))
            return ToolResult(output={"stopped": ok, "message": msg}, is_error=not ok)
        if action == "wait":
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
                        raw_ocr = await run_windows_ocr(cap.saved_path, mock_mode=self.config.arknights.mock_mode)
                        payload["ocr"] = compact_ocr_payload(raw_ocr)
                    if include_image and cap.vision_jpeg_bytes:
                        images.append(ImageAttachment(data=cap.vision_jpeg_bytes, mime_type="image/jpeg", label="task_wait_shot"))
                except Exception as exc:
                    payload["screenshot_error"] = str(exc)
            return ToolResult(output=payload, images_for_llm=images)
        return ToolResult(output={"error": f"不支持的 task_manage action: {action}（可选 status/stop/wait）"}, is_error=True)

    def register_tools(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="emulator_control",
                description="统一查询与控制 MuMu 12 模拟器：action='status'（默认只读，返回模拟器/ADB/前台应用/全局资源锁与活动任务/本机时间与定时任务）；action='start' 拉起模拟器与可选指定包名并等 ADB 就绪；action='stop' 安全关闭模拟器。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["status", "start", "stop"],
                            "description": "操作类型：status（默认）、start、stop。",
                        },
                        "launch_game": {"type": "boolean", "description": "action='start' 时是否拉起游戏客户端（默认 true）。"},
                        "package": {"type": "string", "description": "action='start' 时可选指定要拉起的 Android 包名（留空使用默认配置包名）。"},
                        "wait_seconds": {"type": "integer", "description": "action='start' 时等待 ADB 就绪的最长秒数（默认 30，最大 120）。"},
                        "scheduled_task_name": {"type": "string", "description": "action='status' 时可选查询的 Windows 计划任务名（默认使用 arknights.scheduled_task_name 配置；未配置或传空字符串则跳过）。"},
                        "force": {"type": "boolean", "description": "action='stop' 时是否忽略活动任务检测强制关闭模拟器（默认 false）。"},
                    },
                    "required": [],
                },
                handler=self._tool_emulator_control,
            )
        )
        registry.register(
            ToolSpec(
                name="screen_capture",
                description="截取当前模拟器画面（默认 target='emulator'）或 Windows PC 桌面/指定窗口画面（target='desktop'）。默认返回紧凑 OCR 文字与 0~1000 中心坐标及本地截图路径；仅在需要查看无文字图标或核验画面时传 include_image=true。",
                parameters={
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "enum": ["emulator", "desktop"],
                            "description": "截屏目标：emulator（默认，MuMu/ADB 模拟器）或 desktop（Windows PC 桌面/窗口）。",
                        },
                        "window_title": {
                            "type": "string",
                            "description": "target='desktop' 时可选按窗口标题子串截取特定 PC 游戏窗口。",
                        },
                        "list_windows": {
                            "type": "boolean",
                            "description": "target='desktop' 时设为 true 仅列出可见桌面窗口列表而不截屏。",
                        },
                        "include_image": {"type": "boolean", "description": "是否把截图图片回传给 AI 上下文（默认 false）。"},
                        "draw_grid": {"type": "boolean", "description": "include_image=true 时是否绘制 0~1000 归一化坐标网格（默认 true）。"},
                        "include_ocr": {"type": "boolean", "description": "是否运行 Windows 原生 OCR 返回文字坐标（默认 true）。"},
                        "send_to_qq": {"type": "boolean", "description": "是否把干净无网格实时截图直接发给 QQ 用户（默认 false）。"},
                    },
                    "required": [],
                },
                handler=self._tool_screen_capture,
            )
        )
        registry.register(
            ToolSpec(
                name="screen_act",
                description="通过 ADB 操控模拟器屏幕（支持 tap_text / tap / swipe / key；运行中模拟器任务持有资源锁时默认拒绝误点，除非传 force=true）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["tap_text", "tap", "swipe", "key"]},
                        "text": {"type": "string"},
                        "exact": {"type": "boolean"},
                        "occurrence": {"type": "integer"},
                        "offset_x": {"type": "number"},
                        "offset_y": {"type": "number"},
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                        "x1": {"type": "number"},
                        "y1": {"type": "number"},
                        "x2": {"type": "number"},
                        "y2": {"type": "number"},
                        "duration_ms": {"type": "integer"},
                        "key": {"type": "string"},
                        "normalized": {"type": "boolean"},
                        "wait_after_ms": {"type": "integer"},
                        "capture_after": {"type": "boolean"},
                        "include_image": {"type": "boolean"},
                        "force": {"type": "boolean", "description": "是否忽略模拟器资源锁强制点击（默认 false）。"},
                    },
                    "required": [],
                },
                handler=self._tool_screen_act,
            )
        )
        registry.register(
            ToolSpec(
                name="task_manage",
                description="管理全局后台游戏任务与资源锁（支持模拟器与 PC 端多任务）：action='status'（默认）查当前运行任务、实时进度与资源锁；action='stop' 中止指定或全部运行中任务；action='wait' 同步等待任务完成。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["status", "stop", "wait"]},
                        "task_id": {"type": "string", "description": "stop/wait：可选，指定任务 ID；留空作用于当前活动任务。"},
                        "stop_all": {"type": "boolean", "description": "stop：设为 true 时一次性中止所有正在运行的后台任务。"},
                        "timeout_seconds": {"type": "integer", "description": "wait：单次最多等待秒数（默认 45，最大 180）。"},
                        "capture_screenshot": {"type": "boolean", "description": "wait：返回时是否自动截屏并跑 OCR（默认 true）。"},
                        "include_image": {"type": "boolean", "description": "wait：是否一并把截图图片回传给 AI（默认 false）。"},
                    },
                    "required": [],
                },
                handler=self._tool_task_manage,
            )
        )
