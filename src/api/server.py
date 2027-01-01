"""Optional FastAPI application for GitHub webhook intake."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from api.auth import PlatformAuthStore
from api.delivery_state import (
    DeliveryStateCapacityError,
    DeliveryStateConflict,
    DeliveryStateError,
    SQLiteDeliveryStateStore,
)
from api.dispatch import (
    WebhookDispatchRequest,
    WebhookEventDispatcher,
    WebhookPayloadError,
)
from api.mcp_routes import build_mcp_router
from api.ui_static import mount_spa_static_ui, resolve_ui_dist_dir
from api.v1.analytics_routes import (
    AnalyticsDashboardStore,
    LazyAnalyticsStoreHolder,
    build_analytics_router,
)
from api.v1.approvability_routes import (
    ApprovabilityCenterStore,
    LazyApprovabilityStoreHolder,
    build_approvability_router,
)
from api.v1.auth_routes import PlatformAuthRuntime, build_auth_router
from api.v1.events import PlatformEventBus, build_events_router
from api.v1.inbox_routes import (
    LazyInboxStoreHolder,
    PullRequestInboxStore,
    build_inbox_router,
)
from api.v1.inspector_routes import (
    LazyInspectorStoreHolder,
    PrReviewInspectorStore,
    build_inspector_router,
)
from api.v1.learnings_routes import (
    LazyLearningsStoreHolder,
    LearningsGraphStore,
    build_learnings_router,
)
from api.v1.personal_settings_routes import (
    LazyPersonalSettingsHolder,
    PersonalSettingsStore,
    build_personal_settings_router,
)
from api.v1.repo_settings_routes import (
    LazyGovernanceStoreHolder,
    MultiRepoGovernanceStore,
    build_repo_settings_router,
)
from api.v1.security_routes import (
    LazySecurityStoreHolder,
    SecurityDashboardStore,
    build_security_router,
)
from api.v1.workspace_routes import (
    LazyWorkspaceStoreHolder,
    WorkspaceConnectionsStore,
    build_workspace_router,
)
from configs import GITHUB_APP_WEBHOOK_EVENTS, Settings
from github_ import (
    GitHubAppCredentialsStore,
    GitHubAppManifestConfig,
    ManifestExchangeError,
    ManifestStateStore,
    build_github_app_manifest,
    exchange_manifest_code,
    is_webhook_event_allowed,
    is_webhook_payload_within_limit,
    render_manifest_registration_page,
    verify_github_webhook_signature,
)
from mcp_server.protocol import LocalReviewCallable, OpenRabbitMcpDispatcher

HEALTH_PATH = "/health"
GITHUB_WEBHOOK_PATH = "/webhooks/github"
GITHUB_APP_SETUP_PATH = "/github-app/setup"
GITHUB_APP_MANIFEST_PATH = "/github-app/manifest"
GITHUB_APP_CALLBACK_PATH = "/github-app/callback"
GITHUB_APP_STATUS_PATH = "/github-app/status"
MAX_DELIVERY_ID_LENGTH = 128

_LOGGER = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    """Small public readiness response without workspace details."""

    status: Literal["ok"] = "ok"
    service: Literal["openrabbit"] = "openrabbit"
    version: str
    webhook_enabled: bool


class WebhookAcceptedResponse(BaseModel):
    """Receipt returned after webhook work is validated and scheduled."""

    status: Literal["accepted"] = "accepted"
    event: str
    delivery_id: str | None
    dispatched: bool = False
    reason: str | None = None


def create_app(
    settings: Settings,
    *,
    webhook_secret: str | bytes | None = None,
    dispatcher: WebhookEventDispatcher | None = None,
    delivery_store: SQLiteDeliveryStateStore | None = None,
    app_credentials_store: GitHubAppCredentialsStore | None = None,
    manifest_state_store: ManifestStateStore | None = None,
    manifest_base_url: str | None = None,
    manifest_http_transport: httpx.AsyncBaseTransport | None = None,
    manifest_setup_token: str | None = None,
    auth_store: PlatformAuthStore | None = None,
    oauth_http_transport: httpx.AsyncBaseTransport | None = None,
    auth_env: dict[str, str] | None = None,
    event_bus: PlatformEventBus | None = None,
    governance_store: MultiRepoGovernanceStore | None = None,
    personal_store: PersonalSettingsStore | None = None,
    workspace_store: WorkspaceConnectionsStore | None = None,
    inbox_store: PullRequestInboxStore | None = None,
    inspector_store: PrReviewInspectorStore | None = None,
    approvability_store: ApprovabilityCenterStore | None = None,
    security_store: SecurityDashboardStore | None = None,
    analytics_store: AnalyticsDashboardStore | None = None,
    learnings_store: LearningsGraphStore | None = None,
    mcp_local_review_runner: LocalReviewCallable | None = None,
    serve_ui: bool = False,
    ui_dist_dir: Path | str | None = None,
) -> FastAPI:
    """Create an application bound to validated OpenRabbit settings."""
    app = FastAPI(
        title="OpenRabbit Webhook Server",
        version=_package_version(),
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    creds_store = app_credentials_store or GitHubAppCredentialsStore(
        settings.resolved_workspace_root() / ".openrabbit" / "github_app.json"
    )
    auth_runtime = PlatformAuthRuntime(
        settings,
        store=auth_store,
        oauth_http_transport=oauth_http_transport,
        env=auth_env,
    )
    bus = event_bus or PlatformEventBus()
    gov_holder = LazyGovernanceStoreHolder(settings, store=governance_store)
    personal_holder = LazyPersonalSettingsHolder(settings, store=personal_store)
    workspace_holder = LazyWorkspaceStoreHolder(settings, store=workspace_store)
    inbox_holder = LazyInboxStoreHolder(settings, store=inbox_store)
    inspector_holder = LazyInspectorStoreHolder(settings, store=inspector_store)
    approvability_holder = LazyApprovabilityStoreHolder(settings, store=approvability_store)
    security_holder = LazySecurityStoreHolder(settings, store=security_store)
    analytics_holder = LazyAnalyticsStoreHolder(settings, store=analytics_store)
    learnings_holder = LazyLearningsStoreHolder(settings, store=learnings_store)
    app.state.auth_runtime = auth_runtime
    app.state.event_bus = bus
    app.state.governance_holder = gov_holder
    app.state.personal_holder = personal_holder
    app.state.workspace_holder = workspace_holder
    app.state.inbox_holder = inbox_holder
    app.state.inspector_holder = inspector_holder
    app.state.approvability_holder = approvability_holder
    app.state.security_holder = security_holder
    app.state.analytics_holder = analytics_holder
    app.state.learnings_holder = learnings_holder
    app.include_router(build_auth_router(auth_runtime))
    app.include_router(build_events_router(auth_runtime, bus))
    app.include_router(build_repo_settings_router(auth_runtime, gov_holder, event_bus=bus))
    app.include_router(build_personal_settings_router(auth_runtime, personal_holder, event_bus=bus))
    app.include_router(
        build_workspace_router(
            auth_runtime,
            workspace_holder,
            creds_store,
            event_bus=bus,
        )
    )
    app.include_router(build_inbox_router(auth_runtime, inbox_holder, event_bus=bus))
    app.include_router(build_inspector_router(auth_runtime, inspector_holder, event_bus=bus))
    app.include_router(
        build_approvability_router(auth_runtime, approvability_holder, event_bus=bus)
    )
    app.include_router(build_security_router(auth_runtime, security_holder, event_bus=bus))
    app.include_router(build_analytics_router(auth_runtime, analytics_holder, event_bus=bus))
    app.include_router(build_learnings_router(auth_runtime, learnings_holder, event_bus=bus))
    mcp_dispatcher = OpenRabbitMcpDispatcher(
        settings,
        inspector_holder=inspector_holder,
        security_holder=security_holder,
        analytics_holder=analytics_holder,
        learnings_holder=learnings_holder,
        local_review_runner=mcp_local_review_runner,
        allow_custom_workspace=False,
    )
    app.state.mcp_dispatcher = mcp_dispatcher
    app.include_router(build_mcp_router(auth_runtime, mcp_dispatcher))
    state_store = manifest_state_store or ManifestStateStore()
    registration_lock = asyncio.Lock()
    expected_setup_token = (
        manifest_setup_token
        if manifest_setup_token is not None
        else os.environ.get("OPENRABBIT_SETUP_TOKEN")
    )

    def _verify_setup_token(request: Request, token: str | None) -> bool:
        if not expected_setup_token:
            return False
        provided = request.headers.get("x-openrabbit-setup-token") or token
        if not provided:
            return False
        return hmac.compare_digest(
            provided.encode("utf-8"),
            expected_setup_token.encode("utf-8"),
        )

    @app.get(HEALTH_PATH, response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(
            version=app.version,
            webhook_enabled=settings.webhook.enabled,
        )

    @app.get(GITHUB_APP_MANIFEST_PATH)
    async def github_app_manifest(
        request: Request,
        org: str | None = None,
        name: str = "OpenRabbit Code Reviewer",
    ) -> dict[str, Any]:
        base = manifest_base_url or str(request.base_url).rstrip("/")
        config = GitHubAppManifestConfig(
            base_url=base,
            app_name=name,
            organization=org,
        )
        return build_github_app_manifest(config)

    @app.get(GITHUB_APP_SETUP_PATH, response_class=HTMLResponse)
    async def github_app_setup(
        request: Request,
        org: str | None = None,
        name: str = "OpenRabbit Code Reviewer",
        token: str | None = None,
    ) -> HTMLResponse:
        if expected_setup_token and not _verify_setup_token(request, token):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Valid operator setup token is required.",
            )
        already_registered = creds_store.load() is not None
        if already_registered and not expected_setup_token:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "GitHub App is already registered. Configure "
                    "OPENRABBIT_SETUP_TOKEN or remove existing credentials "
                    "to re-register."
                ),
            )
        base = manifest_base_url or str(request.base_url).rstrip("/")
        config = GitHubAppManifestConfig(
            base_url=base,
            app_name=name,
            organization=org,
        )
        state = state_store.issue(allow_replace=bool(already_registered and expected_setup_token))
        return HTMLResponse(content=render_manifest_registration_page(config, state=state))

    @app.get(GITHUB_APP_CALLBACK_PATH, response_class=HTMLResponse)
    async def github_app_callback(
        code: str | None = None,
        state: str | None = None,
    ) -> HTMLResponse:
        valid_state, allow_replace = state_store.consume_with_flags(state)
        if not valid_state:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired GitHub App registration state.",
            )
        async with registration_lock:
            if creds_store.load() is not None and not allow_replace:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "GitHub App is already registered and cannot be "
                        "overwritten without operator authorization."
                    ),
                )
            if not code or not code.strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Missing GitHub App manifest conversion code.",
                )
            try:
                credentials = await exchange_manifest_code(
                    code,
                    transport=manifest_http_transport,
                )
            except ManifestExchangeError as exc:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=str(exc),
                ) from exc
            try:
                creds_store.save(credentials, overwrite=allow_replace)
            except FileExistsError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "GitHub App is already registered and cannot be "
                        "overwritten without operator authorization."
                    ),
                ) from exc
        summary = credentials.public_summary()
        app_slug = html.escape(str(summary["slug"]))
        app_id = html.escape(str(summary["app_id"]))
        return HTMLResponse(
            content=(
                "<!DOCTYPE html><html lang='en'><body>"
                "<h1>OpenRabbit GitHub App Registered</h1>"
                f"<p>App <strong>{app_slug}</strong> (ID {app_id}) is saved locally.</p>"
                "</body></html>"
            )
        )

    @app.get(GITHUB_APP_STATUS_PATH)
    async def github_app_status() -> dict[str, Any]:
        return creds_store.load_summary()

    @app.post(
        GITHUB_WEBHOOK_PATH,
        response_model=WebhookAcceptedResponse,
        response_model_exclude_none=True,
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def github_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> WebhookAcceptedResponse:
        if not settings.webhook.enabled:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GitHub webhook mode is disabled.",
            )
        effective_secret: str | bytes | None = webhook_secret
        using_app_credentials = False
        stored_app_id: int | None = None
        if not effective_secret:
            stored_creds = creds_store.load()
            if stored_creds is not None and stored_creds.webhook_secret:
                effective_secret = stored_creds.webhook_secret
                using_app_credentials = True
                stored_app_id = stored_creds.app_id
        if not effective_secret:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GitHub webhook secret is unavailable.",
            )

        _reject_oversized_content_length(
            request.headers.get("content-length"),
            settings.webhook.max_payload_bytes,
        )
        payload = await _read_bounded_payload(
            request,
            settings.webhook.max_payload_bytes,
        )

        signature = request.headers.get("x-hub-signature-256")
        if not verify_github_webhook_signature(payload, signature, effective_secret):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="GitHub webhook signature is invalid.",
            )

        effective_allowed_events = (
            GITHUB_APP_WEBHOOK_EVENTS
            if using_app_credentials and "allowed_events" not in settings.webhook.model_fields_set
            else settings.webhook.allowed_events
        )
        event_name = _normalized_event_name(request.headers.get("x-github-event"))
        if event_name is None or not is_webhook_event_allowed(
            event_name,
            effective_allowed_events,
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="GitHub webhook event is missing or unsupported.",
            )

        delivery_id = _validated_delivery_id(request.headers.get("x-github-delivery"))
        parsed_payload = _parse_payload_object(payload)
        if dispatcher is None:
            dispatch_plan = None
        else:
            try:
                if stored_app_id is not None and isinstance(dispatcher, WebhookEventDispatcher):
                    dispatch_plan = dispatcher.prepare(
                        event_name,
                        parsed_payload,
                        expected_app_id=stored_app_id,
                    )
                else:
                    dispatch_plan = dispatcher.prepare(event_name, parsed_payload)
            except WebhookPayloadError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(exc),
                ) from exc
        if dispatch_plan is None:
            _log_accepted_delivery(event_name, delivery_id)
            return WebhookAcceptedResponse(
                event=event_name,
                delivery_id=delivery_id,
            )
        delivery_claim = None
        if delivery_store is not None and dispatch_plan.request is not None:
            if delivery_id is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Actionable GitHub webhooks require a delivery ID.",
                )
            try:
                delivery_claim = delivery_store.claim(
                    delivery_id=delivery_id,
                    event_name=event_name,
                    repository=dispatch_plan.repository,
                    pr_number=dispatch_plan.request.pr_number,
                    operation=_delivery_operation(dispatch_plan.request),
                )
            except DeliveryStateConflict as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc
            except DeliveryStateCapacityError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=str(exc),
                ) from exc
            except DeliveryStateError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Webhook delivery state is unavailable.",
                ) from exc
        elif delivery_store is not None and delivery_id is not None:
            try:
                delivery_claim = delivery_store.record_ignored(
                    delivery_id=delivery_id,
                    event_name=event_name,
                    repository=dispatch_plan.repository,
                    pr_number=_optional_pr_number(parsed_payload),
                    operation=dispatch_plan.reason,
                    reason=dispatch_plan.reason,
                )
            except DeliveryStateConflict as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc
            except DeliveryStateCapacityError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=str(exc),
                ) from exc
            except DeliveryStateError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Webhook delivery state is unavailable.",
                ) from exc
        _log_accepted_delivery(event_name, delivery_id)
        if dispatch_plan.request is None:
            return WebhookAcceptedResponse(
                event=event_name,
                delivery_id=delivery_id,
                reason=(delivery_claim.reason if delivery_claim else dispatch_plan.reason),
            )
        if delivery_claim is not None and not delivery_claim.claimed:
            return WebhookAcceptedResponse(
                event=event_name,
                delivery_id=delivery_id,
                reason=delivery_claim.reason,
            )
        assert dispatcher is not None
        background_tasks.add_task(
            _dispatch_safely,
            dispatcher,
            dispatch_plan.request,
            delivery_id,
            delivery_store,
            bus,
        )
        return WebhookAcceptedResponse(
            event=event_name,
            delivery_id=delivery_id,
            dispatched=True,
            reason=(delivery_claim.reason if delivery_claim else dispatch_plan.reason),
        )

    mounted_ui_dir: Path | None = None
    if ui_dist_dir is not None:
        mounted_ui_dir = mount_spa_static_ui(app, ui_dist_dir)
    elif serve_ui:
        resolved_ui = resolve_ui_dist_dir(
            settings.resolved_workspace_root(),
            env=auth_env,
        )
        if resolved_ui is None:
            raise FileNotFoundError(
                "Compiled Web Platform dist/ directory not found; run 'npm --prefix web run build' "
                "or set OPENRABBIT_UI_DIST."
            )
        mounted_ui_dir = mount_spa_static_ui(app, resolved_ui)
    app.state.ui_dist_dir = mounted_ui_dir

    return app


def _package_version() -> str:
    try:
        return version("openrabbit")
    except PackageNotFoundError:  # pragma: no cover - source checkout fallback
        return "0.0.0+local"


def _reject_oversized_content_length(value: str | None, maximum: int) -> None:
    if value is None:
        return
    try:
        content_length = int(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Content-Length must be a non-negative integer.",
        ) from exc
    if content_length < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Content-Length must be a non-negative integer.",
        )
    if content_length > maximum:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="GitHub webhook payload exceeds the configured limit.",
        )


async def _read_bounded_payload(request: Request, maximum: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        if chunk and not is_webhook_payload_within_limit(chunk, maximum - size):
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="GitHub webhook payload exceeds the configured limit.",
            )
        size += len(chunk)
        chunks.append(chunk)
    return b"".join(chunks)


def _normalized_event_name(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    return normalized or None


def _validated_delivery_id(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if len(normalized) > MAX_DELIVERY_ID_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="GitHub delivery ID exceeds the supported length.",
        )
    return normalized


def _parse_payload_object(payload: bytes) -> dict[str, object]:
    try:
        parsed = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="GitHub webhook payload must be valid JSON.",
        ) from exc
    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="GitHub webhook payload must be a JSON object.",
        )
    return parsed


async def _dispatch_safely(
    dispatcher: WebhookEventDispatcher,
    request: WebhookDispatchRequest,
    delivery_id: str | None,
    delivery_store: SQLiteDeliveryStateStore | None = None,
    event_bus: PlatformEventBus | None = None,
) -> None:
    if event_bus is not None:
        event_bus.publish(
            "webhook.dispatch_started",
            {
                "pr_number": request.pr_number,
                "delivery_id": delivery_id,
                "operation": _delivery_operation(request),
            },
            repository=request.repository,
        )
    try:
        await dispatcher.dispatch(request)
    except Exception as exc:
        if event_bus is not None:
            event_bus.publish(
                "webhook.dispatch_failed",
                {
                    "pr_number": request.pr_number,
                    "delivery_id": delivery_id,
                    "error_type": type(exc).__name__,
                },
                repository=request.repository,
            )
        if delivery_store is not None and delivery_id is not None:
            try:
                delivery_store.mark_failed(delivery_id, error_type=type(exc).__name__)
            except DeliveryStateError as state_exc:
                _log_delivery_state_failure(
                    delivery_id=delivery_id,
                    operation="mark_failed",
                    error=state_exc,
                )
        _LOGGER.error(
            "GitHub webhook dispatch failed event_repo=%s pr=%s delivery_id=%s error_type=%s",
            request.repository,
            request.pr_number,
            delivery_id or "missing",
            type(exc).__name__,
        )
    else:
        if event_bus is not None:
            event_bus.publish(
                "webhook.dispatch_succeeded",
                {
                    "pr_number": request.pr_number,
                    "delivery_id": delivery_id,
                    "operation": _delivery_operation(request),
                },
                repository=request.repository,
            )
        if delivery_store is not None and delivery_id is not None:
            try:
                delivery_store.mark_succeeded(delivery_id)
            except DeliveryStateError as exc:
                _log_delivery_state_failure(
                    delivery_id=delivery_id,
                    operation="mark_succeeded",
                    error=exc,
                )


def _delivery_operation(request: WebhookDispatchRequest) -> str:
    if request.installation_event is not None:
        ev = request.installation_event
        return f"{ev.event_name}:{ev.action}:{ev.installation_id}"
    if request.review_thread_event is not None:
        ev_thread = request.review_thread_event
        digest = hashlib.sha256(ev_thread.thread_node_id.encode("utf-8")).hexdigest()[:16]
        return f"review_thread:{ev_thread.action}:{digest}"
    if request.review_comment_event is not None:
        ev_comment = request.review_comment_event
        return f"{ev_comment.event_name}:{ev_comment.action}:{ev_comment.comment_id}"
    if request.check_run_event is not None:
        ev_check = request.check_run_event
        return f"{ev_check.event_name}:{ev_check.action}:{ev_check.target_id}"
    if request.push_event is not None:
        ev_push = request.push_event
        ref_digest = hashlib.sha256(ev_push.ref.encode("utf-8")).hexdigest()[:12]
        return f"push:{ref_digest}:{ev_push.after_sha[:12]}"
    if request.event_kind is not None:
        return request.event_kind
    if request.source_comment_id is not None:
        return f"issue_comment:{request.source_comment_id}"
    return "pull_request_updated"


def _log_accepted_delivery(event_name: str, delivery_id: str | None) -> None:
    _LOGGER.info(
        "Accepted GitHub webhook delivery event=%s delivery_id=%s",
        event_name,
        delivery_id or "missing",
    )


def _optional_pr_number(payload: dict[str, object]) -> int | None:
    for key in ("pull_request", "issue"):
        value = payload.get(key)
        if not isinstance(value, dict):
            continue
        number = value.get("number")
        if isinstance(number, int) and not isinstance(number, bool) and number > 0:
            return number
    for check_key in ("check_run", "check_suite"):
        check_obj = payload.get(check_key)
        if not isinstance(check_obj, dict):
            continue
        prs = check_obj.get("pull_requests")
        if isinstance(prs, list) and prs and isinstance(prs[0], dict):
            number = prs[0].get("number")
            if isinstance(number, int) and not isinstance(number, bool) and number > 0:
                return number
    return None


def _log_delivery_state_failure(
    *,
    delivery_id: str,
    operation: str,
    error: DeliveryStateError,
) -> None:
    _LOGGER.error(
        "GitHub webhook delivery state update failed delivery_id=%s operation=%s error_type=%s",
        delivery_id,
        operation,
        type(error).__name__,
    )
