from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable

from mochipaw.core.types import SessionContext

logger = logging.getLogger(__name__)


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class TaskRecord:
    task_id: str
    name: str
    session_id: str
    status: TaskStatus = TaskStatus.PENDING
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    result_summary: str = ""
    error: str = ""
    progress_log: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    resource_locks: list[str] = field(default_factory=list)

    def add_progress(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.progress_log.append(f"[{stamp}] {msg}")
        if len(self.progress_log) > 40:
            self.progress_log = self.progress_log[-40:]

    def to_dict(self) -> dict[str, Any]:
        elapsed: float | None = None
        if self.started_at is not None:
            end = self.finished_at if self.finished_at is not None else time.time()
            elapsed = round(end - self.started_at, 2)
        out: dict[str, Any] = {
            "task_id": self.task_id,
            "name": self.name,
            "session_id": self.session_id,
            "status": self.status.value,
            "elapsed_seconds": elapsed,
            "result_summary": self.result_summary,
            "error": self.error,
            "recent_progress": self.progress_log[-8:],
        }
        if self.resource_locks:
            out["resource_locks"] = list(self.resource_locks)
        if self.metadata:
            out["metadata"] = dict(self.metadata)
        return out

    def to_history_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "name": self.name,
            "session_id": self.session_id,
            "status": self.status.value,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result_summary": self.result_summary,
            "error": self.error,
            "progress_log": list(self.progress_log[-10:]),
            "resource_locks": list(self.resource_locks),
            "metadata": dict(self.metadata) if self.metadata else {},
        }

    @classmethod
    def from_history_dict(cls, data: dict[str, Any]) -> TaskRecord | None:
        tid = str(data.get("task_id") or "").strip()
        name = str(data.get("name") or "").strip()
        if not tid or not name:
            return None
        raw_status = str(data.get("status") or TaskStatus.SUCCEEDED.value).strip().lower()
        try:
            status = TaskStatus(raw_status)
        except ValueError:
            status = TaskStatus.FAILED
        # Persisted records are historical finished runs; never resurrect as running
        if status in (TaskStatus.PENDING, TaskStatus.RUNNING):
            status = TaskStatus.CANCELLED
        return cls(
            task_id=tid,
            name=name,
            session_id=str(data.get("session_id") or "restored"),
            status=status,
            created_at=float(data.get("created_at") or time.time()),
            started_at=float(data["started_at"]) if data.get("started_at") is not None else None,
            finished_at=float(data["finished_at"]) if data.get("finished_at") is not None else None,
            result_summary=str(data.get("result_summary") or ""),
            error=str(data.get("error") or ""),
            progress_log=[str(x) for x in (data.get("progress_log") or []) if isinstance(x, str)][-10:],
            metadata=dict(data.get("metadata")) if isinstance(data.get("metadata"), dict) else {},
            resource_locks=[str(x) for x in (data.get("resource_locks") or []) if isinstance(x, str)],
        )


TaskRunner = Callable[[TaskRecord, asyncio.Event], Awaitable[str]]
CancelHook = Callable[[], None]
TaskCompletionListener = Callable[[TaskRecord, bool], Awaitable[None]]

_TASK_ID_SEQ_RE = re.compile(r"^t_(\d+)$")


class TaskManager:
    """Manages long-running asynchronous game automation tasks with exclusivity, cancellation, and optional history persistence."""

    def __init__(
        self,
        *,
        history_file: Path | str | None = None,
        max_history: int = 100,
    ) -> None:
        self._seq = 0
        self._records: dict[str, TaskRecord] = {}
        self._order: list[str] = []
        self._active_exclusive_id: str | None = None
        self._resource_holders: dict[str, str] = {}  # lock_name -> task_id
        self._async_tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._cancel_hooks: dict[str, CancelHook] = {}
        self._active_waiters: dict[str, int] = {}
        self._observed_finished: set[str] = set()
        self._completion_listeners: list[TaskCompletionListener] = []
        self._history_path: Path | None = Path(history_file) if history_file else None
        self._max_history: int = max(10, int(max_history))
        self._history_lines_written: int = 0
        if self._history_path is not None:
            self._load_history()

    def _load_history(self) -> None:
        if self._history_path is None or not self._history_path.is_file():
            return
        loaded: list[TaskRecord] = []
        try:
            raw_lines = self._history_path.read_text(encoding="utf-8", errors="replace").splitlines()
            self._history_lines_written = len(raw_lines)
            for line in raw_lines[-self._max_history :]:
                st = line.strip()
                if not st:
                    continue
                try:
                    obj = json.loads(st)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    rec = TaskRecord.from_history_dict(obj)
                    if rec is not None:
                        loaded.append(rec)
        except OSError as exc:
            logger.warning("Failed to load task history from %s: %s", self._history_path, exc)
            return

        for rec in loaded[-self._max_history :]:
            self._records[rec.task_id] = rec
            if rec.task_id not in self._order:
                self._order.append(rec.task_id)
            m = _TASK_ID_SEQ_RE.match(rec.task_id)
            if m:
                self._seq = max(self._seq, int(m.group(1)))

    def _persist_history_record(self, record: TaskRecord) -> None:
        if self._history_path is None:
            return
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record.to_history_dict(), ensure_ascii=False, default=str) + "\n"
            with self._history_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            self._history_lines_written += 1
            if self._history_lines_written > self._max_history * 2:
                self._compact_history_file()
        except OSError as exc:
            logger.warning("Failed to persist task history to %s: %s", self._history_path, exc)

    def _compact_history_file(self) -> None:
        if self._history_path is None:
            return
        finished = [
            self._records[tid]
            for tid in self._order
            if tid in self._records
            and self._records[tid].status not in (TaskStatus.PENDING, TaskStatus.RUNNING)
        ][-self._max_history :]
        tmp = self._history_path.with_suffix(".jsonl.tmp")
        content = "".join(json.dumps(r.to_history_dict(), ensure_ascii=False, default=str) + "\n" for r in finished)
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, self._history_path)
        self._history_lines_written = len(finished)

    @staticmethod
    def _normalize_locks(
        *,
        exclusive: bool,
        locks: list[str] | tuple[str, ...] | None,
    ) -> list[str]:
        if locks is not None:
            out: list[str] = []
            for raw in locks:
                lk = str(raw or "").strip()
                if lk and lk not in out:
                    out.append(lk)
            return out
        return ["device:default"] if exclusive else []

    def _prune_stale_locks(self) -> None:
        for lk, tid in list(self._resource_holders.items()):
            rec = self._records.get(tid)
            if rec is None or rec.status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
                self._resource_holders.pop(lk, None)

    def active_locks(self) -> dict[str, str]:
        self._prune_stale_locks()
        return dict(self._resource_holders)

    def check_lock_conflict(self, locks: list[str] | tuple[str, ...]) -> tuple[str, TaskRecord] | None:
        """Return `(conflicting_lock, holder_record)` if any requested resource lock is currently held."""
        self._prune_stale_locks()
        requested = [str(x or "").strip() for x in locks if str(x or "").strip()]
        if not requested:
            return None
        global_tid = self._resource_holders.get("global")
        if global_tid:
            rec = self._records.get(global_tid)
            if rec is not None and rec.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
                return "global", rec
        if "global" in requested:
            for lk, tid in self._resource_holders.items():
                rec = self._records.get(tid)
                if rec is not None and rec.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
                    return lk, rec
        for lk in requested:
            tid = self._resource_holders.get(lk)
            if tid:
                rec = self._records.get(tid)
                if rec is not None and rec.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
                    return lk, rec
        return None

    def active_tasks(self) -> list[TaskRecord]:
        out: list[TaskRecord] = []
        for tid in reversed(self._order):
            rec = self._records.get(tid)
            if rec is not None and rec.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
                out.append(rec)
        return out

    def add_completion_listener(self, listener: TaskCompletionListener) -> None:
        """Register an async callback invoked as listener(record, awaited_by_waiter) when any task finishes."""
        if listener not in self._completion_listeners:
            self._completion_listeners.append(listener)

    def is_task_awaited(self, task_id: str) -> bool:
        return self._active_waiters.get(task_id, 0) > 0

    def was_finished_observed_by_waiter(self, task_id: str) -> bool:
        return task_id in self._observed_finished

    def active_task(self) -> TaskRecord | None:
        if self._active_exclusive_id is not None:
            rec = self._records.get(self._active_exclusive_id)
            if rec and rec.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
                return rec
        running = self.active_tasks()
        return running[0] if running else None

    def get(self, task_id: str) -> TaskRecord | None:
        return self._records.get(task_id)

    def list_recent(self, limit: int = 5) -> list[dict[str, Any]]:
        ids = self._order[-max(1, limit) :]
        return [self._records[tid].to_dict() for tid in reversed(ids) if tid in self._records]

    def start_background_task(
        self,
        name: str,
        runner: TaskRunner,
        ctx: SessionContext,
        exclusive: bool = True,
        on_cancel_hook: CancelHook | None = None,
        locks: list[str] | tuple[str, ...] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TaskRecord:
        norm_locks = self._normalize_locks(exclusive=exclusive, locks=locks)
        if norm_locks:
            conflict = self.check_lock_conflict(norm_locks)
            if conflict is not None:
                lk, current = conflict
                raise RuntimeError(
                    f"已有独占任务正在占用资源 [{lk}]：{current.task_id} ({current.name})。请先等待完成或发送 /stop 中止。"
                )

        self._seq += 1
        task_id = f"t_{self._seq:04d}"
        init_meta: dict[str, Any] = {}
        if isinstance(ctx.metadata, dict) and ctx.metadata:
            init_meta.update(ctx.metadata)
        if isinstance(metadata, dict) and metadata:
            init_meta.update(metadata)
        record = TaskRecord(
            task_id=task_id,
            name=name,
            session_id=ctx.session_id,
            metadata=init_meta,
            resource_locks=list(norm_locks),
        )
        self._records[task_id] = record
        self._order.append(task_id)
        if len(self._order) > self._max_history:
            old_id = self._order.pop(0)
            old_rec = self._records.get(old_id)
            if old_id != self._active_exclusive_id and (
                old_rec is None or old_rec.status not in (TaskStatus.PENDING, TaskStatus.RUNNING)
            ):
                self._records.pop(old_id, None)

        cancel_event = asyncio.Event()
        self._cancel_events[task_id] = cancel_event
        if on_cancel_hook is not None:
            self._cancel_hooks[task_id] = on_cancel_hook
        for lk in norm_locks:
            self._resource_holders[lk] = task_id
        if norm_locks:
            self._active_exclusive_id = task_id

        async def _wrapper() -> None:
            record.status = TaskStatus.RUNNING
            record.started_at = time.time()
            record.add_progress("任务启动")
            try:
                summary = await runner(record, cancel_event)
                if cancel_event.is_set():
                    record.status = TaskStatus.CANCELLED
                    record.result_summary = summary or "任务已取消"
                    record.add_progress("任务已取消")
                else:
                    record.status = TaskStatus.SUCCEEDED
                    record.result_summary = summary or "任务完成"
                    record.add_progress("任务完成")
            except asyncio.CancelledError:
                record.status = TaskStatus.CANCELLED
                record.result_summary = "任务已取消"
                record.add_progress("任务被中止")
            except Exception as exc:
                logger.exception("Background task %s (%s) failed", task_id, name)
                record.status = TaskStatus.FAILED
                record.error = f"{type(exc).__name__}: {exc}"
                record.add_progress(f"任务异常: {record.error}")
                try:
                    await ctx.notify(f"❌ 后台任务 [{task_id}] {name} 执行失败：{record.error}")
                except Exception:
                    pass
            finally:
                record.finished_at = time.time()
                awaited = self._active_waiters.get(task_id, 0) > 0
                for lk in list(self._resource_holders.keys()):
                    if self._resource_holders.get(lk) == task_id:
                        self._resource_holders.pop(lk, None)
                if self._active_exclusive_id == task_id:
                    remaining_locked = [
                        rec.task_id
                        for rec in self.active_tasks()
                        if rec.task_id != task_id and rec.resource_locks
                    ]
                    self._active_exclusive_id = remaining_locked[0] if remaining_locked else None
                self._async_tasks.pop(task_id, None)
                self._cancel_events.pop(task_id, None)
                self._cancel_hooks.pop(task_id, None)
                self._persist_history_record(record)
                if self._completion_listeners:
                    for listener in list(self._completion_listeners):
                        async def _dispatch(cb: TaskCompletionListener = listener, rec: TaskRecord = record, aw: bool = awaited) -> None:
                            try:
                                await cb(rec, aw)
                            except Exception:
                                logger.exception("Task completion listener failed for %s", rec.task_id)

                        asyncio.create_task(_dispatch(), name=f"mochipaw:done:{task_id}")

        task = asyncio.create_task(_wrapper(), name=f"mochipaw:{task_id}")
        self._async_tasks[task_id] = task
        return record

    async def wait_for_task(
        self,
        task_id: str | None = None,
        timeout_seconds: float = 45.0,
    ) -> tuple[TaskRecord | None, bool]:
        """Wait up to timeout_seconds for a background task to finish without cancelling it."""
        target_id = task_id or self._active_exclusive_id
        if not target_id:
            active_list = self.active_tasks()
            if active_list:
                target_id = active_list[0].task_id
        if not target_id:
            if self._order:
                last = self._records.get(self._order[-1])
                return last, True
            return None, True

        rec = self._records.get(target_id)
        if rec is None:
            return None, False
        if rec.status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
            self._observed_finished.add(target_id)
            return rec, True

        atask = self._async_tasks.get(target_id)
        if atask is None or atask.done():
            self._observed_finished.add(target_id)
            return rec, True

        self._active_waiters[target_id] = self._active_waiters.get(target_id, 0) + 1
        try:
            await asyncio.wait_for(asyncio.shield(atask), timeout=max(1.0, float(timeout_seconds)))
            self._observed_finished.add(target_id)
            return rec, True
        except asyncio.TimeoutError:
            return rec, False
        finally:
            remaining = self._active_waiters.get(target_id, 1) - 1
            if remaining <= 0:
                self._active_waiters.pop(target_id, None)
            else:
                self._active_waiters[target_id] = remaining

    async def cancel_task(self, task_id: str | None = None) -> tuple[bool, str]:
        target_id = task_id or self._active_exclusive_id
        if not target_id:
            active_list = self.active_tasks()
            if active_list:
                target_id = active_list[0].task_id
        if not target_id:
            return False, "当前没有正在运行的后台任务。"

        rec = self._records.get(target_id)
        if rec is None or rec.status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
            return False, f"任务 {target_id} 未处于运行状态。"

        ev = self._cancel_events.get(target_id)
        if ev is not None:
            ev.set()
        hook = self._cancel_hooks.get(target_id)
        if hook is not None:
            try:
                hook()
            except Exception as exc:
                logger.warning("Cancel hook for %s raised: %s", target_id, exc)

        atask = self._async_tasks.get(target_id)
        if atask is not None and not atask.done():
            try:
                await asyncio.wait_for(asyncio.shield(atask), timeout=5.0)
            except asyncio.TimeoutError:
                atask.cancel()
        return True, f"已向任务 [{target_id}] {rec.name} 发送停止信号。"

    async def cancel_all_tasks(self) -> tuple[int, list[str]]:
        """Cancel all currently running/pending background tasks and return `(stopped_count, messages)`."""
        active = self.active_tasks()
        if not active:
            return 0, []
        stopped = 0
        messages: list[str] = []
        for rec in active:
            ok, msg = await self.cancel_task(rec.task_id)
            if ok:
                stopped += 1
                messages.append(msg)
        return stopped, messages

    async def shutdown(self) -> None:
        for tid in list(self._async_tasks.keys()):
            await self.cancel_task(tid)
