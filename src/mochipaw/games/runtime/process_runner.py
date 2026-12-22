from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from mochipaw.bridge.process_utils import terminate_process_tree

logger = logging.getLogger(__name__)


@dataclass
class ExternalProcessResult:
    """Outcome summary of a managed external game automation CLI / EXE run."""

    exit_code: int | None
    duration_seconds: float
    stopped: bool = False
    timed_out: bool = False
    stalled: bool = False
    start_offset: int = 0
    pid: int | None = None
    progress_events: list[str] = field(default_factory=list)


LogLineParser = Callable[[str], str | None]
ProgressCallback = Callable[[str], None]
TerminateFunc = Callable[[asyncio.subprocess.Process], Awaitable[None]]


class ExternalProcessRunner:
    """Reusable async runner for external game automation CLIs/EXEs (MAA.exe, MaaPiCli, PC daily tools).

    Supports:
    - Hard wall-clock timeout (`timeout_seconds`)
    - Progress-aware stall timeout (`stall_timeout_seconds`) across one or more watched log files
    - Incremental log tailing with custom milestone parsing (`log_line_parser` -> `on_progress`)
    - Cooperative cancellation (`cancel_event`) and full Windows process-tree cleanup
    """

    def __init__(
        self,
        cmd: list[str],
        *,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        timeout_seconds: float = 2700.0,
        stall_timeout_seconds: float = 0.0,
        log_file: Path | None = None,
        activity_files: list[Path] | None = None,
        log_tail_interval: float = 2.0,
        log_line_parser: LogLineParser | None = None,
        on_progress: ProgressCallback | None = None,
        on_process_started: Callable[[asyncio.subprocess.Process], None] | None = None,
        terminate_fn: TerminateFunc | None = None,
    ) -> None:
        self.cmd = list(cmd)
        self.cwd = str(cwd) if cwd is not None else None
        self.env = env
        self.timeout_seconds = max(0.05, float(timeout_seconds))
        self.stall_timeout_seconds = max(0.0, float(stall_timeout_seconds))
        self.log_file = Path(log_file) if log_file is not None else None
        watched: list[Path] = []
        if self.log_file is not None:
            watched.append(self.log_file)
        for p in activity_files or []:
            pp = Path(p)
            if pp not in watched:
                watched.append(pp)
        self.activity_files = watched
        self.log_tail_interval = max(0.05, float(log_tail_interval))
        self.log_line_parser = log_line_parser
        self.on_progress = on_progress
        self.on_process_started = on_process_started
        self.terminate_fn = terminate_fn or self._default_terminate

    @staticmethod
    async def _default_terminate(proc: asyncio.subprocess.Process) -> None:
        await terminate_process_tree(proc, graceful_timeout=5.0, taskkill_timeout=10.0, kill_timeout=5.0)

    @staticmethod
    def _file_sig(path: Path) -> tuple[int, int]:
        try:
            st = path.stat()
            return st.st_size, st.st_mtime_ns
        except OSError:
            return (-1, -1)

    def _emit_progress(self, msg: str, events: list[str]) -> None:
        text = str(msg or "").strip()
        if not text:
            return
        if events and events[-1] == text:
            return
        events.append(text)
        if len(events) > 80:
            del events[:-80]
        if self.on_progress is not None:
            try:
                self.on_progress(text)
            except Exception:
                logger.debug("ExternalProcessRunner on_progress callback failed", exc_info=True)

    async def run(self, *, cancel_event: asyncio.Event | None = None) -> ExternalProcessResult:
        t0 = time.monotonic()
        start_offset = 0
        if self.log_file is not None and self.log_file.is_file():
            try:
                start_offset = self.log_file.stat().st_size
            except OSError:
                start_offset = 0

        proc = await asyncio.create_subprocess_exec(*self.cmd, cwd=self.cwd, env=self.env)
        if self.on_process_started is not None:
            try:
                self.on_process_started(proc)
            except Exception:
                logger.debug("ExternalProcessRunner on_process_started failed", exc_info=True)

        progress_events: list[str] = []
        stopped = False
        timed_out = False
        stalled = False
        stalled_event = asyncio.Event()

        async def _tail_loop() -> None:
            offset = start_offset
            carry = ""
            last_activity = time.monotonic()
            prev_sigs = {p: self._file_sig(p) for p in self.activity_files}

            while proc.returncode is None:
                await asyncio.sleep(self.log_tail_interval)
                now = time.monotonic()
                saw_activity = False

                for p in self.activity_files:
                    sig = self._file_sig(p)
                    if sig != prev_sigs.get(p):
                        prev_sigs[p] = sig
                        if sig[0] >= 0:
                            saw_activity = True

                if self.log_file is not None and self.log_file.is_file():
                    try:
                        size = self.log_file.stat().st_size
                        if size < offset:
                            # Log file rotated or truncated
                            offset = 0
                            carry = ""
                        if size > offset:
                            with self.log_file.open("rb") as fh:
                                fh.seek(offset)
                                chunk = fh.read(min(262144, size - offset))
                                offset = fh.tell()
                            if chunk:
                                saw_activity = True
                                decoded = carry + chunk.decode("utf-8", errors="replace")
                                lines = decoded.splitlines(keepends=True)
                                carry = ""
                                if lines and not (lines[-1].endswith("\n") or lines[-1].endswith("\r")):
                                    carry = lines.pop()
                                for raw_ln in lines:
                                    ln = raw_ln.strip()
                                    if not ln:
                                        continue
                                    if self.log_line_parser is not None:
                                        parsed = self.log_line_parser(ln)
                                        if parsed:
                                            self._emit_progress(parsed, progress_events)
                    except OSError:
                        pass

                if saw_activity:
                    last_activity = now
                elif self.stall_timeout_seconds > 0 and (now - last_activity) >= self.stall_timeout_seconds:
                    stalled_event.set()
                    return

        wait_task = asyncio.create_task(proc.wait())
        tasks_to_watch: set[asyncio.Task[object]] = {wait_task}
        cancel_task: asyncio.Task[bool] | None = None
        if cancel_event is not None:
            cancel_task = asyncio.create_task(cancel_event.wait())
            tasks_to_watch.add(cancel_task)
        stall_wait_task: asyncio.Task[bool] | None = None
        tail_task: asyncio.Task[None] | None = None
        if self.activity_files or self.log_file is not None:
            tail_task = asyncio.create_task(_tail_loop())
            if self.stall_timeout_seconds > 0:
                stall_wait_task = asyncio.create_task(stalled_event.wait())
                tasks_to_watch.add(stall_wait_task)

        try:
            done, pending = await asyncio.wait(
                tasks_to_watch,
                timeout=self.timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                timed_out = True
                await self.terminate_fn(proc)
            elif cancel_task is not None and cancel_task in done and cancel_event is not None and cancel_event.is_set():
                stopped = True
                await self.terminate_fn(proc)
            elif stall_wait_task is not None and stall_wait_task in done and stalled_event.is_set():
                stalled = True
                await self.terminate_fn(proc)

            for p in pending:
                p.cancel()
                try:
                    await p
                except (asyncio.CancelledError, Exception):
                    pass
        finally:
            if tail_task is not None and not tail_task.done():
                tail_task.cancel()
                try:
                    await tail_task
                except (asyncio.CancelledError, Exception):
                    pass

        return ExternalProcessResult(
            exit_code=proc.returncode,
            duration_seconds=time.monotonic() - t0,
            stopped=stopped,
            timed_out=timed_out,
            stalled=stalled,
            start_offset=start_offset,
            pid=proc.pid,
            progress_events=progress_events,
        )
