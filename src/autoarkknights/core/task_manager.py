from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable

from autoarkknights.core.types import SessionContext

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
        if self.metadata:
            out["metadata"] = dict(self.metadata)
        return out


TaskRunner = Callable[[TaskRecord, asyncio.Event], Awaitable[str]]
CancelHook = Callable[[], None]
TaskCompletionListener = Callable[[TaskRecord, bool], Awaitable[None]]


class TaskManager:
    """Manages long-running asynchronous game automation tasks with exclusivity and cancellation."""

    def __init__(self) -> None:
        self._seq = 0
        self._records: dict[str, TaskRecord] = {}
        self._order: list[str] = []
        self._active_exclusive_id: str | None = None
        self._async_tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._cancel_hooks: dict[str, CancelHook] = {}
        self._active_waiters: dict[str, int] = {}
        self._observed_finished: set[str] = set()
        self._completion_listeners: list[TaskCompletionListener] = []

    def add_completion_listener(self, listener: TaskCompletionListener) -> None:
        """Register an async callback invoked as listener(record, awaited_by_waiter) when any task finishes."""
        if listener not in self._completion_listeners:
            self._completion_listeners.append(listener)

    def is_task_awaited(self, task_id: str) -> bool:
        return self._active_waiters.get(task_id, 0) > 0

    def was_finished_observed_by_waiter(self, task_id: str) -> bool:
        return task_id in self._observed_finished

    def active_task(self) -> TaskRecord | None:
        if self._active_exclusive_id is None:
            return None
        rec = self._records.get(self._active_exclusive_id)
        if rec and rec.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
            return rec
        return None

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
    ) -> TaskRecord:
        if exclusive:
            current = self.active_task()
            if current is not None:
                raise RuntimeError(
                    f"已有独占任务正在运行：{current.task_id} ({current.name})。请先等待完成或发送 /stop 中止。"
                )

        self._seq += 1
        task_id = f"t_{self._seq:04d}"
        record = TaskRecord(task_id=task_id, name=name, session_id=ctx.session_id)
        self._records[task_id] = record
        self._order.append(task_id)
        if len(self._order) > 50:
            old_id = self._order.pop(0)
            if old_id != self._active_exclusive_id:
                self._records.pop(old_id, None)

        cancel_event = asyncio.Event()
        self._cancel_events[task_id] = cancel_event
        if on_cancel_hook is not None:
            self._cancel_hooks[task_id] = on_cancel_hook
        if exclusive:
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
                if self._active_exclusive_id == task_id:
                    self._active_exclusive_id = None
                self._async_tasks.pop(task_id, None)
                self._cancel_events.pop(task_id, None)
                self._cancel_hooks.pop(task_id, None)
                if self._completion_listeners:
                    for listener in list(self._completion_listeners):
                        async def _dispatch(cb: TaskCompletionListener = listener, rec: TaskRecord = record, aw: bool = awaited) -> None:
                            try:
                                await cb(rec, aw)
                            except Exception:
                                logger.exception("Task completion listener failed for %s", rec.task_id)

                        asyncio.create_task(_dispatch(), name=f"autoark:done:{task_id}")

        task = asyncio.create_task(_wrapper(), name=f"autoark:{task_id}")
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

    async def shutdown(self) -> None:
        for tid in list(self._async_tasks.keys()):
            await self.cancel_task(tid)
