from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable

logger = logging.getLogger(__name__)


class JsonRpcStdioProcess:
    """Shared base class for persistent newline-delimited JSON-RPC stdio subprocesses."""

    _include_jsonrpc_version: bool = True

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        *,
        backend: str,
        task_prefix: str | None = None,
    ) -> None:
        self.proc = proc
        self.backend = backend
        self.stderr_tail: list[str] = []
        self.idle_timer: asyncio.Task[None] | None = None
        self.last_used_at: float = time.monotonic()

        self.idle_event: asyncio.Event = asyncio.Event()
        self.idle_event.set()

        self._next_rpc_id: int = 1
        self._pending_rpc: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._write_lock: asyncio.Lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        prefix = task_prefix or f"{backend}:rpc"
        self._stderr_task: asyncio.Task[None] = asyncio.create_task(
            self._drain_stderr(),
            name=f"{prefix}_stderr",
        )
        self._reader_task: asyncio.Task[None] = asyncio.create_task(
            self._read_stdout(),
            name=f"{prefix}_stdout",
        )

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None and not self._reader_task.done()

    def alloc_rpc_id(self) -> int:
        rid = self._next_rpc_id
        self._next_rpc_id += 1
        return rid

    async def _drain_stderr(self) -> None:
        if self.proc.stderr is None:
            return
        try:
            while True:
                raw = await self.proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self.stderr_tail.append(line)
                    if len(self.stderr_tail) > 25:
                        self.stderr_tail = self.stderr_tail[-25:]
                    logger.debug("[%s stderr] %s", self.backend, line)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def send_raw(self, payload: dict[str, Any]) -> None:
        if self.proc.stdin is None or self.proc.stdin.is_closing():
            raise RuntimeError(f"{self.backend} stdio stdin pipe is unavailable.")
        raw = (json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8")
        async with self._write_lock:
            self.proc.stdin.write(raw)
            await self.proc.stdin.drain()

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"method": method}
        if self._include_jsonrpc_version:
            payload["jsonrpc"] = "2.0"
        if params is not None:
            payload["params"] = params
        await self.send_raw(payload)

    async def start_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        rpc_id: int | None = None,
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        rid = rpc_id if rpc_id is not None else self.alloc_rpc_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpc[rid] = fut
        payload: dict[str, Any] = {"id": rid, "method": method}
        if self._include_jsonrpc_version:
            payload["jsonrpc"] = "2.0"
        if params is not None:
            payload["params"] = params
        try:
            await self.send_raw(payload)
        except Exception:
            self._pending_rpc.pop(rid, None)
            raise
        return rid, fut

    def discard_rpc(self, rid: int) -> None:
        self._pending_rpc.pop(rid, None)

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        rpc_id: int | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        rid, fut = await self.start_rpc(method, params, rpc_id=rpc_id)
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_rpc.pop(rid, None)

    def _spawn_bg(self, coro: Awaitable[Any], name: str) -> None:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _read_stdout(self) -> None:
        raise NotImplementedError

    def cancel_idle_timer(self) -> None:
        if self.idle_timer is not None and not self.idle_timer.done():
            self.idle_timer.cancel()
        self.idle_timer = None

    async def _before_stdin_close(self) -> None:
        """Optional hook executed before closing stdin during graceful shutdown."""
        return None

    async def close_gracefully(self, wait_timeout: float = 5.0) -> None:
        self.cancel_idle_timer()
        await self._before_stdin_close()
        if self.proc.stdin is not None and not self.proc.stdin.is_closing():
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        if self.proc.returncode is None:
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=wait_timeout)
            except asyncio.TimeoutError:
                await self.terminate()
                return
        await self._cancel_tasks()

    async def terminate(self) -> None:
        self.cancel_idle_timer()
        if self.proc.returncode is None:
            try:
                self.proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await self.proc.wait()
                except Exception:
                    pass
        await self._cancel_tasks()

    async def _cancel_tasks(self) -> None:
        tasks = [self._reader_task, self._stderr_task, *list(self._bg_tasks)]
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._bg_tasks.clear()
