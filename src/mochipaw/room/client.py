from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx

from mochipaw.room.models import DispatchJob, validate_room_id

logger = logging.getLogger(__name__)


class RoomClient:
    """Lightweight async HTTP client for `RoomHTTPServer` (always `trust_env=False` to bypass system proxy)."""

    def __init__(self, hub_url: str, *, token: str = "", timeout: float = 40.0) -> None:
        self.hub_url = (hub_url or "http://127.0.0.1:8770").rstrip("/")
        self.token = (token or "").strip()
        self.timeout = max(5.0, float(timeout))
        self._http: httpx.AsyncClient | None = None
        self._last_poll_registered: bool = True
        self._last_poll_lead_id: str | None = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            headers = {"Content-Type": "application/json; charset=utf-8"}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            self._http = httpx.AsyncClient(
                base_url=self.hub_url,
                headers=headers,
                timeout=self.timeout,
                trust_env=False,
            )
        return self._http

    async def close(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
            self._http = None

    @staticmethod
    def _room_base(room_id: str) -> str:
        rid = validate_room_id(room_id)
        return f"/v1/rooms/{quote(rid, safe='')}"

    async def healthz(self) -> dict[str, Any]:
        resp = await self._client().get("/healthz", timeout=10.0)
        resp.raise_for_status()
        return resp.json()

    async def restart(self, *, force: bool = False) -> dict[str, Any]:
        """Request graceful restart of RoomHub via authenticated admin endpoint."""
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

    async def register(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._client().post(f"{self._room_base(room_id)}/register", json=payload, timeout=15.0)
        resp.raise_for_status()
        return resp.json()

    async def unregister(self, room_id: str, member_id: str) -> dict[str, Any]:
        resp = await self._client().post(
            f"{self._room_base(room_id)}/unregister",
            json={"member_id": member_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()

    async def ingest(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._client().post(f"{self._room_base(room_id)}/ingest", json=payload, timeout=15.0)
        resp.raise_for_status()
        return resp.json()

    async def poll(self, room_id: str, *, member_id: str, timeout: float = 25.0) -> list[DispatchJob]:
        http_timeout = max(10.0, float(timeout) + 10.0)
        resp = await self._client().get(
            f"{self._room_base(room_id)}/poll",
            params={"member_id": member_id, "timeout": f"{float(timeout):.1f}"},
            timeout=http_timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and "registered" in data:
            self._last_poll_registered = bool(data.get("registered"))
        else:
            self._last_poll_registered = True
        if isinstance(data, dict) and "lead_id" in data:
            raw_lead = data.get("lead_id")
            self._last_poll_lead_id = str(raw_lead).strip() or None if raw_lead else None
        raw_jobs = data.get("jobs") if isinstance(data, dict) else []
        return [DispatchJob.from_dict(item) for item in (raw_jobs or []) if isinstance(item, dict)]

    async def reply(self, room_id: str, payload: dict[str, Any], *, timeout: float = 120.0) -> dict[str, Any]:
        # Allow extra wait time for Stage B3 lead-first release gate when waiting on lead completion.
        resp = await self._client().post(f"{self._room_base(room_id)}/reply", json=payload, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    async def events(self, room_id: str, *, limit: int = 20, after_seq: int | None = None) -> dict[str, Any]:
        params: dict[str, str] = {"limit": str(int(limit))}
        if after_seq is not None and after_seq > 0:
            params["after_seq"] = str(int(after_seq))
        resp = await self._client().get(f"{self._room_base(room_id)}/events", params=params, timeout=15.0)
        resp.raise_for_status()
        return resp.json()

    async def status(self, room_id: str) -> dict[str, Any]:
        resp = await self._client().get(f"{self._room_base(room_id)}/status", timeout=15.0)
        resp.raise_for_status()
        return resp.json()

    async def control(
        self,
        room_id: str,
        action: str,
        *,
        member_id: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": action, "member_id": member_id}
        if extra:
            payload.update(extra)
        resp = await self._client().post(
            f"{self._room_base(room_id)}/control",
            json=payload,
            timeout=15.0,
        )
        resp.raise_for_status()
        return resp.json()

    async def run_poll_loop(
        self,
        room_id: str,
        *,
        member_id: str,
        register_payload_factory: Callable[[], dict[str, Any]],
        on_job: Callable[[DispatchJob], Awaitable[None]],
        stop_event: asyncio.Event,
        on_lead_update: Callable[[str | None], None] | None = None,
        poll_timeout: float = 25.0,
        initial_backoff: float = 0.5,
        max_backoff: float = 15.0,
    ) -> None:
        """Register and long-poll `room_id` with exponential-backoff reconnect and clean unregister on exit."""
        backoff = max(0.05, float(initial_backoff))
        cap = max(backoff, float(max_backoff))
        registered = False
        in_flight: set[asyncio.Task[None]] = set()

        def _spawn_job(job: DispatchJob) -> None:
            async def _run() -> None:
                try:
                    await on_job(job)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Unhandled error running room job %s (room=%s)", job.job_id, room_id)

            task = asyncio.create_task(_run(), name=f"room:job:{room_id}:{job.job_id[:8]}")
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)

        try:
            while not stop_event.is_set():
                try:
                    if not registered:
                        reg_res = await self.register(room_id, register_payload_factory())
                        registered = True
                        if on_lead_update is not None and isinstance(reg_res, dict) and "lead_id" in reg_res:
                            on_lead_update(str(reg_res["lead_id"]).strip() or None if reg_res.get("lead_id") else None)
                        backoff = max(0.05, float(initial_backoff))
                        logger.info("Registered with RoomHub room=%s as member=%s", room_id, member_id)
                    jobs = await self.poll(room_id, member_id=member_id, timeout=poll_timeout)
                    if on_lead_update is not None:
                        on_lead_update(self._last_poll_lead_id)
                    if not self._last_poll_registered:
                        registered = False
                        logger.info("RoomHub reported member=%s unregistered for room=%s; re-registering.", member_id, room_id)
                        continue
                    backoff = max(0.05, float(initial_backoff))
                    for job in jobs:
                        if stop_event.is_set():
                            break
                        _spawn_job(job)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    registered = False
                    if stop_event.is_set():
                        break
                    logger.warning(
                        "RoomHub poll failed for room=%s (retrying in %.1fs): %s",
                        room_id,
                        backoff,
                        exc,
                    )
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                    except asyncio.TimeoutError:
                        pass
                    backoff = min(cap, backoff * 2.0)
        finally:
            for task in list(in_flight):
                if not task.done():
                    task.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)
            if registered:
                try:
                    await self.unregister(room_id, member_id)
                except Exception:
                    pass
