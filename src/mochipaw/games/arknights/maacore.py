from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from mochipaw.games.emulator.mumu import is_windows_process_running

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


def _load_maa_resources_native(dll: Any, maa_dir: Path) -> list[Path]:
    """Load base MAA resource and (when present) hot-updated cache/resource matching official MAA GUI."""
    loaded: list[Path] = []
    maa_dir_bytes = str(maa_dir).encode("utf-8")
    if not dll.AsstLoadResource(maa_dir_bytes):
        raise RuntimeError(f"AsstLoadResource failed for directory: {maa_dir}")
    loaded.append(maa_dir)

    cache_dir = maa_dir / "cache"
    if (cache_dir / "resource").is_dir():
        if dll.AsstLoadResource(str(cache_dir).encode("utf-8")):
            logger.info("Loaded MAA hot-update cache resource from %s", cache_dir)
            loaded.append(cache_dir)
        else:
            logger.warning("AsstLoadResource returned false for cache directory: %s", cache_dir)
    return loaded


async def _run_mock_tasks(
    tasks: list[tuple[str, dict[str, Any]]],
    *,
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


class MaaCoreEngine:
    """Parent-process MaaCore orchestrator: runs MaaCore.dll strictly in isolated worker subprocesses (or mock mode).

    Never loads MaaCore.dll inside the resident server process so DLL handles are always released on task exit,
    enabling zero-downtime MAA updates.
    """

    def __init__(
        self,
        maa_dir: str | Path,
        adb_path: str,
        adb_address: str,
        connect_config: str = "General",
        touch_mode: str = "MiniTouch",
        guard_maa_gui_process: bool = True,
        mock_mode: bool = False,
        isolate_process: bool = True,  # Kept for constructor compatibility; worker isolation is always used
    ) -> None:
        del isolate_process
        self.maa_dir = Path(maa_dir)
        self.adb_path = adb_path
        self.adb_address = adb_address
        self.connect_config = connect_config
        self.touch_mode = touch_mode
        self.guard_maa_gui_process = guard_maa_gui_process
        self.mock_mode = mock_mode
        self.isolate_process = True

        self._active_worker: asyncio.subprocess.Process | None = None
        self._worker_stop_requested: bool = False

    def check_gui_conflict(self) -> str | None:
        if self.mock_mode or not self.guard_maa_gui_process:
            return None
        if is_windows_process_running("MAA.exe"):
            return "检测到桌面版 MAA.exe 正在运行（可能是定时日常任务正在执行），为避免抢占模拟器，已拒绝同时启动 MaaCore。"
        return None

    def stop_now(self) -> None:
        """Immediately request the active isolated MaaCore worker subprocess to stop."""
        if self._active_worker is not None and self._active_worker.returncode is None:
            self._worker_stop_requested = True
            stdin = self._active_worker.stdin
            if stdin is not None and not stdin.is_closing():
                try:
                    stdin.write(b'{"cmd":"stop"}\n')
                except Exception as exc:
                    logger.warning("Failed to write stop command to MaaCore worker: %s", exc)

    def destroy(self) -> None:
        worker = self._active_worker
        if worker is not None and worker.returncode is None:
            try:
                worker.terminate()
            except Exception:
                pass
        self._active_worker = None

    async def run_tasks(
        self,
        tasks: list[tuple[str, dict[str, Any]]],
        on_event: EventCallback | None = None,
        cancel_event: asyncio.Event | None = None,
        timeout_seconds: float = 1800.0,
    ) -> MaaRunSummary:
        """Execute a sequence of MAA tasks in mock mode or an isolated worker subprocess."""
        if not tasks:
            return MaaRunSummary(ok=True, stopped=False, task_types=[], errors=[])

        conflict = self.check_gui_conflict()
        if conflict:
            raise RuntimeError(conflict)

        if self.mock_mode:
            return await _run_mock_tasks(tasks, on_event=on_event, cancel_event=cancel_event)

        return await self._run_in_worker(
            tasks,
            on_event=on_event,
            cancel_event=cancel_event,
            timeout_seconds=timeout_seconds,
        )

    def _build_worker_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        src_root = str(Path(__file__).resolve().parents[3])
        existing_pp = env.get("PYTHONPATH", "")
        parts = [p for p in existing_pp.split(os.pathsep) if p]
        if src_root not in parts:
            parts.insert(0, src_root)
            env["PYTHONPATH"] = os.pathsep.join(parts)
        return env

    async def _run_in_worker(
        self,
        tasks: list[tuple[str, dict[str, Any]]],
        on_event: EventCallback | None = None,
        cancel_event: asyncio.Event | None = None,
        timeout_seconds: float = 1800.0,
        worker_mock_mode: bool = False,
    ) -> MaaRunSummary:
        """Run MaaCore.dll inside a short-lived isolated subprocess so the DLL is released immediately on exit."""
        t0 = time.monotonic()
        task_types = [t[0] for t in tasks]
        cmd = [sys.executable, "-m", "mochipaw.games.arknights.maacore", "--worker"]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._build_worker_env(),
            limit=4 * 1024 * 1024,
        )
        self._active_worker = proc
        self._worker_stop_requested = False

        stderr_lines: list[str] = []

        async def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                while True:
                    raw = await proc.stderr.readline()
                    if not raw:
                        break
                    ln = raw.decode("utf-8", errors="replace").rstrip()
                    if ln:
                        stderr_lines.append(ln)
                        if len(stderr_lines) > 25:
                            stderr_lines[:] = stderr_lines[-25:]
                        logger.debug("[maa-worker stderr] %s", ln)
            except (asyncio.CancelledError, Exception):
                pass

        async def _watch_cancel() -> None:
            if cancel_event is None:
                return
            try:
                await cancel_event.wait()
                if proc.returncode is None and not self._worker_stop_requested:
                    self._worker_stop_requested = True
                    if proc.stdin is not None and not proc.stdin.is_closing():
                        proc.stdin.write(b'{"cmd":"stop"}\n')
                        await proc.stdin.drain()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=8.0)
                    except asyncio.TimeoutError:
                        if proc.returncode is None:
                            proc.terminate()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("MaaCore worker cancel watcher error: %s", exc)

        stderr_task = asyncio.create_task(_drain_stderr(), name="maa:worker_stderr")
        cancel_task = asyncio.create_task(_watch_cancel(), name="maa:worker_cancel")

        summary_result: MaaRunSummary | None = None
        worker_error: str | None = None
        streamed_events: list[MaaEvent] = []

        try:
            assert proc.stdin is not None and proc.stdout is not None
            job = {
                "cmd": "start",
                "maa_dir": str(self.maa_dir),
                "adb_path": self.adb_path,
                "adb_address": self.adb_address,
                "connect_config": self.connect_config,
                "touch_mode": self.touch_mode,
                "mock_mode": bool(worker_mock_mode),
                "tasks": [[tt, params] for tt, params in tasks],
                "timeout_seconds": float(timeout_seconds),
            }
            proc.stdin.write((json.dumps(job, ensure_ascii=True) + "\n").encode("utf-8"))
            await proc.stdin.drain()

            deadline = t0 + float(timeout_seconds) + 30.0
            while True:
                remaining = max(1.0, deadline - time.monotonic())
                try:
                    raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                except asyncio.TimeoutError:
                    self.stop_now()
                    raise RuntimeError(f"MaaCore worker timed out after {timeout_seconds:.0f}s")
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("[maa-worker stdout] %s", line[:200])
                    continue
                mtype = msg.get("type")
                if mtype == "event":
                    evt = MaaEvent(
                        msg_id=int(msg.get("msg_id") or 0),
                        name=str(msg.get("name") or ""),
                        details=msg.get("details") if isinstance(msg.get("details"), dict) else {},
                        raw=str(msg.get("raw") or ""),
                        timestamp=float(msg.get("timestamp") or time.time()),
                    )
                    streamed_events.append(evt)
                    if on_event is not None:
                        await on_event(evt)
                elif mtype == "summary":
                    summary_result = MaaRunSummary(
                        ok=bool(msg.get("ok", False)),
                        stopped=bool(msg.get("stopped", False)),
                        task_types=list(msg.get("task_types") or task_types),
                        completed_chains=list(msg.get("completed_chains") or []),
                        errors=list(msg.get("errors") or []),
                        events=streamed_events,
                        duration_seconds=float(msg.get("duration_seconds") or (time.monotonic() - t0)),
                    )
                    break
                elif mtype == "error":
                    worker_error = str(msg.get("error") or "Unknown MaaCore worker error")
                    break

            try:
                await asyncio.wait_for(proc.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
        finally:
            cancel_task.cancel()
            try:
                await cancel_task
            except (asyncio.CancelledError, Exception):
                pass
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            if self._active_worker is proc:
                self._active_worker = None

        if worker_error:
            raise RuntimeError(worker_error)
        if summary_result is not None:
            return summary_result
        if self._worker_stop_requested or (cancel_event is not None and cancel_event.is_set()):
            return MaaRunSummary(
                ok=False,
                stopped=True,
                task_types=task_types,
                events=streamed_events,
                duration_seconds=time.monotonic() - t0,
            )
        tail = " | ".join(stderr_lines[-5:])
        raise RuntimeError(f"MaaCore worker exited unexpectedly (code={proc.returncode}): {tail}")


class _NativeMaaCoreWorker:
    """Subprocess-only ctypes runtime that loads MaaCore.dll exclusively inside `--worker`."""

    def __init__(
        self,
        *,
        maa_dir: str | Path,
        adb_path: str,
        adb_address: str,
        connect_config: str = "General",
        touch_mode: str = "MiniTouch",
    ) -> None:
        self.maa_dir = Path(maa_dir)
        self.adb_path = adb_path
        self.adb_address = adb_address
        self.connect_config = connect_config
        self.touch_mode = touch_mode
        self._dll: Any = None
        self._dll_dir_handle: Any = None
        self._handle: Any = None
        self._callback_ref: Any = None
        self._event_queue: queue.Queue[MaaEvent] = queue.Queue()
        self._lock = threading.Lock()
        self._initialized = False
        self._connected = False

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
        dll.AsstSetUserDir(str(self.maa_dir).encode("utf-8"))
        _load_maa_resources_native(dll, self.maa_dir)

        handle = dll.AsstCreateEx(self._callback_ref, None)
        if not handle:
            raise RuntimeError("AsstCreateEx returned NULL handle.")
        if self.touch_mode:
            dll.AsstSetInstanceOption(handle, INSTANCE_OPTION_TOUCH_MODE, self.touch_mode.encode("utf-8"))

        self._dll = dll
        self._handle = handle
        self._initialized = True

    def _ensure_connected(self) -> None:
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

    async def run(
        self,
        tasks: list[tuple[str, dict[str, Any]]],
        *,
        on_event: EventCallback | None = None,
        cancel_event: asyncio.Event | None = None,
        timeout_seconds: float = 1800.0,
    ) -> MaaRunSummary:
        t0 = time.monotonic()
        task_types = [t[0] for t in tasks]
        summary = MaaRunSummary(ok=True, stopped=False, task_types=task_types)

        def _prepare_and_start() -> None:
            with self._lock:
                self._ensure_connected()
                if self._dll.AsstRunning(self._handle):
                    raise RuntimeError("MaaCore is already running another task.")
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

            all_done = False
            while True:
                try:
                    evt = self._event_queue.get_nowait()
                except queue.Empty:
                    break

                if evt.msg_id != 20001:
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


def _worker_emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
    sys.stdout.flush()


async def _run_worker_main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    raw = sys.stdin.readline()
    if not raw or not raw.strip():
        _worker_emit({"type": "error", "error": "MaaCore worker received empty job payload."})
        return 1
    try:
        job = json.loads(raw)
    except Exception as exc:
        _worker_emit({"type": "error", "error": f"Invalid MaaCore worker job JSON: {exc}"})
        return 1

    tasks: list[tuple[str, dict[str, Any]]] = [
        (str(item[0]), item[1] if isinstance(item[1], dict) else {})
        for item in (job.get("tasks") or [])
    ]
    timeout_seconds = float(job.get("timeout_seconds") or 1800.0)
    cancel_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    worker: _NativeMaaCoreWorker | None = None
    if not bool(job.get("mock_mode", False)):
        worker = _NativeMaaCoreWorker(
            maa_dir=job["maa_dir"],
            adb_path=job["adb_path"],
            adb_address=job["adb_address"],
            connect_config=str(job.get("connect_config") or "General"),
            touch_mode=str(job.get("touch_mode") or "MiniTouch"),
        )

    def _stdin_stop_listener() -> None:
        try:
            for line in sys.stdin:
                s = line.strip()
                if not s:
                    continue
                try:
                    cmd_obj = json.loads(s)
                except Exception:
                    continue
                if isinstance(cmd_obj, dict) and cmd_obj.get("cmd") == "stop":
                    loop.call_soon_threadsafe(cancel_event.set)
                    if worker is not None:
                        worker.stop_now()
                    break
        except Exception:
            pass

    threading.Thread(target=_stdin_stop_listener, daemon=True, name="maa:worker_stdin").start()

    async def _on_event(evt: MaaEvent) -> None:
        _worker_emit(
            {
                "type": "event",
                "msg_id": evt.msg_id,
                "name": evt.name,
                "details": evt.details,
                "raw": evt.raw,
                "timestamp": evt.timestamp,
            }
        )

    try:
        if worker is None:
            summary = await _run_mock_tasks(tasks, on_event=_on_event, cancel_event=cancel_event)
        else:
            summary = await worker.run(
                tasks,
                on_event=_on_event,
                cancel_event=cancel_event,
                timeout_seconds=timeout_seconds,
            )
        _worker_emit(
            {
                "type": "summary",
                "ok": summary.ok,
                "stopped": summary.stopped,
                "task_types": summary.task_types,
                "completed_chains": summary.completed_chains,
                "errors": summary.errors,
                "duration_seconds": summary.duration_seconds,
            }
        )
        return 0
    except Exception as exc:
        _worker_emit({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
        return 1
    finally:
        if worker is not None:
            worker.destroy()


if __name__ == "__main__":
    if "--worker" in sys.argv:
        sys.exit(asyncio.run(_run_worker_main()))
