from __future__ import annotations

import json
import logging
from pathlib import Path

from mochipaw.room.models import RoomEvent, validate_room_id

logger = logging.getLogger(__name__)


class RoomStore:
    """Append-only per-room JSONL store (`<data_dir>/<room_id>.jsonl`) with lead_changed replay hook."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self._events: dict[str, list[RoomEvent]] = {}
        self._next_seq: dict[str, int] = {}
        self._latest_lead_event: dict[str, RoomEvent | None] = {}
        self._latest_election_ts: dict[str, float] = {}
        self._completed_inaugurations: dict[str, set[str]] = {}

    def room_path(self, room_id: str) -> Path:
        rid = validate_room_id(room_id)
        return self.data_dir / f"{rid}.jsonl"

    def _ensure_loaded(self, room_id: str) -> list[RoomEvent]:
        rid = validate_room_id(room_id)
        cached = self._events.get(rid)
        if cached is not None:
            return cached

        events: list[RoomEvent] = []
        max_seq = 0
        latest_lead: RoomEvent | None = None
        latest_election_ts = 0.0
        completed_inaug: set[str] = set()
        path = self.room_path(rid)
        if path.is_file():
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    for lineno, raw_line in enumerate(fh, start=1):
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError as exc:
                            logger.warning("Skipping corrupt JSONL line %s:%d: %s", path.name, lineno, exc)
                            continue
                        if not isinstance(obj, dict):
                            continue
                        ev = RoomEvent.from_dict(obj)
                        if not ev.room_id:
                            ev.room_id = rid
                        if ev.seq <= 0:
                            ev.seq = max_seq + 1
                        if ev.seq > max_seq:
                            max_seq = ev.seq
                        if ev.kind == "lead_changed":
                            latest_lead = ev
                            if ev.meta.get("reason") in ("manual", "scheduled") and ev.ts > latest_election_ts:
                                latest_election_ts = ev.ts
                        if ev.meta.get("inauguration_done"):
                            eid = str(ev.meta.get("election_id") or "").strip()
                            if eid:
                                completed_inaug.add(eid)
                        events.append(ev)
            except OSError as exc:
                logger.warning("Failed reading room log %s: %s", path, exc)

        self._events[rid] = events
        self._next_seq[rid] = max_seq + 1
        self._latest_lead_event[rid] = latest_lead
        self._latest_election_ts[rid] = latest_election_ts
        self._completed_inaugurations[rid] = completed_inaug
        return events

    def next_seq(self, room_id: str) -> int:
        rid = validate_room_id(room_id)
        self._ensure_loaded(rid)
        return self._next_seq[rid]

    def last_seq(self, room_id: str) -> int:
        return self.next_seq(room_id) - 1

    def count(self, room_id: str) -> int:
        return len(self._ensure_loaded(room_id))

    def append(self, room_id: str, event: RoomEvent) -> RoomEvent:
        rid = validate_room_id(room_id)
        events = self._ensure_loaded(rid)
        seq = self._next_seq[rid]
        event.room_id = rid
        event.seq = seq

        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.room_path(rid)
        line = json.dumps(event.to_dict(), ensure_ascii=False) + "\n"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()

        events.append(event)
        self._next_seq[rid] = seq + 1
        if event.kind == "lead_changed":
            self._latest_lead_event[rid] = event
            if event.meta.get("reason") in ("manual", "scheduled") and event.ts > self._latest_election_ts.get(rid, 0.0):
                self._latest_election_ts[rid] = event.ts
        if event.meta.get("inauguration_done"):
            eid = str(event.meta.get("election_id") or "").strip()
            if eid:
                self._completed_inaugurations.setdefault(rid, set()).add(eid)
        return event

    def tail(self, room_id: str, limit: int = 20) -> list[RoomEvent]:
        events = self._ensure_loaded(room_id)
        n = max(0, int(limit))
        if n == 0:
            return []
        return list(events[-n:])

    def since(self, room_id: str, after_seq: int) -> list[RoomEvent]:
        events = self._ensure_loaded(room_id)
        threshold = int(after_seq)
        return [ev for ev in events if ev.seq > threshold]

    def latest_lead_change(self, room_id: str) -> RoomEvent | None:
        rid = validate_room_id(room_id)
        self._ensure_loaded(rid)
        return self._latest_lead_event.get(rid)

    def current_lead_id(self, room_id: str) -> str | None:
        """Return the latest persisted lead member_id from `lead_changed` events, or None if unset."""
        ev = self.latest_lead_change(room_id)
        if ev is None:
            return None
        val = str(ev.meta.get("new_lead_id") or ev.meta.get("lead_id") or "").strip()
        return val or None

    def pending_inauguration(self, room_id: str) -> RoomEvent | None:
        """Return the latest `lead_changed` event awaiting an inaugural speech, or None."""
        rid = validate_room_id(room_id)
        ev = self.latest_lead_change(rid)
        if ev is None or not ev.meta.get("inauguration_pending"):
            return None
        eid = str(ev.meta.get("election_id") or ev.event_id or "").strip()
        if eid and eid in self._completed_inaugurations.get(rid, set()):
            return None
        return ev

    def last_election_ts(self, room_id: str) -> float:
        rid = validate_room_id(room_id)
        self._ensure_loaded(rid)
        return float(self._latest_election_ts.get(rid, 0.0))

    def list_rooms(self) -> list[str]:
        if not self.data_dir.is_dir():
            return []
        out: list[str] = []
        for p in sorted(self.data_dir.glob("*.jsonl")):
            try:
                out.append(validate_room_id(p.stem))
            except ValueError:
                continue
        return out
