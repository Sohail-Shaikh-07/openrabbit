"""Versioned `/api/v1` HTTP and SSE routes for the OpenRabbit Web Platform (v2.4)."""

from __future__ import annotations

from api.v1.auth_routes import PlatformAuthRuntime, build_auth_router
from api.v1.events import (
    PlatformEvent,
    PlatformEventBus,
    SubscriberLimitReachedError,
    build_events_router,
)
from api.v1.personal_settings_routes import (
    LazyPersonalSettingsHolder,
    PersonalPreferencesPatch,
    PersonalSettingsStore,
    build_personal_settings_router,
)
from api.v1.repo_settings_routes import (
    BulkRepoSettingsPatch,
    LazyGovernanceStoreHolder,
    MultiRepoGovernanceStore,
    build_repo_settings_router,
)
from api.v1.workspace_routes import (
    LazyWorkspaceStoreHolder,
    WorkspaceConnectionsStore,
    build_workspace_router,
)

__all__ = [
    "BulkRepoSettingsPatch",
    "LazyGovernanceStoreHolder",
    "LazyPersonalSettingsHolder",
    "LazyWorkspaceStoreHolder",
    "MultiRepoGovernanceStore",
    "PersonalPreferencesPatch",
    "PersonalSettingsStore",
    "PlatformAuthRuntime",
    "PlatformEvent",
    "PlatformEventBus",
    "SubscriberLimitReachedError",
    "WorkspaceConnectionsStore",
    "build_auth_router",
    "build_events_router",
    "build_personal_settings_router",
    "build_repo_settings_router",
    "build_workspace_router",
]
