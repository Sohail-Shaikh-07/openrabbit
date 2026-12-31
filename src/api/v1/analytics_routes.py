"""Executive Status Feed, Release Summaries, DORA & Digest Preview API (OP-216).

Exposes `/api/v1/analytics` endpoints backed directly by
:mod:`analytics.executive_status` and :mod:`analytics.dora_digests`:

* ``GET/PUT /api/v1/analytics/repositories/{owner}/{repo}``: computes live
  Macroscope-style Executive ``Status`` workstreams, 7-category engineering
  focus breakdowns, ``all`` vs ``shipped`` squash-deduplicated effort, Release
  Ref Pattern windows, 4-key DORA scorecards, and PR turnaround/AI velocity.
* ``GET /api/v1/analytics/dora/{owner}/{repo}``: returns the 4-key DORA and PR
  velocity scorecard for a repository.
* ``POST /api/v1/analytics/digest-preview``: generates injection-safe Slack
  Block Kit and Discord Webhook Embed payloads for scheduled digests.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from analytics.dora_digests import (
    DeploymentEventInput,
    DigestCadenceKind,
    DigestReport,
    IncidentRecoveryInput,
    PullRequestLifecycleInput,
    build_discord_digest_payload,
    build_slack_digest_payload,
    compute_dora_metrics,
    compute_pr_velocity_metrics,
)
from analytics.executive_status import (
    DEFAULT_RELEASE_REF_PATTERNS,
    ActivityCommitInput,
    ActivityPullRequestInput,
    EffortMode,
    ReleaseRefKind,
    ReleaseRefRecord,
    build_executive_status_report,
    render_executive_status_markdown,
)
from api.v1.auth_routes import PlatformAuthRuntime
from api.v1.events import PlatformEventBus
from configs.schema import parse_owner_repo
from configs.settings import Settings
from github_.inline_comments import normalize_repo_path


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_repo(raw: str) -> tuple[str, str]:
    owner, repo = parse_owner_repo(raw, field_name="repository")
    canonical = f"{owner}/{repo}"
    return canonical.lower(), canonical


def _parse_dt(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class AnalyticsCommitPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha: str = Field(min_length=7, max_length=64)
    message: str = Field(min_length=1, max_length=500)
    authored_at: str
    author_login: str = Field(default="developer", max_length=80)
    author_name: str = Field(default="", max_length=120)
    branch: str = Field(default="main", max_length=120)
    is_landed: bool = True
    is_merge_commit: bool = False
    pull_request_number: int | None = Field(default=None, ge=1)
    changed_files: list[str] = Field(default_factory=list, max_length=200)
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    labels: list[str] = Field(default_factory=list, max_length=30)

    @field_validator("authored_at")
    @classmethod
    def _validate_dt(cls, value: str) -> str:
        _parse_dt(value)
        return value

    @field_validator("changed_files")
    @classmethod
    def _validate_files(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for raw in values:
            norm = normalize_repo_path(raw)
            if not norm or norm.startswith("/") or ".." in norm.split("/"):
                raise ValueError("changed_files must contain safe repository-relative paths")
            out.append(norm)
        return out

    def to_engine_commit(self) -> ActivityCommitInput:
        return ActivityCommitInput(
            sha=self.sha,
            message=self.message,
            authored_at=_parse_dt(self.authored_at),
            author_login=self.author_login,
            author_name=self.author_name,
            branch=self.branch,
            is_landed=self.is_landed,
            is_merge_commit=self.is_merge_commit,
            pull_request_number=self.pull_request_number,
            changed_files=tuple(self.changed_files),
            additions=self.additions,
            deletions=self.deletions,
            labels=tuple(self.labels),
        )


class AnalyticsPrPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: int = Field(ge=1, le=10_000_000)
    title: str = Field(min_length=1, max_length=300)
    author_login: str = Field(min_length=1, max_length=80)
    created_at: str
    first_commit_at: str | None = None
    first_review_at: str | None = None
    first_ai_review_at: str | None = None
    approved_at: str | None = None
    merged_at: str | None = None
    deployed_at: str | None = None
    closed_at: str | None = None
    merged: bool = False
    is_draft: bool = False
    base_ref: str = Field(default="main", max_length=120)
    head_ref: str = Field(default="", max_length=120)
    review_cycles: int = Field(default=1, ge=0)
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    changed_files: list[str] = Field(default_factory=list, max_length=200)
    commit_shas: list[str] = Field(default_factory=list, max_length=100)
    ai_findings_total: int = Field(default=0, ge=0)
    ai_findings_fixed: int = Field(default=0, ge=0)
    auto_approved: bool = False
    is_hotfix_or_revert: bool = False

    @field_validator(
        "created_at",
        "first_commit_at",
        "first_review_at",
        "first_ai_review_at",
        "approved_at",
        "merged_at",
        "deployed_at",
        "closed_at",
    )
    @classmethod
    def _validate_optional_dt(cls, value: str | None) -> str | None:
        if value is not None:
            _parse_dt(value)
        return value

    def to_status_pr(self) -> ActivityPullRequestInput:
        return ActivityPullRequestInput(
            number=self.number,
            title=self.title,
            author_login=self.author_login,
            created_at=_parse_dt(self.created_at),
            merged_at=_parse_dt(self.merged_at) if self.merged_at else None,
            merged=self.merged,
            base_ref=self.base_ref,
            head_ref=self.head_ref,
            changed_files=tuple(self.changed_files),
            additions=self.additions,
            deletions=self.deletions,
            commit_shas=tuple(self.commit_shas),
        )

    def to_lifecycle_pr(self) -> PullRequestLifecycleInput:
        return PullRequestLifecycleInput(
            number=self.number,
            title=self.title,
            author_login=self.author_login,
            created_at=_parse_dt(self.created_at),
            first_commit_at=(_parse_dt(self.first_commit_at) if self.first_commit_at else None),
            first_review_at=(_parse_dt(self.first_review_at) if self.first_review_at else None),
            first_ai_review_at=(
                _parse_dt(self.first_ai_review_at) if self.first_ai_review_at else None
            ),
            approved_at=_parse_dt(self.approved_at) if self.approved_at else None,
            merged_at=_parse_dt(self.merged_at) if self.merged_at else None,
            deployed_at=_parse_dt(self.deployed_at) if self.deployed_at else None,
            closed_at=_parse_dt(self.closed_at) if self.closed_at else None,
            merged=self.merged,
            is_draft=self.is_draft,
            base_ref=self.base_ref,
            review_cycles=self.review_cycles,
            additions=self.additions,
            deletions=self.deletions,
            changed_files_count=max(len(self.changed_files), 1 if self.additions else 0),
            ai_findings_total=self.ai_findings_total,
            ai_findings_fixed=self.ai_findings_fixed,
            auto_approved=self.auto_approved,
            is_hotfix_or_revert=self.is_hotfix_or_revert,
        )


class AnalyticsReleaseRefPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref_name: str = Field(min_length=1, max_length=160)
    released_at: str
    target_sha: str | None = Field(default=None, max_length=64)
    kind: ReleaseRefKind = "tag"

    @field_validator("released_at")
    @classmethod
    def _validate_dt(cls, value: str) -> str:
        _parse_dt(value)
        return value

    def to_engine_ref(self) -> ReleaseRefRecord:
        return ReleaseRefRecord(
            ref_name=self.ref_name,
            released_at=_parse_dt(self.released_at),
            target_sha=self.target_sha,
            kind=self.kind,
        )


class AnalyticsDeploymentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deployment_id: str = Field(min_length=1, max_length=80)
    deployed_at: str
    environment: str = Field(default="production", max_length=60)
    sha: str | None = Field(default=None, max_length=64)
    release_ref: str | None = Field(default=None, max_length=120)
    succeeded: bool = True
    caused_incident: bool = False
    recovered_at: str | None = None

    @field_validator("deployed_at", "recovered_at")
    @classmethod
    def _validate_optional_dt(cls, value: str | None) -> str | None:
        if value is not None:
            _parse_dt(value)
        return value

    def to_engine_deployment(self) -> DeploymentEventInput:
        return DeploymentEventInput(
            deployment_id=self.deployment_id,
            deployed_at=_parse_dt(self.deployed_at),
            environment=self.environment,
            sha=self.sha,
            release_ref=self.release_ref,
            succeeded=self.succeeded,
            caused_incident=self.caused_incident,
            recovered_at=_parse_dt(self.recovered_at) if self.recovered_at else None,
        )


class AnalyticsIncidentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(min_length=1, max_length=80)
    started_at: str
    resolved_at: str | None = None
    failed_deployment_id: str | None = Field(default=None, max_length=80)
    resolving_pr_number: int | None = Field(default=None, ge=1)
    summary: str = Field(default="", max_length=300)

    @field_validator("started_at", "resolved_at")
    @classmethod
    def _validate_optional_dt(cls, value: str | None) -> str | None:
        if value is not None:
            _parse_dt(value)
        return value

    def to_engine_incident(self) -> IncidentRecoveryInput:
        return IncidentRecoveryInput(
            incident_id=self.incident_id,
            started_at=_parse_dt(self.started_at),
            resolved_at=_parse_dt(self.resolved_at) if self.resolved_at else None,
            failed_deployment_id=self.failed_deployment_id,
            resolving_pr_number=self.resolving_pr_number,
            summary=self.summary,
        )


class UpsertRepositoryAnalyticsRequest(BaseModel):
    """Persist engineering activity telemetry for Executive Status & DORA computation."""

    model_config = ConfigDict(extra="forbid")

    period_start: str = "2026-12-17T00:00:00Z"
    period_end: str = "2026-12-31T23:59:59Z"
    release_ref_patterns: list[str] = Field(
        default_factory=lambda: list(DEFAULT_RELEASE_REF_PATTERNS),
        max_length=30,
    )
    commits: list[AnalyticsCommitPayload] = Field(default_factory=list, max_length=1_000)
    pull_requests: list[AnalyticsPrPayload] = Field(default_factory=list, max_length=500)
    release_refs: list[AnalyticsReleaseRefPayload] = Field(default_factory=list, max_length=100)
    deployments: list[AnalyticsDeploymentPayload] = Field(default_factory=list, max_length=300)
    incidents: list[AnalyticsIncidentPayload] = Field(default_factory=list, max_length=100)

    @field_validator("period_start", "period_end")
    @classmethod
    def _validate_period_dt(cls, value: str) -> str:
        _parse_dt(value)
        return value


class DigestPreviewRequest(BaseModel):
    """Request payload for Slack Block Kit & Discord Embed digest previews."""

    model_config = ConfigDict(extra="forbid")

    repository: str = "Sohail-Shaikh-07/openrabbit"
    cadence: DigestCadenceKind = "weekly"
    effort_mode: EffortMode = "shipped"
    period_key: str = Field(default="2026-W53", min_length=1, max_length=40)

    @field_validator("repository")
    @classmethod
    def _validate_repo(cls, value: str) -> str:
        _, canonical = _normalize_repo(value)
        return canonical


def _default_analytics_payload() -> UpsertRepositoryAnalyticsRequest:
    return UpsertRepositoryAnalyticsRequest(
        period_start="2026-12-17T00:00:00Z",
        period_end="2026-12-31T23:59:59Z",
        release_ref_patterns=["v[0-9]*", "release/*"],
        commits=[
            AnalyticsCommitPayload(
                sha="10f1869a1b2c3d",
                message="feat(op-204): add executive status and release ref summary engine (#377)",
                authored_at="2026-12-28T14:00:00Z",
                author_login="sohail-shaikh-07",
                author_name="Sohail Shaikh",
                pull_request_number=377,
                changed_files=[
                    "src/analytics/executive_status.py",
                    "tests/analytics/test_executive_status.py",
                ],
                additions=940,
                deletions=12,
            ),
            AnalyticsCommitPayload(
                sha="69b2f09b2c3d4e",
                message="feat(op-205): add DORA metrics and scheduled Slack/Discord digests (#379)",
                authored_at="2026-12-29T16:30:00Z",
                author_login="sohail-shaikh-07",
                author_name="Sohail Shaikh",
                pull_request_number=379,
                changed_files=[
                    "src/analytics/dora_digests.py",
                    "tests/analytics/test_dora_digests.py",
                ],
                additions=860,
                deletions=18,
            ),
            AnalyticsCommitPayload(
                sha="1da8f6dc3d4e5f",
                message="feat(op-207): harden Web Platform GitHub OAuth PKCE and CSRF auth (#383)",
                authored_at="2026-12-30T11:15:00Z",
                author_login="alex-sec",
                author_name="Alex Security",
                pull_request_number=383,
                changed_files=["src/api/auth.py", "src/api/v1/auth_routes.py"],
                additions=720,
                deletions=8,
                labels=["security"],
            ),
            AnalyticsCommitPayload(
                sha="fe991122aabbcc",
                message="wip(web): prototype Playwright E2E harness on feature branch",
                authored_at="2026-12-30T20:00:00Z",
                author_login="alex-sec",
                author_name="Alex Security",
                branch="feature/e2e-wip",
                is_landed=False,
                changed_files=["web/vite.config.ts"],
                additions=85,
                deletions=4,
            ),
        ],
        pull_requests=[
            AnalyticsPrPayload(
                number=377,
                title="[OP-204] Executive Status workstream and Release Ref engine",
                author_login="sohail-shaikh-07",
                created_at="2026-12-28T11:00:00Z",
                first_commit_at="2026-12-28T10:30:00Z",
                first_ai_review_at="2026-12-28T11:02:00Z",
                first_review_at="2026-12-28T11:02:00Z",
                merged_at="2026-12-28T14:00:00Z",
                deployed_at="2026-12-30T08:00:00Z",
                merged=True,
                additions=940,
                deletions=12,
                changed_files=["src/analytics/executive_status.py"],
                commit_shas=["10f1869a1b2c3d"],
                ai_findings_total=2,
                ai_findings_fixed=2,
                auto_approved=False,
            ),
            AnalyticsPrPayload(
                number=379,
                title="[OP-205] DORA metrics and scheduled digest delivery",
                author_login="sohail-shaikh-07",
                created_at="2026-12-29T13:30:00Z",
                first_commit_at="2026-12-29T13:00:00Z",
                first_ai_review_at="2026-12-29T13:31:30Z",
                first_review_at="2026-12-29T13:31:30Z",
                merged_at="2026-12-29T16:30:00Z",
                deployed_at="2026-12-30T08:00:00Z",
                merged=True,
                additions=860,
                deletions=18,
                changed_files=["src/analytics/dora_digests.py"],
                commit_shas=["69b2f09b2c3d4e"],
                ai_findings_total=1,
                ai_findings_fixed=1,
                auto_approved=True,
            ),
            AnalyticsPrPayload(
                number=383,
                title="[OP-207] GitHub OAuth PKCE, RBAC, and Active Sessions API",
                author_login="alex-sec",
                created_at="2026-12-30T09:00:00Z",
                first_commit_at="2026-12-30T08:30:00Z",
                first_ai_review_at="2026-12-30T09:02:00Z",
                first_review_at="2026-12-30T09:02:00Z",
                merged_at="2026-12-30T11:15:00Z",
                deployed_at="2026-12-30T18:00:00Z",
                merged=True,
                additions=720,
                deletions=8,
                changed_files=["src/api/auth.py", "src/api/v1/auth_routes.py"],
                commit_shas=["1da8f6dc3d4e5f"],
                ai_findings_total=2,
                ai_findings_fixed=2,
                auto_approved=False,
            ),
        ],
        release_refs=[
            AnalyticsReleaseRefPayload(
                ref_name="refs/tags/v2.3.0",
                released_at="2026-12-30T08:00:00Z",
                target_sha="69b2f09b2c3d4e",
                kind="tag",
            ),
        ],
        deployments=[
            AnalyticsDeploymentPayload(
                deployment_id="deploy-v2.3.0",
                deployed_at="2026-12-30T08:00:00Z",
                release_ref="v2.3.0",
                succeeded=True,
            ),
            AnalyticsDeploymentPayload(
                deployment_id="deploy-v2.4-alpha1",
                deployed_at="2026-12-30T18:00:00Z",
                succeeded=True,
            ),
            AnalyticsDeploymentPayload(
                deployment_id="deploy-v2.4-alpha2",
                deployed_at="2026-12-31T06:00:00Z",
                succeeded=True,
            ),
        ],
        incidents=[],
    )


def _compute_analytics_bundle(
    repository: str,
    payload: UpsertRepositoryAnalyticsRequest,
    *,
    effort_mode: EffortMode = "all",
    area_filter: str | None = None,
) -> tuple[Any, str, Any, Any]:
    start_dt = _parse_dt(payload.period_start)
    end_dt = _parse_dt(payload.period_end)
    commits = [c.to_engine_commit() for c in payload.commits]
    status_prs = [p.to_status_pr() for p in payload.pull_requests]
    lifecycle_prs = [p.to_lifecycle_pr() for p in payload.pull_requests]
    rel_refs = [r.to_engine_ref() for r in payload.release_refs]
    deployments = [d.to_engine_deployment() for d in payload.deployments]
    incidents = [i.to_engine_incident() for i in payload.incidents]

    exec_report = build_executive_status_report(
        repository=repository,
        commits=commits,
        pull_requests=status_prs,
        release_refs=rel_refs,
        period_start=start_dt,
        period_end=end_dt,
        effort_mode=effort_mode,
        release_ref_patterns=payload.release_ref_patterns,
        area_filter=area_filter,
    )
    exec_md = render_executive_status_markdown(exec_report)
    dora_report = compute_dora_metrics(
        repository=repository,
        period_start=start_dt,
        period_end=end_dt,
        deployments=deployments,
        release_refs=rel_refs,
        release_ref_patterns=payload.release_ref_patterns,
        pull_requests=lifecycle_prs,
        incidents=incidents,
    )
    velocity_report = compute_pr_velocity_metrics(
        repository=repository,
        period_start=start_dt,
        period_end=end_dt,
        pull_requests=lifecycle_prs,
    )
    return exec_report, exec_md, dora_report, velocity_report


class AnalyticsDashboardStore:
    """SQLite persistence for repository Executive Status and DORA telemetry."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS analytics_repositories (
                    repo_key TEXT PRIMARY KEY,
                    repository TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """)

    def _load_or_default(
        self,
        repository: str,
    ) -> tuple[str, UpsertRepositoryAnalyticsRequest, bool, str, str | None]:
        repo_key, canonical = _normalize_repo(repository)
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT repository, payload_json, updated_by, updated_at
                FROM analytics_repositories WHERE repo_key = ?
                """,
                (repo_key,),
            ).fetchone()
        if row is not None:
            parsed = UpsertRepositoryAnalyticsRequest.model_validate(
                json.loads(str(row["payload_json"]))
            )
            return (
                str(row["repository"]),
                parsed,
                False,
                str(row["updated_by"]),
                str(row["updated_at"]),
            )
        return canonical, _default_analytics_payload(), True, "default", None

    def get_repository_analytics(
        self,
        repository: str,
        *,
        effort_mode: EffortMode = "all",
        area_filter: str | None = None,
    ) -> dict[str, Any]:
        canonical, payload, is_default, updated_by, updated_at = self._load_or_default(repository)
        exec_rep, exec_md, dora_rep, vel_rep = _compute_analytics_bundle(
            canonical,
            payload,
            effort_mode=effort_mode,
            area_filter=area_filter,
        )
        return {
            "repository": canonical,
            "is_default": is_default,
            "updated_by": updated_by,
            "updated_at": updated_at,
            "executive_status": exec_rep.to_dict(),
            "status_markdown": exec_md,
            "dora": dora_rep.to_dict(),
            "velocity": vel_rep.to_dict(),
        }

    def upsert_repository_analytics(
        self,
        repository: str,
        payload: UpsertRepositoryAnalyticsRequest,
        *,
        actor: str,
    ) -> dict[str, Any]:
        repo_key, canonical = _normalize_repo(repository)
        # Validate period bounds cleanly via engine before persisting
        exec_rep, exec_md, dora_rep, vel_rep = _compute_analytics_bundle(
            canonical,
            payload,
            effort_mode="all",
        )
        now_iso = _utc_now_iso()
        actor_clean = actor.strip() or "operator"
        serialized = json.dumps(payload.model_dump())
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO analytics_repositories (
                        repo_key, repository, payload_json, updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(repo_key) DO UPDATE SET
                        repository = excluded.repository,
                        payload_json = excluded.payload_json,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (repo_key, canonical, serialized, actor_clean, now_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return {
            "repository": canonical,
            "is_default": False,
            "updated_by": actor_clean,
            "updated_at": now_iso,
            "executive_status": exec_rep.to_dict(),
            "status_markdown": exec_md,
            "dora": dora_rep.to_dict(),
            "velocity": vel_rep.to_dict(),
        }

    def preview_digest(self, payload: DigestPreviewRequest) -> dict[str, Any]:
        canonical, stored, _, _, _ = self._load_or_default(payload.repository)
        exec_rep, exec_md, dora_rep, vel_rep = _compute_analytics_bundle(
            canonical,
            stored,
            effort_mode=payload.effort_mode,
        )
        digest = DigestReport(
            repository=canonical,
            cadence=payload.cadence,
            period_key=payload.period_key,
            period_start=exec_rep.period_start,
            period_end=exec_rep.period_end,
            dora=dora_rep,
            velocity=vel_rep,
            executive_status=exec_rep,
        )
        return {
            "repository": canonical,
            "cadence": payload.cadence,
            "period_key": payload.period_key,
            "effort_mode": payload.effort_mode,
            "slack_payload": build_slack_digest_payload(digest),
            "discord_payload": build_discord_digest_payload(digest),
            "markdown": exec_md,
        }


class LazyAnalyticsStoreHolder:
    """Defers SQLite file creation until an `/api/v1/analytics` route is invoked."""

    def __init__(
        self,
        settings: Settings,
        store: AnalyticsDashboardStore | None = None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def store(self) -> AnalyticsDashboardStore:
        if self._store is None:
            db_path = (
                self._settings.resolved_platform_auth_db_path().parent / "analytics_dashboard.db"
            )
            self._store = AnalyticsDashboardStore(db_path)
        return self._store


def build_analytics_router(
    runtime: PlatformAuthRuntime,
    holder: LazyAnalyticsStoreHolder,
    *,
    event_bus: PlatformEventBus | None = None,
) -> APIRouter:
    """Create the `/api/v1/analytics` Executive Status & DORA Analytics router."""
    router = APIRouter(prefix="/api/v1/analytics", tags=["analytics"])
    require_read = runtime.require_scope("analytics:read")
    require_write = runtime.require_scope("reviews:write")

    @router.get("/repositories/{owner}/{repo}")
    async def get_repository_analytics(
        owner: str,
        repo: str,
        request: Request,
        effort_mode: EffortMode = "all",
        area_filter: str | None = None,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
            return holder.store.get_repository_analytics(
                canonical,
                effort_mode=effort_mode,
                area_filter=area_filter,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/repositories/{owner}/{repo}")
    async def put_repository_analytics(
        owner: str,
        repo: str,
        payload: UpsertRepositoryAnalyticsRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
            saved = holder.store.upsert_repository_analytics(
                canonical,
                payload,
                actor=principal.user.login,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if event_bus is not None:
            event_bus.publish(
                "analytics.activity_updated",
                {
                    "overall_dora_tier": saved["dora"]["overall_tier"],
                    "merged_prs": saved["executive_status"]["merged_pr_count"],
                },
                repository=canonical,
            )
        return saved

    @router.get("/dora/{owner}/{repo}")
    async def get_repository_dora_scorecard(
        owner: str,
        repo: str,
        request: Request,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        bundle = holder.store.get_repository_analytics(canonical)
        return {
            "repository": canonical,
            "dora": bundle["dora"],
            "velocity": bundle["velocity"],
        }

    @router.post("/digest-preview")
    async def post_digest_preview(
        payload: DigestPreviewRequest,
        request: Request,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            return holder.store.preview_digest(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router
