"""Real-time Server-Sent Events (SSE) bus and `/api/v1/events` routes for Web Platform (OP-208)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from api.v1.auth_routes import PlatformAuthRuntime

_EVENT_TYPE_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,64}$")
DEFAULT_MAX_HISTORY = 100
DEFAULT_MAX_SUBSCRIBER_QUEUE = 64
DEFAULT_MAX_SUBSCRIBERS = 256
DEFAULT_HEARTBEAT_SECONDS = 15.0


@dataclass(frozen=True)
class PlatformEvent:
    """One structured real-time platform event broadcast over SSE."""

    sequence: int
    event_id: str
    event_type: str
    timestamp: str
    repository: str | None
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "timestamp": self.timestamp,
            "repository": self.repository,
            "payload": self.payload,
        }

    def to_sse_frame(self) -> str:
        """Format as an injection-safe W3C Server-Sent Events frame."""
        data_json = json.dumps(self.to_dict(), separators=(",", ":"))
        return f"id: {self.event_id}\nevent: {self.event_type}\ndata: {data_json}\n\n"


class SubscriberLimitReachedError(RuntimeError):
    """Raised when concurrent SSE subscriber capacity is exhausted."""


class PlatformEventBus:
    """In-memory bounded pub/sub hub with ring-buffer replay for `Last-Event-ID`."""

    def __init__(
        self,
        *,
        max_history: int = DEFAULT_MAX_HISTORY,
        max_queue_size: int = DEFAULT_MAX_SUBSCRIBER_QUEUE,
        max_subscribers: int = DEFAULT_MAX_SUBSCRIBERS,
    ) -> None:
        self._max_history = max(1, int(max_history))
        self._max_queue_size = max(4, int(max_queue_size))
        self._max_subscribers = max(1, int(max_subscribers))
        self._history: deque[PlatformEvent] = deque(maxlen=self._max_history)
        self._subscribers: set[asyncio.Queue[PlatformEvent]] = set()
        self._sequence = 0

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def publish(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        repository: str | None = None,
        now: datetime | None = None,
    ) -> PlatformEvent:
        """Append a sanitized event to history and fan out non-blockingly to subscribers."""
        clean_type = event_type.strip()
        if not _EVENT_TYPE_RE.fullmatch(clean_type):
            raise ValueError(f"Invalid SSE event_type: {event_type!r}")

        clean_repo: str | None = None
        if repository is not None and repository.strip():
            clean_repo = repository.strip().replace("\r", "").replace("\n", "")[:140]

        ts = (
            now.astimezone(UTC)
            if (now and now.tzinfo)
            else (now.replace(tzinfo=UTC) if now else datetime.now(UTC))
        ).isoformat()
        self._sequence += 1
        seq = self._sequence
        event = PlatformEvent(
            sequence=seq,
            event_id=f"evt-{seq}",
            event_type=clean_type,
            timestamp=ts,
            repository=clean_repo,
            payload=dict(payload or {}),
        )
        self._history.append(event)

        for queue in list(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)

        return event

    def recent_events(
        self,
        *,
        limit: int = 25,
        after_sequence: int | None = None,
        repository: str | None = None,
    ) -> tuple[PlatformEvent, ...]:
        capped = max(1, min(self._max_history, int(limit)))
        items = list(self._history)
        if after_sequence is not None:
            items = [e for e in items if e.sequence > after_sequence]
        if repository is not None and repository.strip():
            target = repository.strip().lower()
            items = [e for e in items if (e.repository or "").lower() == target]
        return tuple(items[-capped:])

    @contextlib.contextmanager
    def subscribe(self) -> Any:
        if len(self._subscribers) >= self._max_subscribers:
            raise SubscriberLimitReachedError("Maximum concurrent SSE subscribers reached.")
        queue: asyncio.Queue[PlatformEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)


def _parse_event_sequence(raw_event_id: str | None) -> int | None:
    if not raw_event_id:
        return None
    cleaned = raw_event_id.strip()
    if cleaned.startswith("evt-"):
        cleaned = cleaned[4:]
    if cleaned.isdigit():
        return int(cleaned)
    return None


def build_events_router(
    runtime: PlatformAuthRuntime,
    event_bus: PlatformEventBus,
    *,
    heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
) -> APIRouter:
    """Create the authenticated `/api/v1/events` SSE and recent-activity router."""
    router = APIRouter(prefix="/api/v1/events", tags=["events"])

    @router.get("/recent")
    async def list_recent_events(
        request: Request,
        limit: int = Query(default=25, ge=1, le=100),
        repository: str | None = None,
    ) -> dict[str, Any]:
        principal = runtime.authenticate_request(request)
        if not principal.has_scope("reviews:read"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Scope 'reviews:read' is required.",
            )
        events = event_bus.recent_events(limit=limit, repository=repository)
        return {
            "events": [e.to_dict() for e in events],
            "subscriber_count": event_bus.subscriber_count,
        }

    @router.get("/stream")
    async def stream_events(
        request: Request,
        repository: str | None = None,
        max_events: int | None = Query(default=None, ge=1, le=100),
    ) -> StreamingResponse:
        principal = runtime.authenticate_request(request)
        if not principal.has_scope("reviews:read"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Scope 'reviews:read' is required.",
            )
        if event_bus.subscriber_count >= event_bus._max_subscribers:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Maximum concurrent SSE subscribers reached.",
            )

        last_seq = _parse_event_sequence(request.headers.get("last-event-id"))
        repo_filter = repository.strip().lower() if (repository and repository.strip()) else None

        async def _event_generator() -> AsyncIterator[str]:
            emitted = 0
            with event_bus.subscribe() as queue:
                connected_payload = json.dumps(
                    {
                        "status": "connected",
                        "user": principal.user.login,
                        "timestamp": datetime.now(UTC).isoformat(),
                    },
                    separators=(",", ":"),
                )
                yield f"event: connected\ndata: {connected_payload}\n\n"
                emitted += 1
                if max_events is not None and emitted >= max_events:
                    return

                if last_seq is not None:
                    missed = event_bus.recent_events(
                        limit=DEFAULT_MAX_HISTORY,
                        after_sequence=last_seq,
                        repository=repository,
                    )
                    for item in missed:
                        yield item.to_sse_frame()
                        emitted += 1
                        if max_events is not None and emitted >= max_events:
                            return

                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        next_event = await asyncio.wait_for(
                            queue.get(),
                            timeout=max(0.05, float(heartbeat_seconds)),
                        )
                    except TimeoutError:
                        yield ": keepalive\n\n"
                        continue

                    if last_seq is not None and next_event.sequence <= last_seq:
                        continue
                    if (
                        repo_filter is not None
                        and (next_event.repository or "").lower() != repo_filter
                    ):
                        continue

                    yield next_event.to_sse_frame()
                    emitted += 1
                    if max_events is not None and emitted >= max_events:
                        return

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router
