from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)


def derive_game_hub_base_url(mcp_or_base_url: str) -> str:
    """Derive control base URL (`http://host:port`) from a GameHub MCP URL (`http://host:port/mcp`)."""
    raw = (mcp_or_base_url or "http://127.0.0.1:8780").strip()
    parsed = urlsplit(raw)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return raw.rstrip("/")


class GameHubClient:
    """Lightweight async HTTP client for standalone `GameHubHTTPServer` (always `trust_env=False`)."""

    def __init__(self, hub_url: str, *, token: str = "", timeout: float = 40.0) -> None:
        self.base_url = derive_game_hub_base_url(hub_url)
        self.token = (token or "").strip()
        self.timeout = max(5.0, float(timeout))
        self._http: httpx.AsyncClient | None = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            headers = {"Content-Type": "application/json; charset=utf-8"}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            self._http = httpx.AsyncClient(
                base_url=self.base_url,
                headers=headers,
                timeout=self.timeout,
                trust_env=False,
            )
        return self._http

    async def close(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
            self._http = None

    async def healthz(self) -> dict[str, Any]:
        resp = await self._client().get("/healthz", timeout=5.0)
        resp.raise_for_status()
        return resp.json()

    async def restart(self, *, force: bool = False) -> dict[str, Any]:
        """Request graceful restart of GameHub via authenticated admin endpoint."""
        resp = await self._client().post(
            "/v1/admin/restart",
            json={"force": bool(force)},
            timeout=5.0,
        )
        if resp.status_code in (200, 409, 501):
            try:
                data = resp.json()
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        resp.raise_for_status()
        return resp.json()

    async def meta(self) -> dict[str, Any]:
        resp = await self._client().get("/v1/meta", timeout=8.0)
        resp.raise_for_status()
        return resp.json()

    async def status(self) -> dict[str, Any]:
        resp = await self._client().get("/v1/status", timeout=5.0)
        resp.raise_for_status()
        return resp.json()

    async def bind_context(
        self,
        caller_id: str,
        *,
        session_key: str = "",
        openid: str = "",
        group_openid: str = "",
        room_id: str = "",
    ) -> dict[str, Any]:
        resp = await self._client().post(
            "/v1/callers/context",
            json={
                "caller_id": caller_id,
                "session_key": session_key,
                "openid": openid,
                "group_openid": group_openid,
                "room_id": room_id,
            },
            timeout=3.0,
        )
        resp.raise_for_status()
        return resp.json()

    async def stop_tasks(self, *, task_id: str | None = None, stop_all: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {"stop_all": bool(stop_all)}
        if task_id:
            payload["task_id"] = task_id
        resp = await self._client().post("/v1/tasks/stop", json=payload, timeout=12.0)
        resp.raise_for_status()
        return resp.json()

    async def poll_events(self, caller_id: str, *, timeout: float = 25.0) -> list[dict[str, Any]]:
        http_timeout = max(10.0, float(timeout) + 10.0)
        resp = await self._client().get(
            "/v1/events/poll",
            params={"caller": caller_id, "timeout": f"{float(timeout):.1f}"},
            timeout=http_timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        raw_events = data.get("events") if isinstance(data, dict) else []
        return [ev for ev in (raw_events or []) if isinstance(ev, dict)]

    async def run_event_poll_loop(
        self,
        caller_id: str,
        *,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        stop_event: asyncio.Event,
        on_meta_update: Callable[[dict[str, Any]], None] | None = None,
        poll_timeout: float = 25.0,
        initial_backoff: float = 0.5,
        max_backoff: float = 15.0,
    ) -> None:
        """Long-poll GameHub for task completion/progress/image events with exponential-backoff reconnect."""
        backoff = max(0.05, float(initial_backoff))
        cap = max(backoff, float(max_backoff))
        meta_synced = False
        in_flight: set[asyncio.Task[None]] = set()

        def _spawn(ev: dict[str, Any]) -> None:
            async def _run() -> None:
                try:
                    await on_event(ev)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Unhandled error handling GameHub event %s", ev.get("event_id"))

            t = asyncio.create_task(_run(), name=f"gamehub:ev:{str(ev.get('event_id') or '')[:8]}")
            in_flight.add(t)
            t.add_done_callback(in_flight.discard)

        try:
            while not stop_event.is_set():
                try:
                    if not meta_synced:
                        meta_data = await self.meta()
                        meta_synced = True
                        if on_meta_update is not None and isinstance(meta_data, dict):
                            on_meta_update(meta_data)
                        backoff = max(0.05, float(initial_backoff))
                        logger.info("Connected to GameHub (%s) as caller=%s", self.base_url, caller_id)
                    events = await self.poll_events(caller_id, timeout=poll_timeout)
                    backoff = max(0.05, float(initial_backoff))
                    for ev in events:
                        if stop_event.is_set():
                            break
                        _spawn(ev)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    meta_synced = False
                    if stop_event.is_set():
                        break
                    logger.warning(
                        "GameHub poll failed for caller=%s (retrying in %.1fs): %s",
                        caller_id,
                        backoff,
                        exc,
                    )
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                    except asyncio.TimeoutError:
                        pass
                    backoff = min(cap, backoff * 2.0)
        finally:
            for t in list(in_flight):
                if not t.done():
                    t.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)
