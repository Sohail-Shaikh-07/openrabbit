"""Versioned `/api/v1` HTTP and SSE routes for the OpenRabbit Web Platform (v2.4)."""

from __future__ import annotations

from api.v1.auth_routes import PlatformAuthRuntime, build_auth_router
from api.v1.events import (
    PlatformEvent,
    PlatformEventBus,
    SubscriberLimitReachedError,
    build_events_router,
)
from api.v1.repo_settings_routes import (
    BulkRepoSettingsPatch,
    LazyGovernanceStoreHolder,
    MultiRepoGovernanceStore,
    build_repo_settings_router,
)

__all__ = [
    "BulkRepoSettingsPatch",
    "LazyGovernanceStoreHolder",
    "MultiRepoGovernanceStore",
    "PlatformAuthRuntime",
    "PlatformEvent",
    "PlatformEventBus",
    "SubscriberLimitReachedError",
    "build_auth_router",
    "build_events_router",
    "build_repo_settings_router",
]
