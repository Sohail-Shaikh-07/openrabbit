"""Versioned `/api/v1` HTTP and SSE routes for the OpenRabbit Web Platform (v2.4)."""

from __future__ import annotations

from api.v1.auth_routes import PlatformAuthRuntime, build_auth_router
from api.v1.events import (
    PlatformEvent,
    PlatformEventBus,
    SubscriberLimitReachedError,
    build_events_router,
)

__all__ = [
    "PlatformAuthRuntime",
    "PlatformEvent",
    "PlatformEventBus",
    "SubscriberLimitReachedError",
    "build_auth_router",
    "build_events_router",
]
