from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs

from mochipaw.config import AppConfig
from mochipaw.core.plugin import MochiPlugin
from mochipaw.core.plugin_loader import load_configured_plugins
from mochipaw.core.registry import ToolRegistry
from mochipaw.core.task_manager import TaskManager, TaskRecord
from mochipaw.core.types import ImageAttachment, SessionContext
from mochipaw.mcp.server import MCPProtocolHandler, StreamableHTTPMCPServer

logger = logging.getLogger(__name__)


class GameHubService:
    """Single-instance host Game Execution Hub: shared ToolRegistry, resource-locked TaskManager, and event dispatch."""

    def __init__(
        self,
        config: AppConfig,
        *,
        include_host_device: bool = True,
        extra_plugins: list[MochiPlugin] | None = None,
    ) -> None:
        self.config = config
        self.config.ensure_directories()
        self.registry = ToolRegistry()
        self.task_manager = TaskManager(
            history_file=Path(self.config.runtime.data_dir) / "task_history.jsonl",
            max_history=100,
        )

        for plugin in load_configured_plugins(config, self.task_manager, include_host_device=include_host_device):
            self.registry.register_plugin(plugin)
        for plugin in extra_plugins or []:
            plugin.ensure_directories()
            self.registry.register_plugin(plugin)

        self._caller_contexts: dict[str, dict[str, Any]] = {}
        self._connected_callers: dict[str, float] = {}
        self._event_queues: dict[str, deque[dict[str, Any]]] = {}
        self._event_waiters: dict[str, asyncio.Event] = {}

        self.mcp_handler = MCPProtocolHandler(
            registry=self.registry,
            server_name="mochipaw-game-hub",
        )
        self.task_manager.add_completion_listener(self._on_task_finished)

    async def startup(self) -> None:
        await self.registry.startup_all()

    async def shutdown(self) -> None:
        await self.task_manager.shutdown()
        await self.registry.shutdown_all()

    def _queue_for(self, caller_id: str) -> deque[dict[str, Any]]:
        cid = (caller_id or "").strip() or "default"
        q = self._event_queues.get(cid)
        if q is None:
            q = deque(maxlen=200)
            self._event_queues[cid] = q
        return q

    def _waiter_for(self, caller_id: str) -> asyncio.Event:
        cid = (caller_id or "").strip() or "default"
        ev = self._event_waiters.get(cid)
        if ev is None:
            ev = asyncio.Event()
            self._event_waiters[cid] = ev
        return ev

    def _enqueue_event(self, caller_id: str, event: dict[str, Any]) -> None:
        cid = (caller_id or "").strip()
        if not cid or cid == "default":
            # Fallback to most recently connected caller if caller_id wasn't specified
            if self._connected_callers:
                cid = max(self._connected_callers.items(), key=lambda kv: kv[1])[0]
            else:
                cid = "default"
        q = self._queue_for(cid)
        q.append(event)
        self._waiter_for(cid).set()

    def bind_caller_context(
        self,
        caller_id: str,
        *,
        session_key: str = "",
        openid: str = "",
        group_openid: str = "",
        room_id: str = "",
    ) -> dict[str, Any]:
        cid = (caller_id or "").strip()
        if not cid:
            raise ValueError("caller_id is required")
        now = time.time()
        ctx = {
            "caller_id": cid,
            "qq_session_key": str(session_key or "").strip(),
            "qq_openid": str(openid or "").strip(),
            "qq_group_openid": str(group_openid or "").strip(),
            "room_id": str(room_id or "").strip(),
            "updated_at": now,
        }
        self._caller_contexts[cid] = ctx
        self._connected_callers[cid] = now
        return ctx

    async def poll_events(self, caller_id: str, *, timeout: float = 25.0) -> list[dict[str, Any]]:
        cid = (caller_id or "").strip() or "default"
        self._connected_callers[cid] = time.time()
        q = self._queue_for(cid)
        waiter = self._waiter_for(cid)

        if not q and timeout > 0:
            waiter.clear()
            if not q:
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=max(0.05, min(30.0, float(timeout))))
                except asyncio.TimeoutError:
                    pass

        events: list[dict[str, Any]] = []
        while q:
            events.append(q.popleft())
        if not q:
            waiter.clear()
        return events

    def build_request_hooks(
        self,
        headers: dict[str, str],
    ) -> tuple[SessionContext, Callable[[list[ImageAttachment]], Awaitable[None]]]:
        caller_id = (headers.get("x-mochipaw-caller") or "").strip() or "default"
        self._connected_callers[caller_id] = time.time()
        bound = dict(self._caller_contexts.get(caller_id) or {})
        meta: dict[str, Any] = {"caller_id": caller_id}
        for key in ("qq_session_key", "qq_openid", "qq_group_openid", "room_id"):
            val = str(bound.get(key) or "").strip()
            if val:
                meta[key] = val

        async def _notify_cb(text: str, images: list[ImageAttachment]) -> None:
            del images
            if (text or "").startswith("📌"):
                self._enqueue_event(
                    caller_id,
                    {
                        "event_id": f"ev_{uuid.uuid4().hex[:12]}",
                        "kind": "progress_notify",
                        "caller_id": caller_id,
                        "text": text,
                        "qq_openid": meta.get("qq_openid", ""),
                        "qq_group_openid": meta.get("qq_group_openid", ""),
                        "qq_session_key": meta.get("qq_session_key", ""),
                        "room_id": meta.get("room_id", ""),
                        "timestamp": time.time(),
                    },
                )

        async def _user_images_cb(images: list[ImageAttachment]) -> None:
            if not images:
                return
            shot_dir = Path(self.config.runtime.screenshot_dir)
            shot_dir.mkdir(parents=True, exist_ok=True)
            for idx, img in enumerate(images):
                ext = "png" if "png" in (img.mime_type or "").lower() else "jpg"
                stamp = time.strftime("%Y%m%d_%H%M%S")
                fname = f"gamehub_push_{stamp}_{uuid.uuid4().hex[:6]}_{idx + 1}.{ext}"
                fpath = (shot_dir / fname).resolve()
                fpath.write_bytes(img.data)
                self._enqueue_event(
                    caller_id,
                    {
                        "event_id": f"ev_{uuid.uuid4().hex[:12]}",
                        "kind": "send_image",
                        "caller_id": caller_id,
                        "image_path": str(fpath),
                        "label": img.label or "",
                        "qq_openid": meta.get("qq_openid", ""),
                        "qq_group_openid": meta.get("qq_group_openid", ""),
                        "qq_session_key": meta.get("qq_session_key", ""),
                        "room_id": meta.get("room_id", ""),
                        "timestamp": time.time(),
                    },
                )

        ctx = SessionContext(
            session_id=f"gamehub:{caller_id}",
            notify_callback=_notify_cb,
            metadata=meta,
        )
        return ctx, _user_images_cb

    async def _on_task_finished(self, record: TaskRecord, awaited_by_waiter: bool) -> None:
        meta = record.metadata or {}
        caller_id = str(meta.get("caller_id") or "").strip()
        extra_lines: list[str] = []
        instructions = ""
        plugin_cb = self.registry.format_task_callback(record)
        if plugin_cb is not None:
            extra_lines, instructions = plugin_cb

        event = {
            "event_id": f"ev_{uuid.uuid4().hex[:12]}",
            "kind": "task_finished",
            "caller_id": caller_id,
            "awaited_by_waiter": bool(awaited_by_waiter or self.task_manager.was_finished_observed_by_waiter(record.task_id)),
            "task": record.to_dict(),
            "extra_lines": list(extra_lines),
            "instructions": instructions,
            "settlement_screenshot_path": str(meta.get("settlement_screenshot_path") or "").strip(),
            "qq_openid": str(meta.get("qq_openid") or "").strip(),
            "qq_group_openid": str(meta.get("qq_group_openid") or "").strip(),
            "qq_session_key": str(meta.get("qq_session_key") or "").strip(),
            "room_id": str(meta.get("room_id") or "").strip(),
            "timestamp": time.time(),
        }
        self._enqueue_event(caller_id, event)

    def meta_payload(self) -> dict[str, Any]:
        shot_dir = str(Path(self.config.runtime.screenshot_dir).resolve())
        plugins_info = [
            {
                "name": p.name,
                "description": p.description,
                "help_summary": p.help_summary(),
                "mock_mode": p.is_mock_mode(),
            }
            for p in self.registry.plugins
        ]
        help_summaries = [p.help_summary().strip() for p in self.registry.plugins if p.help_summary().strip()]
        return {
            "ok": True,
            "server": "mochipaw-game-hub",
            "plugins": plugins_info,
            "tool_names": self.registry.list_tool_names(),
            "rules_text": self.registry.combined_rules_text(),
            "help_summaries": help_summaries,
            "screenshot_dir": shot_dir,
        }

    def status_payload(self) -> dict[str, Any]:
        active = self.task_manager.active_task()
        active_list = [r.to_dict() for r in self.task_manager.active_tasks()]
        now = time.time()
        online_callers = sorted(cid for cid, ts in self._connected_callers.items() if (now - ts) < 120.0)
        return {
            "ok": True,
            "server": "mochipaw-game-hub",
            "active_task": active.to_dict() if active else None,
            "active_tasks": active_list,
            "active_locks": self.task_manager.active_locks(),
            "recent_tasks": self.task_manager.list_recent(limit=8),
            "restart_blockers": [
                reason
                for p in self.registry.plugins
                if (reason := p.get_restart_blocker())
            ],
            "plugins": [p.name for p in self.registry.plugins],
            "connected_callers": online_callers,
        }


    def find_restart_blocker(self) -> str | None:
        active = self.task_manager.active_tasks()
        if active:
            return f"游戏后台任务正在运行：[{active[0].task_id}] {active[0].name}"
        return self.registry.find_restart_blocker()


class GameHubHTTPServer(StreamableHTTPMCPServer):
    """Single-instance HTTP server combining Streamable HTTP MCP (`/mcp`) + GameHub control & event endpoints."""

    def __init__(
        self,
        service: GameHubService,
        *,
        host: str = "127.0.0.1",
        port: int = 8780,
        path: str = "/mcp",
        auth_token: str = "",
        on_restart_requested: Callable[[], None] | None = None,
        startup_commit: str = "",
    ) -> None:
        self.service = service
        self._on_restart_requested = on_restart_requested
        self.startup_commit = (startup_commit or "").strip()
        self.restart_requested: bool = False
        super().__init__(
            handler=service.mcp_handler,
            host=host,
            port=port,
            path=path,
            auth_token=auth_token,
        )

    def _healthz_payload(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "server": "mochipaw-game-hub",
            "plugins": [p.name for p in self.service.registry.plugins],
            "active_tasks": len(self.service.task_manager.active_tasks()),
            "commit": self.startup_commit,
            "restart_supported": self._on_restart_requested is not None,
        }

    def _build_mcp_request_hooks(
        self,
        headers: dict[str, str],
    ) -> tuple[SessionContext | None, Callable[[list[ImageAttachment]], Awaitable[None]] | None]:
        return self.service.build_request_hooks(headers)

    @staticmethod
    def _json_bytes(obj: dict[str, Any]) -> bytes:
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")

    async def _handle_extra_route(
        self,
        method: str,
        req_path: str,
        query: str,
        headers: dict[str, str],
        body_bytes: bytes,
    ) -> tuple[int, str, bytes] | None:
        del headers
        if req_path == "/v1/meta" and method == "GET":
            return 200, "OK", self._json_bytes(self.service.meta_payload())

        if req_path == "/v1/status" and method == "GET":
            return 200, "OK", self._json_bytes(self.service.status_payload())

        if req_path == "/v1/callers/context" and method == "POST":
            try:
                body = json.loads(body_bytes.decode("utf-8", errors="replace") or "{}")
            except json.JSONDecodeError as exc:
                return 400, "Bad Request", self._json_bytes({"ok": False, "error": f"invalid json: {exc}"})
            if not isinstance(body, dict):
                return 400, "Bad Request", self._json_bytes({"ok": False, "error": "object expected"})
            caller_id = str(body.get("caller_id") or "").strip()
            if not caller_id:
                return 400, "Bad Request", self._json_bytes({"ok": False, "error": "caller_id required"})
            ctx = self.service.bind_caller_context(
                caller_id,
                session_key=str(body.get("session_key") or ""),
                openid=str(body.get("openid") or ""),
                group_openid=str(body.get("group_openid") or ""),
                room_id=str(body.get("room_id") or ""),
            )
            return 200, "OK", self._json_bytes({"ok": True, "context": ctx})

        if req_path == "/v1/events/poll" and method == "GET":
            qs = parse_qs(query)
            caller_id = (qs.get("caller") or ["default"])[0].strip() or "default"
            try:
                timeout = float((qs.get("timeout") or ["25.0"])[0])
            except ValueError:
                timeout = 25.0
            events = await self.service.poll_events(caller_id, timeout=timeout)
            return 200, "OK", self._json_bytes({"ok": True, "caller_id": caller_id, "events": events})

        if req_path == "/v1/tasks/stop" and method == "POST":
            try:
                body = json.loads(body_bytes.decode("utf-8", errors="replace") or "{}")
            except json.JSONDecodeError:
                body = {}
            if not isinstance(body, dict):
                body = {}
            task_id = str(body.get("task_id") or "").strip() or None
            stop_all = bool(body.get("stop_all", task_id is None))
            if task_id:
                ok, msg = await self.service.task_manager.cancel_task(task_id)
                return 200, "OK", self._json_bytes({"ok": True, "stopped": ok, "stopped_count": 1 if ok else 0, "message": msg})
            if stop_all:
                cnt, msgs = await self.service.task_manager.cancel_all_tasks()
                return 200, "OK", self._json_bytes(
                    {
                        "ok": True,
                        "stopped": cnt > 0,
                        "stopped_count": cnt,
                        "message": " ".join(msgs) if msgs else "当前没有正在运行的后台任务。",
                    }
                )
            ok, msg = await self.service.task_manager.cancel_task(None)
            return 200, "OK", self._json_bytes({"ok": True, "stopped": ok, "stopped_count": 1 if ok else 0, "message": msg})

        if req_path == "/v1/admin/restart":
            if method != "POST":
                return 405, "Method Not Allowed", self._json_bytes({"ok": False, "error": "use POST"})
            try:
                body = json.loads(body_bytes.decode("utf-8", errors="replace") or "{}")
            except json.JSONDecodeError as exc:
                return 400, "Bad Request", self._json_bytes({"ok": False, "error": f"invalid json: {exc}"})
            if not isinstance(body, dict):
                body = {}
            if self._on_restart_requested is None:
                return 501, "Not Implemented", self._json_bytes({"ok": False, "error": "restart not enabled"})
            force = bool(body.get("force", False))
            if not force:
                blocker = self.service.find_restart_blocker()
                if blocker:
                    return 409, "Conflict", self._json_bytes({"ok": False, "blocked": True, "reason": blocker})
            if not self.restart_requested:
                self.restart_requested = True
                cb = self._on_restart_requested
                asyncio.get_running_loop().call_later(0.15, cb)
            return 200, "OK", self._json_bytes(
                {
                    "ok": True,
                    "restarting": True,
                    "commit": self.startup_commit,
                    "message": "GameHub 正在优雅重启",
                }
            )

        return None
