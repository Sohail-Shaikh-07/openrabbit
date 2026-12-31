"""Deep PR Review Inspector API (OP-213).

Persists the full review report for one pull request (Walkthrough v2 summary,
Mermaid sequence diagram, Ticket Compliance, inline findings, and Check Runs)
and exposes the reviewer-facing interactions the Web Platform inspector needs:

* ``+1`` / ``-1`` finding feedback, mirrored into
  :class:`memory.reaction_learning.AdaptiveFeedbackStore` when one is wired so
  the same Laplace-smoothed confidence calibration used for GitHub reactions
  also learns from the Web Platform.
* Thread resolution toggles per finding.
* Finishing Touches action ledger (``queue_fix_pr``, ``generate_tests``,
  ``generate_docstrings``, ``fix_ci``, ``rerun_review``) with duplicate-queue
  suppression and live SSE events.

Committable ``suggestion`` blocks and copyable AI prompts are derived on the
server with the same helpers used for GitHub inline comments
(:mod:`github_.inline_comments`), so the inspector never drifts from what is
posted on the pull request.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agents.models import Finding, Severity
from api.v1.auth_routes import PlatformAuthRuntime
from api.v1.events import PlatformEventBus
from configs.schema import parse_owner_repo
from configs.settings import Settings
from github_.inline_comments import (
    OpenRabbitCommentMeta,
    build_agent_fix_prompt,
    normalize_repo_path,
)
from memory.reaction_learning import AdaptiveFeedbackStore, is_protected_security_target

FindingSeverity = Literal["low", "medium", "high", "critical"]
ChangeType = Literal["added", "modified", "removed", "renamed"]
TicketStatus = Literal["compliant", "partial", "unverified", "no_ticket"]
RequirementStatus = Literal["met", "partial", "unverified"]
CheckConclusion = Literal[
    "success",
    "failure",
    "neutral",
    "skipped",
    "action_required",
    "pending",
]
InspectorActionKind = Literal[
    "queue_fix_pr",
    "generate_tests",
    "generate_docstrings",
    "fix_ci",
    "rerun_review",
]

ACTION_LABELS: dict[str, str] = {
    "queue_fix_pr": "Queue Fix PR",
    "generate_tests": "/openrabbit test",
    "generate_docstrings": "/openrabbit docstrings",
    "fix_ci": "/openrabbit fix-ci",
    "rerun_review": "Re-run review",
}

MAX_MERMAID_CHARS = 20_000
MAX_FINDINGS = 300
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FINDING_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clean_multiline(value: str, *, max_len: int) -> str:
    return _CONTROL_RE.sub("", value or "").strip()[:max_len]


def _normalize_repo(raw: str) -> tuple[str, str]:
    owner, repo = parse_owner_repo(raw, field_name="repository")
    canonical = f"{owner}/{repo}"
    return canonical.lower(), canonical


class WalkthroughFileChange(BaseModel):
    """One row of the Walkthrough v2 file-change table."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=400)
    change_type: ChangeType = "modified"
    summary: str = Field(default="", max_length=600)
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        normalized = normalize_repo_path(value)
        if not normalized or normalized.startswith("/") or ".." in normalized.split("/"):
            raise ValueError("path must be a repository-relative path")
        return normalized


class WalkthroughSection(BaseModel):
    """Walkthrough v2 narrative, effort score, and file changes."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(default="", max_length=8_000)
    effort_score: int = Field(default=2, ge=1, le=5)
    effort_label: str = Field(default="", max_length=80)
    estimated_minutes: str = Field(default="", max_length=40)
    changes: list[WalkthroughFileChange] = Field(default_factory=list, max_length=500)

    @field_validator("summary", "effort_label", "estimated_minutes")
    @classmethod
    def _strip_controls(cls, value: str) -> str:
        return _clean_multiline(value, max_len=8_000)


class TicketRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=500)
    status: RequirementStatus = "unverified"


class LinkedTicket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: str = Field(min_length=1, max_length=80)
    title: str = Field(default="", max_length=300)
    url: str = Field(default="", max_length=400)
    requirements: list[TicketRequirement] = Field(default_factory=list, max_length=60)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and not cleaned.startswith("https://"):
            raise ValueError("ticket url must use https:// when provided")
        return cleaned


class TicketComplianceSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: TicketStatus = "no_ticket"
    tickets: list[LinkedTicket] = Field(default_factory=list, max_length=20)


class InspectorFindingInput(BaseModel):
    """One inline review finding as produced by the review pipeline."""

    model_config = ConfigDict(extra="forbid")

    finding_id: str = Field(min_length=1, max_length=80)
    file: str = Field(min_length=1, max_length=400)
    line: int = Field(default=0, ge=0)
    start_line: int | None = Field(default=None, ge=1)
    severity: FindingSeverity = "medium"
    category: str = Field(default="bug", min_length=1, max_length=40)
    title: str = Field(min_length=1, max_length=300)
    reason: str = Field(default="", max_length=6_000)
    suggestion: str = Field(default="", max_length=4_000)
    fix: str = Field(default="", max_length=8_000)
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    comment_id: int | None = Field(default=None, ge=1)

    @field_validator("finding_id")
    @classmethod
    def _validate_finding_id(cls, value: str) -> str:
        if not _FINDING_ID_RE.match(value):
            raise ValueError("finding_id may only contain letters, digits, '_', '.', ':' or '-'")
        return value

    @field_validator("file")
    @classmethod
    def _validate_file(cls, value: str) -> str:
        normalized = normalize_repo_path(value)
        if not normalized or normalized.startswith("/") or ".." in normalized.split("/"):
            raise ValueError("file must be a repository-relative path")
        return normalized

    @field_validator("category")
    @classmethod
    def _normalize_category(cls, value: str) -> str:
        return value.strip().lower()


class CheckRunSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    conclusion: CheckConclusion = "pending"
    title: str = Field(default="", max_length=255)
    summary: str = Field(default="", max_length=6_000)
    annotations_count: int = Field(default=0, ge=0)


class UpsertInspectorReportRequest(BaseModel):
    """Full review report payload for one pull request."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=300)
    head_sha: str = Field(default="", max_length=64)
    confidence_score: int = Field(default=5, ge=0, le=5)
    walkthrough: WalkthroughSection = Field(default_factory=WalkthroughSection)
    sequence_diagram: str | None = Field(default=None, max_length=MAX_MERMAID_CHARS)
    ticket_compliance: TicketComplianceSection = Field(default_factory=TicketComplianceSection)
    findings: list[InspectorFindingInput] = Field(default_factory=list, max_length=MAX_FINDINGS)
    check_runs: list[CheckRunSummary] = Field(default_factory=list, max_length=60)

    @field_validator("sequence_diagram")
    @classmethod
    def _validate_mermaid(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _clean_multiline(value, max_len=MAX_MERMAID_CHARS)
        if not cleaned:
            return None
        lowered = cleaned.lower()
        if "<script" in lowered or "javascript:" in lowered or "%%{" in cleaned:
            raise ValueError("sequence_diagram contains disallowed Mermaid directives")
        return cleaned

    @field_validator("findings")
    @classmethod
    def _unique_finding_ids(
        cls, values: list[InspectorFindingInput]
    ) -> list[InspectorFindingInput]:
        seen: set[str] = set()
        for item in values:
            if item.finding_id in seen:
                raise ValueError(f"duplicate finding_id '{item.finding_id}'")
            seen.add(item.finding_id)
        return values


class FindingFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vote: Literal["up", "down", "clear"]


class FindingResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolved: bool = True


class InspectorActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: InspectorActionKind
    finding_ids: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("finding_ids")
    @classmethod
    def _validate_ids(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for raw in values:
            if not _FINDING_ID_RE.match(raw):
                raise ValueError("finding_ids contains an invalid identifier")
            if raw not in out:
                out.append(raw)
        return out


class InspectorNotFoundError(LookupError):
    """Raised when a pull request or finding is missing from the inspector store."""


def _is_committable_suggestion(finding: InspectorFindingInput) -> bool:
    """Mirror the GitHub inline-comment safety rules for ``suggestion`` blocks."""
    fix = finding.fix.strip("\n")
    if not fix.strip() or finding.line < 1 or "```" in fix:
        return False
    lines = fix.split("\n")
    if any(ln.lstrip().startswith(("@@ ", "--- ", "+++ ")) for ln in lines):
        return False
    if finding.start_line is not None:
        return finding.start_line <= finding.line
    return len(lines) == 1


def _decorate_finding(finding: InspectorFindingInput) -> dict[str, Any]:
    core = Finding(
        severity=Severity[finding.severity],
        category=finding.category,
        file=finding.file,
        line=finding.line,
        confidence=finding.confidence,
        title=finding.title,
        reason=finding.reason or finding.title,
        suggestion=finding.suggestion,
        fix=finding.fix,
    )
    start = (
        finding.start_line
        if finding.start_line is not None and finding.start_line < finding.line
        else None
    )
    prompt = build_agent_fix_prompt(
        core,
        start_line=start,
        end_line=finding.line if finding.line > 0 else None,
        unanchored=finding.line < 1,
    )
    payload = finding.model_dump()
    payload["committable"] = _is_committable_suggestion(finding)
    payload["ai_prompt"] = prompt
    payload["protected_security"] = is_protected_security_target(
        category=finding.category,
        severity=finding.severity,
        rule_id=None,
    )
    return payload


class PrReviewInspectorStore:
    """SQLite persistence for inspector reports, feedback, resolutions, and actions."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        feedback_store: AdaptiveFeedbackStore | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._feedback_store = feedback_store
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS inspector_reports (
                    repo_key TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    report_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (repo_key, pr_number)
                );

                CREATE TABLE IF NOT EXISTS inspector_feedback (
                    repo_key TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    finding_id TEXT NOT NULL,
                    author TEXT NOT NULL,
                    polarity INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (repo_key, pr_number, finding_id, author)
                );

                CREATE TABLE IF NOT EXISTS inspector_resolutions (
                    repo_key TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    finding_id TEXT NOT NULL,
                    resolved_by TEXT NOT NULL,
                    resolved_at TEXT NOT NULL,
                    PRIMARY KEY (repo_key, pr_number, finding_id)
                );

                CREATE TABLE IF NOT EXISTS inspector_actions (
                    action_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo_key TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    status TEXT NOT NULL,
                    requested_by TEXT NOT NULL,
                    finding_ids_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_inspector_actions_pr
                    ON inspector_actions(repo_key, pr_number, created_at DESC);
                """)

    def upsert_report(
        self,
        repository: str,
        pr_number: int,
        payload: UpsertInspectorReportRequest,
        *,
        viewer: str,
    ) -> dict[str, Any]:
        repo_key, canonical = _normalize_repo(repository)
        now_iso = _utc_now_iso()
        report_json = json.dumps(payload.model_dump())
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT created_at FROM inspector_reports WHERE repo_key = ? AND pr_number = ?",
                    (repo_key, pr_number),
                ).fetchone()
                created_at = str(existing["created_at"]) if existing is not None else now_iso
                conn.execute(
                    """
                    INSERT INTO inspector_reports (
                        repo_key, repository, pr_number, report_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(repo_key, pr_number) DO UPDATE SET
                        repository = excluded.repository,
                        report_json = excluded.report_json,
                        updated_at = excluded.updated_at
                    """,
                    (repo_key, canonical, pr_number, report_json, created_at, now_iso),
                )
                # Drop feedback/resolutions for findings that no longer exist in the report
                live_ids = [f.finding_id for f in payload.findings]
                placeholders = ",".join("?" for _ in live_ids)
                for table in ("inspector_feedback", "inspector_resolutions"):
                    if live_ids:
                        conn.execute(
                            f"DELETE FROM {table} WHERE repo_key = ? AND pr_number = ? "
                            f"AND finding_id NOT IN ({placeholders})",
                            (repo_key, pr_number, *live_ids),
                        )
                    else:
                        conn.execute(
                            f"DELETE FROM {table} WHERE repo_key = ? AND pr_number = ?",
                            (repo_key, pr_number),
                        )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return self.get_report(canonical, pr_number, viewer=viewer)

    def _load_report(
        self, conn: sqlite3.Connection, repo_key: str, pr_number: int
    ) -> tuple[str, UpsertInspectorReportRequest, str, str]:
        row = conn.execute(
            """
            SELECT repository, report_json, created_at, updated_at FROM inspector_reports
            WHERE repo_key = ? AND pr_number = ?
            """,
            (repo_key, pr_number),
        ).fetchone()
        if row is None:
            raise InspectorNotFoundError(f"No inspector report for #{pr_number}")
        report = UpsertInspectorReportRequest.model_validate(json.loads(str(row["report_json"])))
        return str(row["repository"]), report, str(row["created_at"]), str(row["updated_at"])

    def get_report(self, repository: str, pr_number: int, *, viewer: str) -> dict[str, Any]:
        repo_key, _ = _normalize_repo(repository)
        viewer_norm = viewer.strip().lower()
        with contextlib.closing(self._connect()) as conn:
            canonical, report, created_at, updated_at = self._load_report(conn, repo_key, pr_number)
            feedback_rows = conn.execute(
                """
                SELECT finding_id, author, polarity FROM inspector_feedback
                WHERE repo_key = ? AND pr_number = ?
                """,
                (repo_key, pr_number),
            ).fetchall()
            resolution_rows = conn.execute(
                """
                SELECT finding_id, resolved_by, resolved_at FROM inspector_resolutions
                WHERE repo_key = ? AND pr_number = ?
                """,
                (repo_key, pr_number),
            ).fetchall()
            action_rows = conn.execute(
                """
                SELECT action_id, action, status, requested_by, finding_ids_json, created_at
                FROM inspector_actions
                WHERE repo_key = ? AND pr_number = ?
                ORDER BY action_id DESC
                LIMIT 50
                """,
                (repo_key, pr_number),
            ).fetchall()

        tallies: dict[str, dict[str, Any]] = {}
        for fr in feedback_rows:
            fid = str(fr["finding_id"])
            bucket = tallies.setdefault(fid, {"up": 0, "down": 0, "viewer_vote": None})
            if int(fr["polarity"]) > 0:
                bucket["up"] += 1
            else:
                bucket["down"] += 1
            if str(fr["author"]) == viewer_norm:
                bucket["viewer_vote"] = "up" if int(fr["polarity"]) > 0 else "down"
        resolutions = {
            str(r["finding_id"]): {
                "resolved_by": str(r["resolved_by"]),
                "resolved_at": str(r["resolved_at"]),
            }
            for r in resolution_rows
        }

        findings_out: list[dict[str, Any]] = []
        severity_counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        for finding in report.findings:
            decorated = _decorate_finding(finding)
            decorated["feedback"] = tallies.get(
                finding.finding_id, {"up": 0, "down": 0, "viewer_vote": None}
            )
            resolution = resolutions.get(finding.finding_id)
            decorated["resolved"] = resolution is not None
            decorated["resolved_by"] = resolution["resolved_by"] if resolution else None
            if resolution is None:
                severity_counts[finding.severity] += 1
            findings_out.append(decorated)
        findings_out.sort(
            key=lambda f: (bool(f["resolved"]), -Severity[f["severity"]].value, f["file"])
        )

        return {
            "repository": canonical,
            "pr_number": pr_number,
            "title": report.title,
            "head_sha": report.head_sha,
            "confidence_score": report.confidence_score,
            "walkthrough": report.walkthrough.model_dump(),
            "sequence_diagram": report.sequence_diagram,
            "ticket_compliance": report.ticket_compliance.model_dump(),
            "findings": findings_out,
            "open_findings": severity_counts,
            "check_runs": [c.model_dump() for c in report.check_runs],
            "actions": [
                {
                    "action_id": int(a["action_id"]),
                    "action": str(a["action"]),
                    "label": ACTION_LABELS.get(str(a["action"]), str(a["action"])),
                    "status": str(a["status"]),
                    "requested_by": str(a["requested_by"]),
                    "finding_ids": list(json.loads(str(a["finding_ids_json"]))),
                    "created_at": str(a["created_at"]),
                }
                for a in action_rows
            ],
            "created_at": created_at,
            "updated_at": updated_at,
        }

    def _require_finding(
        self, conn: sqlite3.Connection, repo_key: str, pr_number: int, finding_id: str
    ) -> tuple[str, InspectorFindingInput]:
        canonical, report, _, _ = self._load_report(conn, repo_key, pr_number)
        match = next((f for f in report.findings if f.finding_id == finding_id), None)
        if match is None:
            raise InspectorNotFoundError(f"Finding '{finding_id}' not found on #{pr_number}")
        return canonical, match

    def record_feedback(
        self,
        repository: str,
        pr_number: int,
        finding_id: str,
        *,
        author: str,
        vote: Literal["up", "down", "clear"],
    ) -> dict[str, Any]:
        repo_key, _ = _normalize_repo(repository)
        author_norm = author.strip().lower()
        with contextlib.closing(self._connect()) as conn:
            canonical, finding = self._require_finding(conn, repo_key, pr_number, finding_id)
            if vote == "clear":
                conn.execute(
                    """
                    DELETE FROM inspector_feedback
                    WHERE repo_key = ? AND pr_number = ? AND finding_id = ? AND author = ?
                    """,
                    (repo_key, pr_number, finding_id, author_norm),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO inspector_feedback (
                        repo_key, pr_number, finding_id, author, polarity, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(repo_key, pr_number, finding_id, author) DO UPDATE SET
                        polarity = excluded.polarity,
                        updated_at = excluded.updated_at
                    """,
                    (
                        repo_key,
                        pr_number,
                        finding_id,
                        author_norm,
                        1 if vote == "up" else -1,
                        _utc_now_iso(),
                    ),
                )

        learning_recorded = False
        if vote != "clear" and self._feedback_store is not None and finding.comment_id is not None:
            meta = OpenRabbitCommentMeta(
                kind="code_review",
                severity=finding.severity,
                category=finding.category,
                file=finding.file,
                line=finding.line,
                title=finding.title,
                start_line=finding.start_line,
            )
            outcome = self._feedback_store.record_reaction(
                repo=canonical,
                pr_number=pr_number,
                comment_id=finding.comment_id,
                comment_meta=meta,
                author_login=author_norm,
                content="+1" if vote == "up" else "-1",
            )
            learning_recorded = bool(outcome.recorded_events)
        report = self.get_report(canonical, pr_number, viewer=author_norm)
        updated = next(f for f in report["findings"] if f["finding_id"] == finding_id)
        return {"finding": updated, "learning_recorded": learning_recorded}

    def set_resolved(
        self,
        repository: str,
        pr_number: int,
        finding_id: str,
        *,
        actor: str,
        resolved: bool,
    ) -> dict[str, Any]:
        repo_key, _ = _normalize_repo(repository)
        actor_norm = actor.strip().lower()
        with contextlib.closing(self._connect()) as conn:
            canonical, _ = self._require_finding(conn, repo_key, pr_number, finding_id)
            if resolved:
                conn.execute(
                    """
                    INSERT INTO inspector_resolutions (
                        repo_key, pr_number, finding_id, resolved_by, resolved_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(repo_key, pr_number, finding_id) DO UPDATE SET
                        resolved_by = excluded.resolved_by,
                        resolved_at = excluded.resolved_at
                    """,
                    (repo_key, pr_number, finding_id, actor_norm, _utc_now_iso()),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM inspector_resolutions
                    WHERE repo_key = ? AND pr_number = ? AND finding_id = ?
                    """,
                    (repo_key, pr_number, finding_id),
                )
        report = self.get_report(canonical, pr_number, viewer=actor_norm)
        return next(f for f in report["findings"] if f["finding_id"] == finding_id)

    def queue_action(
        self,
        repository: str,
        pr_number: int,
        payload: InspectorActionRequest,
        *,
        actor: str,
    ) -> tuple[dict[str, Any], bool]:
        """Queue a Finishing Touches action; returns ``(action, deduplicated)``."""
        repo_key, _ = _normalize_repo(repository)
        actor_norm = actor.strip().lower()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _, report, _, _ = self._load_report(conn, repo_key, pr_number)
                known_ids = {f.finding_id for f in report.findings}
                unknown = [fid for fid in payload.finding_ids if fid not in known_ids]
                if unknown:
                    raise InspectorNotFoundError(f"Unknown finding ids: {', '.join(unknown)}")
                if payload.action == "queue_fix_pr" and not payload.finding_ids:
                    raise ValueError("queue_fix_pr requires at least one finding id")
                ids_json = json.dumps(sorted(payload.finding_ids))
                existing = conn.execute(
                    """
                    SELECT action_id, created_at, requested_by FROM inspector_actions
                    WHERE repo_key = ? AND pr_number = ? AND action = ?
                      AND status = 'queued' AND finding_ids_json = ?
                    ORDER BY action_id DESC LIMIT 1
                    """,
                    (repo_key, pr_number, payload.action, ids_json),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    return (
                        {
                            "action_id": int(existing["action_id"]),
                            "action": payload.action,
                            "label": ACTION_LABELS[payload.action],
                            "status": "queued",
                            "requested_by": str(existing["requested_by"]),
                            "finding_ids": sorted(payload.finding_ids),
                            "created_at": str(existing["created_at"]),
                        },
                        True,
                    )
                now_iso = _utc_now_iso()
                cursor = conn.execute(
                    """
                    INSERT INTO inspector_actions (
                        repo_key, pr_number, action, status, requested_by,
                        finding_ids_json, created_at
                    ) VALUES (?, ?, ?, 'queued', ?, ?, ?)
                    """,
                    (repo_key, pr_number, payload.action, actor_norm, ids_json, now_iso),
                )
                action_id = int(cursor.lastrowid or 0)
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return (
            {
                "action_id": action_id,
                "action": payload.action,
                "label": ACTION_LABELS[payload.action],
                "status": "queued",
                "requested_by": actor_norm,
                "finding_ids": sorted(payload.finding_ids),
                "created_at": now_iso,
            },
            False,
        )


class LazyInspectorStoreHolder:
    """Defers SQLite file creation until an `/api/v1/inspector` route is invoked."""

    def __init__(
        self,
        settings: Settings,
        store: PrReviewInspectorStore | None = None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def store(self) -> PrReviewInspectorStore:
        if self._store is None:
            base = self._settings.resolved_platform_auth_db_path().parent
            self._store = PrReviewInspectorStore(
                base / "pr_inspector.db",
                feedback_store=AdaptiveFeedbackStore(base / "reaction_feedback.db"),
            )
        return self._store


def _canonical_or_400(owner: str, repo: str, pr_number: int) -> str:
    if pr_number < 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="pr_number must be a positive integer.",
        )
    try:
        _, canonical = _normalize_repo(f"{owner}/{repo}")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return canonical


def build_inspector_router(
    runtime: PlatformAuthRuntime,
    holder: LazyInspectorStoreHolder,
    *,
    event_bus: PlatformEventBus | None = None,
) -> APIRouter:
    """Create the `/api/v1/inspector` Deep PR Review Inspector router."""
    router = APIRouter(prefix="/api/v1/inspector", tags=["inspector"])
    require_read = runtime.require_scope("reviews:read")
    require_write = runtime.require_scope("reviews:write")
    base_path = "/prs/{owner}/{repo}/{pr_number}"

    def _not_found(exc: InspectorNotFoundError) -> HTTPException:
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

    @router.get(base_path)
    async def get_inspector_report(
        owner: str, repo: str, pr_number: int, request: Request
    ) -> dict[str, Any]:
        principal = require_read(request)
        canonical = _canonical_or_400(owner, repo, pr_number)
        try:
            report = holder.store.get_report(canonical, pr_number, viewer=principal.user.login)
        except InspectorNotFoundError as exc:
            raise _not_found(exc) from exc
        return {"report": report}

    @router.put(base_path)
    async def put_inspector_report(
        owner: str,
        repo: str,
        pr_number: int,
        payload: UpsertInspectorReportRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        canonical = _canonical_or_400(owner, repo, pr_number)
        report = holder.store.upsert_report(
            canonical, pr_number, payload, viewer=principal.user.login
        )
        if event_bus is not None:
            event_bus.publish(
                "inspector.report_updated",
                {"pr_number": pr_number, "findings": len(payload.findings)},
                repository=canonical,
            )
        return {"report": report}

    @router.post(base_path + "/findings/{finding_id}/feedback")
    async def post_finding_feedback(
        owner: str,
        repo: str,
        pr_number: int,
        finding_id: str,
        payload: FindingFeedbackRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        canonical = _canonical_or_400(owner, repo, pr_number)
        try:
            result = holder.store.record_feedback(
                canonical,
                pr_number,
                finding_id,
                author=principal.user.login,
                vote=payload.vote,
            )
        except InspectorNotFoundError as exc:
            raise _not_found(exc) from exc
        if event_bus is not None:
            event_bus.publish(
                "inspector.feedback_recorded",
                {"pr_number": pr_number, "finding_id": finding_id, "vote": payload.vote},
                repository=canonical,
            )
        return result

    @router.post(base_path + "/findings/{finding_id}/resolve")
    async def post_finding_resolve(
        owner: str,
        repo: str,
        pr_number: int,
        finding_id: str,
        payload: FindingResolveRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        canonical = _canonical_or_400(owner, repo, pr_number)
        try:
            finding = holder.store.set_resolved(
                canonical,
                pr_number,
                finding_id,
                actor=principal.user.login,
                resolved=payload.resolved,
            )
        except InspectorNotFoundError as exc:
            raise _not_found(exc) from exc
        return {"finding": finding}

    @router.post(base_path + "/actions", status_code=status.HTTP_202_ACCEPTED)
    async def post_inspector_action(
        owner: str,
        repo: str,
        pr_number: int,
        payload: InspectorActionRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        canonical = _canonical_or_400(owner, repo, pr_number)
        try:
            action, deduplicated = holder.store.queue_action(
                canonical, pr_number, payload, actor=principal.user.login
            )
        except InspectorNotFoundError as exc:
            raise _not_found(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        if event_bus is not None and not deduplicated:
            event_bus.publish(
                "inspector.action_queued",
                {
                    "pr_number": pr_number,
                    "action": payload.action,
                    "requested_by": principal.user.login,
                },
                repository=canonical,
            )
        return {"action": action, "deduplicated": deduplicated}

    return router
