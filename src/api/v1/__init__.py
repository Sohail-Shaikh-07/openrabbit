"""Versioned `/api/v1` HTTP and SSE routes for the OpenRabbit Web Platform (v2.4)."""

from __future__ import annotations

from api.v1.analytics_routes import (
    AnalyticsDashboardStore,
    LazyAnalyticsStoreHolder,
    UpsertRepositoryAnalyticsRequest,
    build_analytics_router,
)
from api.v1.approvability_routes import (
    DEFAULT_APPROVABILITY_MARKDOWN,
    ApprovabilityCenterStore,
    LazyApprovabilityStoreHolder,
    build_approvability_router,
    validate_approvability_markdown,
)
from api.v1.auth_routes import PlatformAuthRuntime, build_auth_router
from api.v1.events import (
    PlatformEvent,
    PlatformEventBus,
    SubscriberLimitReachedError,
    build_events_router,
)
from api.v1.inbox_routes import (
    ALL_TRIAGE_BUCKETS,
    LazyInboxStoreHolder,
    PullRequestInboxStore,
    UpsertInboxPrRequest,
    build_inbox_router,
    classify_triage_bucket,
)
from api.v1.inspector_routes import (
    LazyInspectorStoreHolder,
    PrReviewInspectorStore,
    UpsertInspectorReportRequest,
    build_inspector_router,
)
from api.v1.learnings_routes import (
    LazyLearningsStoreHolder,
    LearningsGraphStore,
    UpsertCodeGraphRequest,
    build_learnings_router,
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
from api.v1.security_routes import (
    LazySecurityStoreHolder,
    SecurityDashboardStore,
    UpsertSecurityPostureRequest,
    build_security_router,
)
from api.v1.workspace_routes import (
    LazyWorkspaceStoreHolder,
    WorkspaceConnectionsStore,
    build_workspace_router,
)

__all__ = [
    "ALL_TRIAGE_BUCKETS",
    "DEFAULT_APPROVABILITY_MARKDOWN",
    "AnalyticsDashboardStore",
    "ApprovabilityCenterStore",
    "BulkRepoSettingsPatch",
    "LazyAnalyticsStoreHolder",
    "LazyApprovabilityStoreHolder",
    "LazyGovernanceStoreHolder",
    "LazyInboxStoreHolder",
    "LazyInspectorStoreHolder",
    "LazyLearningsStoreHolder",
    "LazyPersonalSettingsHolder",
    "LazySecurityStoreHolder",
    "LazyWorkspaceStoreHolder",
    "LearningsGraphStore",
    "MultiRepoGovernanceStore",
    "PersonalPreferencesPatch",
    "PersonalSettingsStore",
    "PlatformAuthRuntime",
    "PlatformEvent",
    "PlatformEventBus",
    "PrReviewInspectorStore",
    "PullRequestInboxStore",
    "SecurityDashboardStore",
    "SubscriberLimitReachedError",
    "UpsertCodeGraphRequest",
    "UpsertInboxPrRequest",
    "UpsertInspectorReportRequest",
    "UpsertRepositoryAnalyticsRequest",
    "UpsertSecurityPostureRequest",
    "WorkspaceConnectionsStore",
    "build_analytics_router",
    "build_approvability_router",
    "build_auth_router",
    "build_events_router",
    "build_inbox_router",
    "build_inspector_router",
    "build_learnings_router",
    "build_personal_settings_router",
    "build_repo_settings_router",
    "build_security_router",
    "build_workspace_router",
    "classify_triage_bucket",
    "validate_approvability_markdown",
]
