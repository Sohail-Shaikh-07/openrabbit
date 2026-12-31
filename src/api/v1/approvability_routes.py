"""Approvability Center Policy Editor, Simulator, and Verdict Ledger API (OP-214).

Exposes `/api/v1/approvability` endpoints backed directly by
:mod:`review_controls.approvability` so teams can author and validate
``.openrabbit/approvability.md`` policies, dry-run Preview Mode simulations
against pull request scenarios, and audit Approvability verdicts across
repositories.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agents.critic import ConfidenceAssessment, MergeRisk
from agents.models import Finding, Severity
from api.v1.auth_routes import PlatformAuthRuntime
from api.v1.events import PlatformEventBus
from configs.schema import ApprovabilitySettings, parse_owner_repo
from configs.settings import Settings
from github_.inline_comments import normalize_repo_path
from review_controls.approvability import (
    MAX_APPROVABILITY_BYTES,
    OPENRABBIT_APPROVABILITY_PATH,
    ApprovabilityDecision,
    ApprovabilityDiscoveryResult,
    ApprovabilityParseError,
    ApprovabilityPolicy,
    ApprovabilityPolicyEngine,
    ApprovabilityVerdictKind,
    parse_approvability_markdown,
)

DEFAULT_APPROVABILITY_MARKDOWN = """---
mode: permissive
preview: true
conclusion: neutral
min_blocking_severity: medium
auto_rerun: true
always_approve:
  - "docs/**"
  - "*.md"
never_approve:
  - ".github/workflows/**"
  - "src/api/auth.py"
  - "src/security_engine/**"
max_changed_files: 12
max_changed_lines: 450
require_tests_for_code_changes: true
skip_authors:
  - "dependabot[bot]"
---

Approve low-risk pull requests once CI checks pass, all medium-or-higher
findings and review threads are resolved, and production code changes include
matching unit or integration test updates.
"""

SubmissionStatus = Literal[
    "approved",
    "already_approved",
    "preview_only",
    "not_eligible",
    "simulated",
]


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_repo(raw: str) -> tuple[str, str]:
    owner, repo = parse_owner_repo(raw, field_name="repository")
    canonical = f"{owner}/{repo}"
    return canonical.lower(), canonical


def _serialize_policy(policy: ApprovabilityPolicy) -> dict[str, Any]:
    return {
        "source_path": policy.source_path,
        "source_namespace": policy.source_namespace,
        "enabled": policy.enabled,
        "mode": policy.mode,
        "preview": policy.preview,
        "conclusion": policy.conclusion,
        "min_blocking_severity": policy.min_blocking_severity,
        "auto_rerun": policy.auto_rerun,
        "always_approve": list(policy.always_approve),
        "only_approve": list(policy.only_approve),
        "never_approve": list(policy.never_approve),
        "max_changed_lines": policy.max_changed_lines,
        "max_changed_files": policy.max_changed_files,
        "require_tests_for_code_changes": policy.require_tests_for_code_changes,
        "skip_authors": list(policy.skip_authors),
        "skip_labels": list(policy.skip_labels),
        "always_review_labels": list(policy.always_review_labels),
        "target_branches": list(policy.target_branches),
        "skip_target_branches": list(policy.skip_target_branches),
        "review_drafts": policy.review_drafts,
        "instructions": policy.instructions,
        "explicit_fields": sorted(policy.explicit_fields),
        "warnings": list(policy.warnings),
    }


def _serialize_decision(decision: ApprovabilityDecision) -> dict[str, Any]:
    return {
        "verdict": decision.verdict,
        "should_submit_github_approval": decision.should_submit_github_approval,
        "eligible_once_threads_resolved": decision.eligible_once_threads_resolved,
        "custom_guidelines_verified": decision.custom_guidelines_verified,
        "mode": decision.mode,
        "preview": decision.preview,
        "reasons": list(decision.reasons),
        "blocking_reasons": list(decision.blocking_reasons),
        "blocking_findings_count": decision.blocking_findings_count,
        "unresolved_threads": decision.unresolved_threads,
        "check_run": {
            "name": decision.check_spec.name,
            "conclusion": decision.check_spec.conclusion,
            "title": decision.check_spec.title,
            "summary": decision.check_spec.summary,
        },
    }


class ValidatePolicyRequest(BaseModel):
    """Dry-validate an `.openrabbit/approvability.md` document."""

    model_config = ConfigDict(extra="forbid")

    markdown: str = Field(min_length=1, max_length=MAX_APPROVABILITY_BYTES)


class SavePolicyRequest(BaseModel):
    """Persist a validated `.openrabbit/approvability.md` document for a repository."""

    model_config = ConfigDict(extra="forbid")

    markdown: str = Field(min_length=1, max_length=MAX_APPROVABILITY_BYTES)


class SimulatedChangedFile(BaseModel):
    """One changed file in an Approvability Preview Mode simulation."""

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=400)
    status: Literal["added", "modified", "removed", "renamed"] = "modified"
    additions: int = Field(default=10, ge=0, le=100_000)
    deletions: int = Field(default=2, ge=0, le=100_000)
    previous_filename: str = Field(default="", max_length=400)

    @field_validator("filename")
    @classmethod
    def _validate_filename(cls, value: str) -> str:
        norm = normalize_repo_path(value)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError("filename must be a safe repository-relative path")
        return norm

    @field_validator("previous_filename")
    @classmethod
    def _validate_prev_filename(cls, value: str) -> str:
        if not value.strip():
            return ""
        norm = normalize_repo_path(value)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError("previous_filename must be a safe repository-relative path")
        return norm


class SimulatedFindingsBreakdown(BaseModel):
    model_config = ConfigDict(extra="forbid")

    critical: int = Field(default=0, ge=0, le=50)
    high: int = Field(default=0, ge=0, le=50)
    medium: int = Field(default=0, ge=0, le=50)
    low: int = Field(default=0, ge=0, le=50)


class SimulateApprovabilityRequest(BaseModel):
    """Input scenario for `POST /api/v1/approvability/simulate`."""

    model_config = ConfigDict(extra="forbid")

    repository: str = "Sohail-Shaikh-07/openrabbit"
    pr_number: int = Field(default=401, ge=1, le=10_000_000)
    title: str = Field(default="Simulated pull request", min_length=1, max_length=300)
    head_sha: str = Field(default="a1b2c3d4e5f6", min_length=7, max_length=64)
    author_login: str = Field(default="sohail-shaikh-07", min_length=1, max_length=80)
    state: Literal["open", "closed"] = "open"
    merged: bool = False
    draft: bool = False
    base_ref: str = Field(default="main", min_length=1, max_length=160)
    labels: list[str] = Field(default_factory=list, max_length=30)
    files: list[SimulatedChangedFile] = Field(default_factory=list, max_length=200)
    findings: SimulatedFindingsBreakdown = Field(default_factory=SimulatedFindingsBreakdown)
    unresolved_threads: int = Field(default=0, ge=0, le=200)
    confidence_score: int = Field(default=5, ge=0, le=5)
    ci_checks_passed: bool = True
    markdown: str | None = Field(default=None, max_length=MAX_APPROVABILITY_BYTES)
    record_in_ledger: bool = False

    @field_validator("repository")
    @classmethod
    def _validate_repository(cls, value: str) -> str:
        _, canonical = _normalize_repo(value)
        return canonical


class RecordVerdictLedgerRequest(BaseModel):
    """Payload to record an Approvability evaluation in the persistent audit ledger."""

    model_config = ConfigDict(extra="forbid")

    repository: str
    pr_number: int = Field(ge=1, le=10_000_000)
    title: str = Field(min_length=1, max_length=300)
    head_sha: str = Field(default="0" * 40, min_length=7, max_length=64)
    author_login: str = Field(min_length=1, max_length=80)
    verdict: ApprovabilityVerdictKind
    mode: Literal["permissive", "strict"] = "permissive"
    preview: bool = True
    conclusion: Literal["success", "neutral", "failure", "skipped"] = "neutral"
    submission_status: SubmissionStatus = "preview_only"
    eligible_once_threads_resolved: bool = False
    blocking_findings_count: int = Field(default=0, ge=0)
    unresolved_threads: int = Field(default=0, ge=0)
    confidence_score: int = Field(default=5, ge=0, le=5)
    reasons: list[str] = Field(default_factory=list, max_length=30)

    @field_validator("repository")
    @classmethod
    def _validate_repository(cls, value: str) -> str:
        _, canonical = _normalize_repo(value)
        return canonical


@dataclass(frozen=True)
class _SimUser:
    login: str


@dataclass(frozen=True)
class _SimBase:
    ref: str


@dataclass(frozen=True)
class _SimPullRequest:
    number: int
    title: str
    state: str
    merged: bool
    draft: bool
    user: _SimUser
    base: _SimBase
    labels: tuple[str, ...]


@dataclass(frozen=True)
class _SimFile:
    path: str
    filename: str
    status: str
    additions: int
    deletions: int
    previous_filename: str


@dataclass(frozen=True)
class _SimPayload:
    pull_request: _SimPullRequest
    files: list[_SimFile]


def _confidence_from_score(score: int) -> ConfidenceAssessment:
    risk_map: dict[int, MergeRisk] = {
        5: "minimal",
        4: "low",
        3: "medium",
        2: "high",
        1: "critical",
        0: "critical",
    }
    return ConfidenceAssessment(
        score=score,
        max_score=5,
        merge_risk=risk_map.get(score, "medium"),
        label=f"{score}/5 confidence",
        rationale="Simulated PR confidence score.",
    )


def _expand_simulated_findings(
    breakdown: SimulatedFindingsBreakdown,
    target_file: str,
) -> list[Finding]:
    out: list[Finding] = []
    mapping: tuple[tuple[Severity, int], ...] = (
        (Severity.critical, breakdown.critical),
        (Severity.high, breakdown.high),
        (Severity.medium, breakdown.medium),
        (Severity.low, breakdown.low),
    )
    line_no = 1
    for sev, count in mapping:
        for idx in range(count):
            out.append(
                Finding(
                    severity=sev,
                    category="security" if sev >= Severity.high else "bug",
                    file=target_file,
                    line=line_no,
                    confidence=0.9,
                    title=f"Simulated {sev.name} finding #{idx + 1}",
                    reason="Simulated finding for Approvability dry-run.",
                    suggestion="Resolve before automatic approval.",
                )
            )
            line_no += 1
    return out


class ApprovabilityCenterStore:
    """SQLite persistence for repository Approvability policies and verdict ledger."""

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
                CREATE TABLE IF NOT EXISTS approvability_policies (
                    repo_key TEXT PRIMARY KEY,
                    repository TEXT NOT NULL,
                    markdown TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approvability_ledger (
                    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo_key TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    head_sha TEXT NOT NULL,
                    author_login TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    preview INTEGER NOT NULL DEFAULT 1,
                    conclusion TEXT NOT NULL,
                    submission_status TEXT NOT NULL,
                    eligible_once_threads_resolved INTEGER NOT NULL DEFAULT 0,
                    blocking_findings_count INTEGER NOT NULL DEFAULT 0,
                    unresolved_threads INTEGER NOT NULL DEFAULT 0,
                    confidence_score INTEGER NOT NULL DEFAULT 5,
                    reasons_json TEXT NOT NULL DEFAULT '[]',
                    evaluated_by TEXT NOT NULL,
                    evaluated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_approvability_ledger_time
                    ON approvability_ledger(evaluated_at DESC, entry_id DESC);
                """)

    def get_policy_document(self, repository: str) -> dict[str, Any]:
        repo_key, canonical = _normalize_repo(repository)
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT repository, markdown, updated_by, updated_at
                FROM approvability_policies WHERE repo_key = ?
                """,
                (repo_key,),
            ).fetchone()

        if row is not None:
            markdown = str(row["markdown"])
            canonical_out = str(row["repository"])
            updated_by = str(row["updated_by"])
            updated_at: str | None = str(row["updated_at"])
            is_default = False
        else:
            markdown = DEFAULT_APPROVABILITY_MARKDOWN
            canonical_out = canonical
            updated_by = "default"
            updated_at = None
            is_default = True

        parsed = parse_approvability_markdown(
            markdown,
            source_path=OPENRABBIT_APPROVABILITY_PATH,
            source_namespace="openrabbit",
        )
        return {
            "repository": canonical_out,
            "is_default": is_default,
            "markdown": markdown,
            "policy": _serialize_policy(parsed),
            "updated_by": updated_by,
            "updated_at": updated_at,
        }

    def save_policy_document(
        self,
        repository: str,
        markdown: str,
        *,
        actor: str,
    ) -> dict[str, Any]:
        repo_key, canonical = _normalize_repo(repository)
        parsed = parse_approvability_markdown(
            markdown,
            source_path=OPENRABBIT_APPROVABILITY_PATH,
            source_namespace="openrabbit",
        )
        now_iso = _utc_now_iso()
        actor_clean = actor.strip() or "operator"
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO approvability_policies (
                        repo_key, repository, markdown, updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(repo_key) DO UPDATE SET
                        repository = excluded.repository,
                        markdown = excluded.markdown,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (repo_key, canonical, markdown, actor_clean, now_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        return {
            "repository": canonical,
            "is_default": False,
            "markdown": markdown,
            "policy": _serialize_policy(parsed),
            "updated_by": actor_clean,
            "updated_at": now_iso,
        }

    def record_ledger_entry(
        self,
        payload: RecordVerdictLedgerRequest,
        *,
        actor: str,
    ) -> dict[str, Any]:
        repo_key, canonical = _normalize_repo(payload.repository)
        now_iso = _utc_now_iso()
        actor_clean = actor.strip() or "system"
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO approvability_ledger (
                        repo_key, repository, pr_number, title, head_sha,
                        author_login, verdict, mode, preview, conclusion,
                        submission_status, eligible_once_threads_resolved,
                        blocking_findings_count, unresolved_threads,
                        confidence_score, reasons_json, evaluated_by, evaluated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        repo_key,
                        canonical,
                        payload.pr_number,
                        payload.title,
                        payload.head_sha,
                        payload.author_login,
                        payload.verdict,
                        payload.mode,
                        1 if payload.preview else 0,
                        payload.conclusion,
                        payload.submission_status,
                        1 if payload.eligible_once_threads_resolved else 0,
                        payload.blocking_findings_count,
                        payload.unresolved_threads,
                        payload.confidence_score,
                        json.dumps(payload.reasons),
                        actor_clean,
                        now_iso,
                    ),
                )
                entry_id = int(cur.lastrowid or 0)
                row = conn.execute(
                    "SELECT * FROM approvability_ledger WHERE entry_id = ?",
                    (entry_id,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        assert row is not None
        return _format_ledger_row(row)

    def query_ledger(
        self,
        *,
        repository: str | None = None,
        verdict: ApprovabilityVerdictKind | None = None,
        preview_only: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if repository and repository.strip():
            repo_key, _ = _normalize_repo(repository)
            clauses.append("repo_key = ?")
            params.append(repo_key)
        if preview_only:
            clauses.append("preview = 1")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM approvability_ledger
                {where_sql}
                ORDER BY entry_id DESC
                LIMIT ?
                """,
                (*params, max(1, min(limit, 200))),
            ).fetchall()

        all_entries = [_format_ledger_row(r) for r in rows]
        repositories = sorted({e["repository"] for e in all_entries})
        summary = {
            "total": len(all_entries),
            "approve": sum(1 for e in all_entries if e["verdict"] == "approve"),
            "would_approve": sum(1 for e in all_entries if e["verdict"] == "would_approve"),
            "needs_human_approval": sum(
                1 for e in all_entries if e["verdict"] == "needs_human_approval"
            ),
            "skipped": sum(1 for e in all_entries if e["verdict"] == "skipped"),
            "eligible_once_threads_resolved": sum(
                1 for e in all_entries if e["eligible_once_threads_resolved"]
            ),
        }
        filtered = (
            [e for e in all_entries if e["verdict"] == verdict]
            if verdict is not None
            else all_entries
        )
        return {
            "total": len(filtered),
            "summary": summary,
            "repositories": repositories,
            "entries": filtered,
        }


def _format_ledger_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "entry_id": int(row["entry_id"]),
        "repository": str(row["repository"]),
        "pr_number": int(row["pr_number"]),
        "title": str(row["title"]),
        "head_sha": str(row["head_sha"]),
        "author_login": str(row["author_login"]),
        "verdict": str(row["verdict"]),
        "mode": str(row["mode"]),
        "preview": bool(int(row["preview"])),
        "conclusion": str(row["conclusion"]),
        "submission_status": str(row["submission_status"]),
        "eligible_once_threads_resolved": bool(int(row["eligible_once_threads_resolved"])),
        "blocking_findings_count": int(row["blocking_findings_count"]),
        "unresolved_threads": int(row["unresolved_threads"]),
        "confidence_score": int(row["confidence_score"]),
        "reasons": list(json.loads(str(row["reasons_json"]))),
        "evaluated_by": str(row["evaluated_by"]),
        "evaluated_at": str(row["evaluated_at"]),
    }


def validate_approvability_markdown(markdown: str) -> dict[str, Any]:
    """Validate raw `.openrabbit/approvability.md` without persisting it."""
    try:
        parsed = parse_approvability_markdown(
            markdown,
            source_path=OPENRABBIT_APPROVABILITY_PATH,
            source_namespace="openrabbit",
        )
    except ApprovabilityParseError as exc:
        return {
            "valid": False,
            "error": str(exc),
            "policy": None,
            "warnings": [],
        }
    return {
        "valid": True,
        "error": None,
        "policy": _serialize_policy(parsed),
        "warnings": list(parsed.warnings),
    }


class LazyApprovabilityStoreHolder:
    """Defers SQLite file creation until an `/api/v1/approvability` route is invoked."""

    def __init__(
        self,
        settings: Settings,
        store: ApprovabilityCenterStore | None = None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def store(self) -> ApprovabilityCenterStore:
        if self._store is None:
            db_path = (
                self._settings.resolved_platform_auth_db_path().parent / "approvability_center.db"
            )
            self._store = ApprovabilityCenterStore(db_path)
        return self._store


def build_approvability_router(
    runtime: PlatformAuthRuntime,
    holder: LazyApprovabilityStoreHolder,
    *,
    event_bus: PlatformEventBus | None = None,
) -> APIRouter:
    """Create the `/api/v1/approvability` Approvability Center router."""
    router = APIRouter(prefix="/api/v1/approvability", tags=["approvability"])
    require_settings_read = runtime.require_scope("settings:read")
    require_settings_write = runtime.require_scope("settings:write")
    require_reviews_read = runtime.require_scope("reviews:read")
    require_reviews_write = runtime.require_scope("reviews:write")
    engine = ApprovabilityPolicyEngine()

    @router.get("/policies/{owner}/{repo}")
    async def get_repo_approvability_policy(
        owner: str,
        repo: str,
        request: Request,
    ) -> dict[str, Any]:
        require_settings_read(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return holder.store.get_policy_document(canonical)

    @router.put("/policies/{owner}/{repo}")
    async def put_repo_approvability_policy(
        owner: str,
        repo: str,
        payload: SavePolicyRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_settings_write(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        try:
            saved = holder.store.save_policy_document(
                canonical,
                payload.markdown,
                actor=principal.user.login,
            )
        except ApprovabilityParseError as exc:
            raise HTTPException(
                status_code=422,
                detail=str(exc),
            ) from exc
        if event_bus is not None:
            event_bus.publish(
                "approvability.policy_updated",
                {
                    "mode": saved["policy"]["mode"],
                    "preview": saved["policy"]["preview"],
                    "updated_by": principal.user.login,
                },
                repository=canonical,
            )
        return saved

    @router.post("/validate")
    async def post_validate_policy(
        payload: ValidatePolicyRequest,
        request: Request,
    ) -> dict[str, Any]:
        require_settings_read(request)
        return validate_approvability_markdown(payload.markdown)

    @router.post("/simulate")
    async def post_simulate_approvability(
        payload: SimulateApprovabilityRequest,
        request: Request,
    ) -> dict[str, Any]:
        if payload.record_in_ledger:
            principal = require_reviews_write(request)
        else:
            principal = require_reviews_read(request)

        raw_md = (
            payload.markdown
            if payload.markdown is not None
            else holder.store.get_policy_document(payload.repository)["markdown"]
        )

        parse_error: str | None = None
        try:
            parsed_policy = parse_approvability_markdown(
                raw_md,
                source_path=OPENRABBIT_APPROVABILITY_PATH,
                source_namespace="openrabbit",
            )
            discovery = ApprovabilityDiscoveryResult(policy=parsed_policy, error=None)
        except ApprovabilityParseError as exc:
            parse_error = str(exc)
            discovery = ApprovabilityDiscoveryResult(
                policy=None,
                error=(OPENRABBIT_APPROVABILITY_PATH, parse_error),
            )

        sim_payload = _SimPayload(
            pull_request=_SimPullRequest(
                number=payload.pr_number,
                title=payload.title,
                state=payload.state,
                merged=payload.merged,
                draft=payload.draft,
                user=_SimUser(login=payload.author_login),
                base=_SimBase(ref=payload.base_ref),
                labels=tuple(payload.labels),
            ),
            files=[
                _SimFile(
                    path=f.filename,
                    filename=f.filename,
                    status=f.status,
                    additions=f.additions,
                    deletions=f.deletions,
                    previous_filename=f.previous_filename,
                )
                for f in payload.files
            ],
        )
        first_file = payload.files[0].filename if payload.files else "src/app.py"
        sim_findings = _expand_simulated_findings(payload.findings, first_file)
        decision = await engine.evaluate_discovery(
            discovery,
            sim_payload,
            settings=ApprovabilitySettings(invocation="always"),
            findings=sim_findings,
            unresolved_threads=payload.unresolved_threads,
            confidence=_confidence_from_score(payload.confidence_score),
            ci_checks_passed=payload.ci_checks_passed,
            manual_trigger=True,
        )

        ledger_entry: dict[str, Any] | None = None
        if payload.record_in_ledger:
            ledger_entry = holder.store.record_ledger_entry(
                RecordVerdictLedgerRequest(
                    repository=payload.repository,
                    pr_number=payload.pr_number,
                    title=payload.title,
                    head_sha=payload.head_sha,
                    author_login=payload.author_login,
                    verdict=decision.verdict,
                    mode=decision.mode,
                    preview=decision.preview,
                    conclusion=decision.check_spec.conclusion,  # type: ignore[arg-type]
                    submission_status="simulated",
                    eligible_once_threads_resolved=decision.eligible_once_threads_resolved,
                    blocking_findings_count=decision.blocking_findings_count,
                    unresolved_threads=decision.unresolved_threads,
                    confidence_score=payload.confidence_score,
                    reasons=list(decision.reasons),
                ),
                actor=principal.user.login,
            )
            if event_bus is not None:
                event_bus.publish(
                    "approvability.verdict_recorded",
                    {
                        "pr_number": payload.pr_number,
                        "verdict": decision.verdict,
                        "preview": decision.preview,
                    },
                    repository=payload.repository,
                )

        return {
            "parse_error": parse_error,
            "decision": _serialize_decision(decision),
            "ledger_entry": ledger_entry,
        }

    @router.get("/ledger")
    async def get_approvability_ledger(
        request: Request,
        repository: str | None = None,
        verdict: ApprovabilityVerdictKind | None = None,
        preview_only: bool = Query(default=False),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        require_reviews_read(request)
        try:
            return holder.store.query_ledger(
                repository=repository,
                verdict=verdict,
                preview_only=preview_only,
                limit=limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.post("/ledger", status_code=status.HTTP_201_CREATED)
    async def post_approvability_ledger(
        payload: RecordVerdictLedgerRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_reviews_write(request)
        entry = holder.store.record_ledger_entry(payload, actor=principal.user.login)
        if event_bus is not None:
            event_bus.publish(
                "approvability.verdict_recorded",
                {
                    "pr_number": entry["pr_number"],
                    "verdict": entry["verdict"],
                    "preview": entry["preview"],
                },
                repository=entry["repository"],
            )
        return {"entry": entry}

    return router
