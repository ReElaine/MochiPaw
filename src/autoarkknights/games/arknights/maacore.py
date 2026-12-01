from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from autoarkknights.games.emulator.mumu import is_windows_process_running

logger = logging.getLogger(__name__)

# Official MaaCore C API message IDs
MAA_MSG_NAMES: dict[int, str] = {
    0: "InternalError",
    1: "InitFailed",
    2: "ConnectionInfo",
    3: "AllTasksCompleted",
    4: "AsyncCallInfo",
    10000: "TaskChainError",
    10001: "TaskChainStart",
    10002: "TaskChainCompleted",
    10003: "TaskChainExtraInfo",
    10004: "TaskChainStopped",
    20000: "SubTaskError",
    20001: "SubTaskStart",
    20002: "SubTaskCompleted",
    20003: "SubTaskExtraInfo",
    20004: "SubTaskStopped",
}

INSTANCE_OPTION_TOUCH_MODE = 2


@dataclass
class MaaEvent:
    msg_id: int
    name: str
    details: dict[str, Any]
    raw: str
    timestamp: float = field(default_factory=time.time)


@dataclass
class MaaRunSummary:
    ok: bool
    stopped: bool
    task_types: list[str]
    completed_chains: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    events: list[MaaEvent] = field(default_factory=list)
    duration_seconds: float = 0.0

    def to_compact_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stopped": self.stopped,
            "task_types": self.task_types,
            "completed_chains": self.completed_chains,
            "errors": self.errors,
            "event_count": len(self.events),
            "duration_seconds": round(self.duration_seconds, 2),
        }


EventCallback = Callable[[MaaEvent], Awaitable[None]]


class MaaCoreEngine:
    """Thread-safe Python wrapper over MaaCore.dll with async streaming events and mock support."""

    def __init__(
        self,
        maa_dir: str | Path,
        adb_path: str,
        adb_address: str,
        connect_config: str = "General",
        touch_mode: str = "MiniTouch",
        guard_maa_gui_process: bool = True,
        mock_mode: bool = False,
    ) -> None:
        self.maa_dir = Path(maa_dir)
        self.adb_path = adb_path
        self.adb_address = adb_address
        self.connect_config = connect_config
        self.touch_mode = touch_mode
        self.guard_maa_gui_process = guard_maa_gui_process
        self.mock_mode = mock_mode

        self._dll: Any = None
        self._dll_dir_handle: Any = None
        self._handle: Any = None
        self._callback_ref: Any = None
        self._event_queue: queue.Queue[MaaEvent] = queue.Queue()
        self._lock = threading.Lock()
        self._initialized = False
        self._connected = False

    def check_gui_conflict(self) -> str | None:
        if self.mock_mode or not self.guard_maa_gui_process:
            return None
        if is_windows_process_running("MAA.exe"):
            return "检测到桌面版 MAA.exe 正在运行（可能是定时日常任务正在执行），为避免抢占模拟器，已拒绝同时启动 MaaCore。"
        return None

    def _load_native(self) -> None:
        if self._initialized:
            return
        if os.name != "nt":
            raise RuntimeError("Native MaaCore.dll execution requires Windows (or enable arknights.mock_mode).")
        dll_path = self.maa_dir / "MaaCore.dll"
        if not dll_path.is_file():
            raise FileNotFoundError(f"MaaCore.dll not found at {dll_path}")

        if hasattr(os, "add_dll_directory"):
            self._dll_dir_handle = os.add_dll_directory(str(self.maa_dir))

        dll = ctypes.WinDLL(str(dll_path))

        cb_type = ctypes.WINFUNCTYPE(None, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p)
        dll.AsstSetUserDir.argtypes = [ctypes.c_char_p]
        dll.AsstSetUserDir.restype = ctypes.c_uint8
        dll.AsstLoadResource.argtypes = [ctypes.c_char_p]
        dll.AsstLoadResource.restype = ctypes.c_uint8
        dll.AsstCreateEx.argtypes = [cb_type, ctypes.c_void_p]
        dll.AsstCreateEx.restype = ctypes.c_void_p
        dll.AsstConnect.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
        dll.AsstConnect.restype = ctypes.c_uint8
        dll.AsstSetInstanceOption.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        dll.AsstSetInstanceOption.restype = ctypes.c_uint8
        dll.AsstAppendTask.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        dll.AsstAppendTask.restype = ctypes.c_int
        dll.AsstStart.argtypes = [ctypes.c_void_p]
        dll.AsstStart.restype = ctypes.c_uint8
        dll.AsstStop.argtypes = [ctypes.c_void_p]
        dll.AsstStop.restype = ctypes.c_uint8
        dll.AsstRunning.argtypes = [ctypes.c_void_p]
        dll.AsstRunning.restype = ctypes.c_uint8
        dll.AsstDestroy.argtypes = [ctypes.c_void_p]
        dll.AsstDestroy.restype = None

        def _on_callback(msg_id: int, details_ptr: bytes | None, _custom: Any) -> None:
            raw = details_ptr.decode("utf-8", errors="replace") if details_ptr else ""
            try:
                parsed = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            evt = MaaEvent(
                msg_id=int(msg_id),
                name=MAA_MSG_NAMES.get(int(msg_id), f"Msg_{msg_id}"),
                details=parsed if isinstance(parsed, dict) else {"value": parsed},
                raw=raw,
            )
            self._event_queue.put(evt)

        self._callback_ref = cb_type(_on_callback)
        maa_dir_bytes = str(self.maa_dir).encode("utf-8")

        dll.AsstSetUserDir(maa_dir_bytes)
        if not dll.AsstLoadResource(maa_dir_bytes):
            raise RuntimeError(f"AsstLoadResource failed for directory: {self.maa_dir}")

        handle = dll.AsstCreateEx(self._callback_ref, None)
        if not handle:
            raise RuntimeError("AsstCreateEx returned NULL handle.")

        if self.touch_mode:
            dll.AsstSetInstanceOption(handle, INSTANCE_OPTION_TOUCH_MODE, self.touch_mode.encode("utf-8"))

        self._dll = dll
        self._handle = handle
        self._initialized = True

    def _ensure_connected_native(self) -> None:
        self._load_native()
        if self._connected:
            return
        ok = self._dll.AsstConnect(
            self._handle,
            self.adb_path.encode("utf-8"),
            self.adb_address.encode("utf-8"),
            self.connect_config.encode("utf-8"),
        )
        if not ok:
            raise RuntimeError(
                f"MaaCore AsstConnect failed (adb={self.adb_path}, address={self.adb_address}, config={self.connect_config})"
            )
        self._connected = True

    def stop_now(self) -> None:
        """Immediately request MaaCore to stop any running tasks."""
        if self.mock_mode:
            return
        if self._dll and self._handle:
            try:
                self._dll.AsstStop(self._handle)
            except Exception as exc:
                logger.warning("AsstStop failed: %s", exc)

    def destroy(self) -> None:
        with self._lock:
            if self._dll and self._handle:
                try:
                    self._dll.AsstStop(self._handle)
                    self._dll.AsstDestroy(self._handle)
                except Exception:
                    pass
            self._handle = None
            self._initialized = False
            self._connected = False
            if self._dll_dir_handle is not None:
                try:
                    self._dll_dir_handle.close()
                except Exception:
                    pass
                self._dll_dir_handle = None

    async def run_tasks(
        self,
        tasks: list[tuple[str, dict[str, Any]]],
        on_event: EventCallback | None = None,
        cancel_event: asyncio.Event | None = None,
        timeout_seconds: float = 1800.0,
    ) -> MaaRunSummary:
        """Execute a sequence of MAA tasks and stream events back to the caller."""
        if not tasks:
            return MaaRunSummary(ok=True, stopped=False, task_types=[], errors=[])

        conflict = self.check_gui_conflict()
        if conflict:
            raise RuntimeError(conflict)

        if self.mock_mode:
            return await self._run_mock(tasks, on_event=on_event, cancel_event=cancel_event)

        return await self._run_native(
            tasks,
            on_event=on_event,
            cancel_event=cancel_event,
            timeout_seconds=timeout_seconds,
        )

    async def _run_mock(
        self,
        tasks: list[tuple[str, dict[str, Any]]],
        on_event: EventCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> MaaRunSummary:
        t0 = time.monotonic()
        task_types = [t[0] for t in tasks]
        summary = MaaRunSummary(ok=True, stopped=False, task_types=task_types)

        async def _emit(msg_id: int, details: dict[str, Any]) -> None:
            evt = MaaEvent(
                msg_id=msg_id,
                name=MAA_MSG_NAMES.get(msg_id, f"Msg_{msg_id}"),
                details=details,
                raw=json.dumps(details, ensure_ascii=False),
            )
            summary.events.append(evt)
            if on_event is not None:
                await on_event(evt)

        for task_type, params in tasks:
            if cancel_event and cancel_event.is_set():
                summary.stopped = True
                summary.ok = False
                await _emit(10004, {"taskchain": task_type, "mock": True})
                break

            await _emit(10001, {"taskchain": task_type, "params": params, "mock": True})
            await asyncio.sleep(0.15)

            if cancel_event and cancel_event.is_set():
                summary.stopped = True
                summary.ok = False
                await _emit(10004, {"taskchain": task_type, "mock": True})
                break

            await _emit(10002, {"taskchain": task_type, "mock": True})
            summary.completed_chains.append(task_type)

        if not summary.stopped:
            await _emit(3, {"mock": True})

        summary.duration_seconds = time.monotonic() - t0
        return summary

    async def _run_native(
        self,
        tasks: list[tuple[str, dict[str, Any]]],
        on_event: EventCallback | None = None,
        cancel_event: asyncio.Event | None = None,
        timeout_seconds: float = 1800.0,
    ) -> MaaRunSummary:
        t0 = time.monotonic()
        task_types = [t[0] for t in tasks]
        summary = MaaRunSummary(ok=True, stopped=False, task_types=task_types)

        def _prepare_and_start() -> None:
            with self._lock:
                self._ensure_connected_native()
                if self._dll.AsstRunning(self._handle):
                    raise RuntimeError("MaaCore is already running another task.")
                # Drain stale events
                while not self._event_queue.empty():
                    try:
                        self._event_queue.get_nowait()
                    except queue.Empty:
                        break
                for task_type, params in tasks:
                    payload = json.dumps(params, ensure_ascii=False)
                    tid = self._dll.AsstAppendTask(
                        self._handle,
                        task_type.encode("utf-8"),
                        payload.encode("utf-8"),
                    )
                    if tid <= 0:
                        raise RuntimeError(f"AsstAppendTask failed for task '{task_type}'")
                if not self._dll.AsstStart(self._handle):
                    raise RuntimeError("AsstStart returned false.")

        await asyncio.to_thread(_prepare_and_start)

        stop_requested = False
        while True:
            if cancel_event and cancel_event.is_set() and not stop_requested:
                stop_requested = True
                summary.stopped = True
                await asyncio.to_thread(self.stop_now)

            if time.monotonic() - t0 > timeout_seconds and not stop_requested:
                stop_requested = True
                summary.stopped = True
                summary.ok = False
                summary.errors.append(f"MaaCore task timed out after {timeout_seconds:.0f}s")
                await asyncio.to_thread(self.stop_now)

            # Drain events
            all_done = False
            while True:
                try:
                    evt = self._event_queue.get_nowait()
                except queue.Empty:
                    break

                if evt.msg_id != 20001:  # Filter noisy SubTaskStart
                    summary.events.append(evt)
                if evt.msg_id == 10002:
                    chain = str(evt.details.get("taskchain", ""))
                    if chain:
                        summary.completed_chains.append(chain)
                elif evt.msg_id in (0, 1, 10000, 20000):
                    summary.ok = False
                    chain = evt.details.get("taskchain") or evt.details.get("what") or evt.name
                    summary.errors.append(f"{evt.name}: {chain} ({evt.raw[:180]})")
                elif evt.msg_id == 10004:
                    summary.stopped = True
                elif evt.msg_id == 3:
                    all_done = True

                if on_event is not None and evt.msg_id != 20001:
                    await on_event(evt)

            running = await asyncio.to_thread(lambda: bool(self._dll and self._handle and self._dll.AsstRunning(self._handle)))
            if all_done or not running:
                # One final drain after running becomes False
                while True:
                    try:
                        evt = self._event_queue.get_nowait()
                    except queue.Empty:
                        break
                    if evt.msg_id != 20001:
                        summary.events.append(evt)
                    if evt.msg_id in (0, 1, 10000, 20000):
                        summary.ok = False
                        summary.errors.append(f"{evt.name}: {evt.raw[:180]}")
                    if on_event is not None and evt.msg_id != 20001:
                        await on_event(evt)
                break

            await asyncio.sleep(0.35)

        if summary.stopped:
            summary.ok = False
        summary.duration_seconds = time.monotonic() - t0
        return summary
