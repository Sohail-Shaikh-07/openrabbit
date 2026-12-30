"""Unified PR Inbox, Stacked PR Trees, and Triage Queue API (OP-212).

Combines SQLite pull request inbox persistence with live Graphite-style stack
topology computation (:func:`github_.stacks.build_stack_graph`) and 5-bucket
review triage classification:
- ``needs_review``
- ``blocked_or_failing``
- ``ready_to_merge``
- ``waiting_on_author_or_stack``
- ``drafts_and_merged``
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.v1.auth_routes import PlatformAuthRuntime
from api.v1.events import PlatformEventBus
from configs.schema import DetectionMode, QualityGateGrade, parse_owner_repo
from configs.settings import Settings
from github_.models import PullRequestRef, PullRequestSummary, User
from github_.stacks import StackContext, build_stack_graph

InboxPrState = Literal["open", "draft", "merged", "closed"]
InboxCiState = Literal["passing", "pending", "failing"]
InboxApprovabilityVerdict = Literal[
    "approved",
    "would_approve",
    "needs_human",
    "blocked",
    "pending",
]
InboxReviewStatus = Literal["queued", "in_progress", "reviewed"]
TriageBucket = Literal[
    "needs_review",
    "blocked_or_failing",
    "ready_to_merge",
    "waiting_on_author_or_stack",
    "drafts_and_merged",
]

ALL_TRIAGE_BUCKETS: tuple[TriageBucket, ...] = (
    "needs_review",
    "blocked_or_failing",
    "ready_to_merge",
    "waiting_on_author_or_stack",
    "drafts_and_merged",
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clean_text(value: str, *, max_len: int = 240) -> str:
    cleaned = _CONTROL_RE.sub("", value or "").strip()
    return cleaned[:max_len]


def _normalize_repo(raw: str) -> tuple[str, str]:
    owner, repo = parse_owner_repo(raw, field_name="repository")
    canonical = f"{owner}/{repo}"
    return canonical.lower(), canonical


class UpsertInboxPrRequest(BaseModel):
    """Payload to register or update a pull request in the Unified PR Inbox."""

    model_config = ConfigDict(extra="forbid")

    repository: str
    pr_number: int = Field(ge=1, le=10_000_000)
    title: str = Field(min_length=1, max_length=300)
    author_login: str = Field(min_length=1, max_length=80)
    state: InboxPrState = "open"
    head_ref: str = Field(min_length=1, max_length=160)
    head_sha: str = Field(default="0" * 40, min_length=7, max_length=64)
    base_ref: str = Field(default="main", min_length=1, max_length=160)
    default_branch: str = Field(default="main", min_length=1, max_length=120)
    html_url: str = Field(default="", max_length=400)
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    changed_files_count: int = Field(default=0, ge=0)
    labels: list[str] = Field(default_factory=list, max_length=40)
    quality_gate_grade: QualityGateGrade = "A"
    quality_gate_passed: bool = True
    confidence_score: int = Field(default=5, ge=0, le=5)
    effort_score: int = Field(default=2, ge=1, le=5)
    approvability_verdict: InboxApprovabilityVerdict = "pending"
    findings_critical: int = Field(default=0, ge=0)
    findings_high: int = Field(default=0, ge=0)
    findings_medium: int = Field(default=0, ge=0)
    findings_low: int = Field(default=0, ge=0)
    unresolved_threads: int = Field(default=0, ge=0)
    ci_state: InboxCiState = "passing"
    review_status: InboxReviewStatus = "reviewed"
    detection_mode: DetectionMode = "balanced"
    detail: dict[str, Any] = Field(default_factory=dict)

    @field_validator("repository")
    @classmethod
    def _validate_repo(cls, value: str) -> str:
        _, canonical = _normalize_repo(value)
        return canonical

    @field_validator("title", "author_login", "head_ref", "base_ref", "default_branch")
    @classmethod
    def _validate_clean_line(cls, value: str) -> str:
        cleaned = _clean_text(value, max_len=300)
        if not cleaned:
            raise ValueError("Required PR field cannot be blank")
        return cleaned

    @field_validator("html_url")
    @classmethod
    def _validate_html_url(cls, value: str) -> str:
        cleaned = _clean_text(value, max_len=400)
        if cleaned and not cleaned.startswith("https://"):
            raise ValueError("html_url must use https:// when provided")
        return cleaned

    @field_validator("labels")
    @classmethod
    def _validate_labels(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for raw in values:
            cleaned = _clean_text(raw, max_len=64)
            if cleaned and cleaned not in out:
                out.append(cleaned)
        return out

    @field_validator("detail")
    @classmethod
    def _validate_detail_size(cls, value: dict[str, Any]) -> dict[str, Any]:
        serialized = json.dumps(value)
        if len(serialized) > 262_144:
            raise ValueError("detail payload exceeds maximum 256 KB limit")
        return value


class TriggerReviewRequest(BaseModel):
    """Payload to trigger or re-queue an AI review from the Unified PR Inbox."""

    model_config = ConfigDict(extra="forbid")

    detection_mode: DetectionMode | None = None


def classify_triage_bucket(
    *,
    state: InboxPrState,
    quality_gate_passed: bool,
    ci_state: InboxCiState,
    findings_critical: int,
    findings_high: int,
    approvability_verdict: InboxApprovabilityVerdict,
    unresolved_threads: int,
    stack_readiness: str,
) -> TriageBucket:
    """Deterministically assign a pull request to one of 5 inbox triage buckets."""
    if state in {"draft", "merged", "closed"}:
        return "drafts_and_merged"
    if (
        not quality_gate_passed
        or ci_state == "failing"
        or findings_critical > 0
        or findings_high > 0
        or approvability_verdict == "blocked"
        or stack_readiness == "cycle_detected"
    ):
        return "blocked_or_failing"
    if (
        stack_readiness in {"blocked_by_parent", "parent_draft", "parent_merged_retarget_needed"}
        or unresolved_threads > 0
    ):
        return "waiting_on_author_or_stack"
    if (
        quality_gate_passed
        and ci_state == "passing"
        and unresolved_threads == 0
        and approvability_verdict in {"approved", "would_approve"}
        and stack_readiness in {"standalone", "ready_in_stack"}
    ):
        return "ready_to_merge"
    return "needs_review"


def _row_to_pr_summary(row: sqlite3.Row) -> PullRequestSummary:
    repo = str(row["repository"])
    owner = repo.split("/")[0]
    state_raw = str(row["state"])
    gh_state: Literal["open", "closed"] = "closed" if state_raw in {"merged", "closed"} else "open"
    is_draft = state_raw == "draft"
    created_dt = datetime.fromisoformat(str(row["created_at"]))
    updated_dt = datetime.fromisoformat(str(row["updated_at"]))
    merged_dt = updated_dt if state_raw == "merged" else None
    head_ref = str(row["head_ref"])
    base_ref = str(row["base_ref"])
    return PullRequestSummary(
        number=int(row["pr_number"]),
        title=str(row["title"]),
        state=gh_state,
        draft=is_draft,
        user=User(login=str(row["author_login"]), id=1),
        head=PullRequestRef.model_validate(
            {
                "ref": head_ref,
                "sha": str(row["head_sha"]),
                "label": f"{owner}:{head_ref}",
                "repo": {"full_name": repo},
            }
        ),
        base=PullRequestRef.model_validate(
            {
                "ref": base_ref,
                "sha": "0" * 40,
                "label": f"{owner}:{base_ref}",
                "repo": {"full_name": repo},
            }
        ),
        created_at=created_dt,
        updated_at=updated_dt,
        merged_at=merged_dt,
        html_url=str(row["html_url"]) or None,
    )


def _format_inbox_item(
    row: sqlite3.Row,
    stack_ctx: StackContext | None,
    *,
    include_detail: bool = False,
) -> dict[str, Any]:
    state: InboxPrState = row["state"]
    qg_passed = bool(int(row["quality_gate_passed"]))
    ci_state: InboxCiState = row["ci_state"]
    crit = int(row["findings_critical"])
    high = int(row["findings_high"])
    med = int(row["findings_medium"])
    low = int(row["findings_low"])
    verdict: InboxApprovabilityVerdict = row["approvability_verdict"]
    unresolved = int(row["unresolved_threads"])

    if stack_ctx is not None:
        target_node = next(
            (n for n in stack_ctx.stack_nodes if n.number == stack_ctx.pr_number),
            None,
        )
        stack_payload: dict[str, Any] = {
            "is_stacked": stack_ctx.is_stacked,
            "readiness": stack_ctx.readiness,
            "position_in_chain": stack_ctx.position_in_chain,
            "chain_depth": stack_ctx.chain_depth,
            "root_pr_number": stack_ctx.root_pr_number,
            "parent_pr_number": stack_ctx.parent_pr_number,
            "child_numbers": list(target_node.child_numbers) if target_node else [],
            "blocking_ancestors": list(stack_ctx.blocking_ancestors),
        }
        if include_detail:
            stack_payload["markdown"] = stack_ctx.to_markdown(include_mermaid=False)
            stack_payload["mermaid"] = stack_ctx.to_mermaid()
            stack_payload["stack_nodes"] = [n.as_dict() for n in stack_ctx.stack_nodes]
        readiness_val = stack_ctx.readiness
    else:
        stack_payload = {
            "is_stacked": False,
            "readiness": "standalone",
            "position_in_chain": 1,
            "chain_depth": 1,
            "root_pr_number": int(row["pr_number"]),
            "parent_pr_number": None,
            "child_numbers": [],
            "blocking_ancestors": [],
        }
        readiness_val = "standalone"

    bucket = classify_triage_bucket(
        state=state,
        quality_gate_passed=qg_passed,
        ci_state=ci_state,
        findings_critical=crit,
        findings_high=high,
        approvability_verdict=verdict,
        unresolved_threads=unresolved,
        stack_readiness=readiness_val,
    )

    payload: dict[str, Any] = {
        "repository": str(row["repository"]),
        "pr_number": int(row["pr_number"]),
        "title": str(row["title"]),
        "author_login": str(row["author_login"]),
        "state": state,
        "head_ref": str(row["head_ref"]),
        "head_sha": str(row["head_sha"]),
        "base_ref": str(row["base_ref"]),
        "default_branch": str(row["default_branch"]),
        "html_url": str(row["html_url"]),
        "additions": int(row["additions"]),
        "deletions": int(row["deletions"]),
        "changed_files_count": int(row["changed_files_count"]),
        "labels": list(json.loads(str(row["labels_json"]))),
        "quality_gate_grade": str(row["quality_gate_grade"]),
        "quality_gate_passed": qg_passed,
        "confidence_score": int(row["confidence_score"]),
        "effort_score": int(row["effort_score"]),
        "approvability_verdict": verdict,
        "findings": {
            "critical": crit,
            "high": high,
            "medium": med,
            "low": low,
            "total": crit + high + med + low,
        },
        "unresolved_threads": unresolved,
        "ci_state": ci_state,
        "review_status": str(row["review_status"]),
        "detection_mode": str(row["detection_mode"]),
        "triage_bucket": bucket,
        "stack": stack_payload,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }
    if include_detail:
        raw_detail = json.loads(str(row["detail_json"]))
        payload["detail"] = raw_detail if isinstance(raw_detail, dict) else {}
    return payload


class PullRequestInboxStore:
    """SQLite persistence backing the Unified PR Inbox and Stacked PR queue."""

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
                CREATE TABLE IF NOT EXISTS inbox_pull_requests (
                    repo_key TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    author_login TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'open',
                    head_ref TEXT NOT NULL,
                    head_sha TEXT NOT NULL,
                    base_ref TEXT NOT NULL DEFAULT 'main',
                    default_branch TEXT NOT NULL DEFAULT 'main',
                    html_url TEXT NOT NULL DEFAULT '',
                    additions INTEGER NOT NULL DEFAULT 0,
                    deletions INTEGER NOT NULL DEFAULT 0,
                    changed_files_count INTEGER NOT NULL DEFAULT 0,
                    labels_json TEXT NOT NULL DEFAULT '[]',
                    quality_gate_grade TEXT NOT NULL DEFAULT 'A',
                    quality_gate_passed INTEGER NOT NULL DEFAULT 1,
                    confidence_score INTEGER NOT NULL DEFAULT 5,
                    effort_score INTEGER NOT NULL DEFAULT 2,
                    approvability_verdict TEXT NOT NULL DEFAULT 'pending',
                    findings_critical INTEGER NOT NULL DEFAULT 0,
                    findings_high INTEGER NOT NULL DEFAULT 0,
                    findings_medium INTEGER NOT NULL DEFAULT 0,
                    findings_low INTEGER NOT NULL DEFAULT 0,
                    unresolved_threads INTEGER NOT NULL DEFAULT 0,
                    ci_state TEXT NOT NULL DEFAULT 'passing',
                    review_status TEXT NOT NULL DEFAULT 'reviewed',
                    detection_mode TEXT NOT NULL DEFAULT 'balanced',
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (repo_key, pr_number)
                );

                CREATE INDEX IF NOT EXISTS idx_inbox_prs_updated
                    ON inbox_pull_requests(updated_at DESC);
                """)

    def _compute_repo_stacks(
        self,
        rows: list[sqlite3.Row],
    ) -> dict[tuple[str, int], StackContext]:
        by_repo: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for r in rows:
            by_repo[str(r["repo_key"])].append(r)

        contexts: dict[tuple[str, int], StackContext] = {}
        for repo_key, repo_rows in by_repo.items():
            default_branch = str(repo_rows[0]["default_branch"]) or "main"
            canonical_repo = str(repo_rows[0]["repository"])
            summaries = [_row_to_pr_summary(r) for r in repo_rows]
            graph = build_stack_graph(
                summaries,
                default_branch=default_branch,
                default_repo=canonical_repo,
            )
            for r in repo_rows:
                pr_num = int(r["pr_number"])
                ctx = graph.context_for(pr_num)
                if ctx is not None:
                    contexts[(repo_key, pr_num)] = ctx
        return contexts

    def upsert_pr(self, payload: UpsertInboxPrRequest) -> dict[str, Any]:
        repo_key, canonical = _normalize_repo(payload.repository)
        now_iso = _utc_now_iso()

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """
                    SELECT created_at, detail_json FROM inbox_pull_requests
                    WHERE repo_key = ? AND pr_number = ?
                    """,
                    (repo_key, payload.pr_number),
                ).fetchone()
                created_at = str(existing["created_at"]) if existing is not None else now_iso
                merged_detail: dict[str, Any] = {}
                if existing is not None:
                    prev_detail = json.loads(str(existing["detail_json"]))
                    if isinstance(prev_detail, dict):
                        merged_detail.update(prev_detail)
                if payload.detail:
                    merged_detail.update(payload.detail)

                conn.execute(
                    """
                    INSERT INTO inbox_pull_requests (
                        repo_key, repository, pr_number, title, author_login, state,
                        head_ref, head_sha, base_ref, default_branch, html_url,
                        additions, deletions, changed_files_count, labels_json,
                        quality_gate_grade, quality_gate_passed, confidence_score,
                        effort_score, approvability_verdict, findings_critical,
                        findings_high, findings_medium, findings_low,
                        unresolved_threads, ci_state, review_status, detection_mode,
                        detail_json, created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    ON CONFLICT(repo_key, pr_number) DO UPDATE SET
                        repository = excluded.repository,
                        title = excluded.title,
                        author_login = excluded.author_login,
                        state = excluded.state,
                        head_ref = excluded.head_ref,
                        head_sha = excluded.head_sha,
                        base_ref = excluded.base_ref,
                        default_branch = excluded.default_branch,
                        html_url = excluded.html_url,
                        additions = excluded.additions,
                        deletions = excluded.deletions,
                        changed_files_count = excluded.changed_files_count,
                        labels_json = excluded.labels_json,
                        quality_gate_grade = excluded.quality_gate_grade,
                        quality_gate_passed = excluded.quality_gate_passed,
                        confidence_score = excluded.confidence_score,
                        effort_score = excluded.effort_score,
                        approvability_verdict = excluded.approvability_verdict,
                        findings_critical = excluded.findings_critical,
                        findings_high = excluded.findings_high,
                        findings_medium = excluded.findings_medium,
                        findings_low = excluded.findings_low,
                        unresolved_threads = excluded.unresolved_threads,
                        ci_state = excluded.ci_state,
                        review_status = excluded.review_status,
                        detection_mode = excluded.detection_mode,
                        detail_json = excluded.detail_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        repo_key,
                        canonical,
                        payload.pr_number,
                        payload.title,
                        payload.author_login,
                        payload.state,
                        payload.head_ref,
                        payload.head_sha,
                        payload.base_ref,
                        payload.default_branch,
                        payload.html_url,
                        payload.additions,
                        payload.deletions,
                        payload.changed_files_count,
                        json.dumps(payload.labels),
                        payload.quality_gate_grade,
                        1 if payload.quality_gate_passed else 0,
                        payload.confidence_score,
                        payload.effort_score,
                        payload.approvability_verdict,
                        payload.findings_critical,
                        payload.findings_high,
                        payload.findings_medium,
                        payload.findings_low,
                        payload.unresolved_threads,
                        payload.ci_state,
                        payload.review_status,
                        payload.detection_mode,
                        json.dumps(merged_detail),
                        created_at,
                        now_iso,
                    ),
                )
                repo_rows = conn.execute(
                    "SELECT * FROM inbox_pull_requests WHERE repo_key = ?",
                    (repo_key,),
                ).fetchall()
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        contexts = self._compute_repo_stacks(repo_rows)
        target_row = next(r for r in repo_rows if int(r["pr_number"]) == payload.pr_number)
        return _format_inbox_item(
            target_row,
            contexts.get((repo_key, payload.pr_number)),
            include_detail=True,
        )

    def get_pr(self, repository: str, pr_number: int) -> dict[str, Any] | None:
        repo_key, _ = _normalize_repo(repository)
        with contextlib.closing(self._connect()) as conn:
            repo_rows = conn.execute(
                "SELECT * FROM inbox_pull_requests WHERE repo_key = ?",
                (repo_key,),
            ).fetchall()
        target_row = next(
            (r for r in repo_rows if int(r["pr_number"]) == pr_number),
            None,
        )
        if target_row is None:
            return None
        contexts = self._compute_repo_stacks(repo_rows)
        return _format_inbox_item(
            target_row,
            contexts.get((repo_key, pr_number)),
            include_detail=True,
        )

    def trigger_review(
        self,
        repository: str,
        pr_number: int,
        *,
        detection_mode: DetectionMode | None = None,
    ) -> dict[str, Any] | None:
        repo_key, _ = _normalize_repo(repository)
        now_iso = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """
                    SELECT detection_mode FROM inbox_pull_requests
                    WHERE repo_key = ? AND pr_number = ?
                    """,
                    (repo_key, pr_number),
                ).fetchone()
                if existing is None:
                    conn.execute("ROLLBACK")
                    return None
                effective_mode = detection_mode or str(existing["detection_mode"])
                conn.execute(
                    """
                    UPDATE inbox_pull_requests
                    SET review_status = 'queued', detection_mode = ?, updated_at = ?
                    WHERE repo_key = ? AND pr_number = ?
                    """,
                    (effective_mode, now_iso, repo_key, pr_number),
                )
                repo_rows = conn.execute(
                    "SELECT * FROM inbox_pull_requests WHERE repo_key = ?",
                    (repo_key,),
                ).fetchall()
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        contexts = self._compute_repo_stacks(repo_rows)
        target_row = next(r for r in repo_rows if int(r["pr_number"]) == pr_number)
        return _format_inbox_item(
            target_row,
            contexts.get((repo_key, pr_number)),
            include_detail=True,
        )

    def query_inbox(
        self,
        *,
        bucket: TriageBucket | None = None,
        repository: str | None = None,
        grade: QualityGateGrade | None = None,
        stacked_only: bool = False,
        author: str | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            all_rows = conn.execute("""
                SELECT * FROM inbox_pull_requests
                ORDER BY updated_at DESC, pr_number DESC
                """).fetchall()

        contexts = self._compute_repo_stacks(all_rows)
        all_items = [
            _format_inbox_item(
                row,
                contexts.get((str(row["repo_key"]), int(row["pr_number"]))),
                include_detail=False,
            )
            for row in all_rows
        ]

        repositories = sorted({item["repository"] for item in all_items})

        # Compute bucket counts BEFORE bucket tab filter (after repo/search/grade/stacked filters)
        repo_norm = repository.strip().lower() if (repository and repository.strip()) else None
        author_norm = author.strip().lower() if (author and author.strip()) else None
        search_norm = search.strip().lower() if (search and search.strip()) else None

        pre_bucket_items: list[dict[str, Any]] = []
        for item in all_items:
            if repo_norm and item["repository"].lower() != repo_norm:
                continue
            if grade and item["quality_gate_grade"] != grade:
                continue
            if stacked_only and not item["stack"]["is_stacked"]:
                continue
            if author_norm and item["author_login"].lower() != author_norm:
                continue
            if search_norm:
                haystack = (
                    f"#{item['pr_number']} {item['title']} {item['repository']} "
                    f"{item['author_login']} {item['head_ref']} {item['base_ref']}"
                ).lower()
                if search_norm not in haystack:
                    continue
            pre_bucket_items.append(item)

        bucket_counts: dict[str, int] = {"all": len(pre_bucket_items)}
        for b_name in ALL_TRIAGE_BUCKETS:
            bucket_counts[b_name] = sum(
                1 for item in pre_bucket_items if item["triage_bucket"] == b_name
            )

        filtered_items = (
            [item for item in pre_bucket_items if item["triage_bucket"] == bucket]
            if bucket is not None
            else pre_bucket_items
        )

        # Build topological stack groups for Stacked PR Tree mode
        stack_groups = _build_stack_groups(filtered_items)

        return {
            "total": len(filtered_items),
            "bucket_counts": bucket_counts,
            "repositories": repositories,
            "items": filtered_items,
            "stack_groups": stack_groups,
        }


def _build_stack_groups(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group filtered PR items by `(repository, root_pr_number)` in topological parent->child order."""
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        key = (
            str(item["repository"]),
            int(item["stack"]["root_pr_number"]),
        )
        grouped[key].append(item)

    groups_out: list[dict[str, Any]] = []
    for (repo, root_num), members in grouped.items():
        members_sorted = sorted(
            members,
            key=lambda m: (
                int(m["stack"]["position_in_chain"]),
                int(m["pr_number"]),
            ),
        )
        is_multi_stack = len(members_sorted) > 1 or bool(members_sorted[0]["stack"]["is_stacked"])
        first_member = members_sorted[0]
        trunk_branch = (
            str(first_member["base_ref"])
            if int(first_member["pr_number"]) == root_num
            else str(first_member["default_branch"])
        )
        groups_out.append(
            {
                "group_id": f"{repo}#{root_num}",
                "repository": repo,
                "root_pr_number": root_num,
                "trunk_branch": trunk_branch,
                "is_stacked": is_multi_stack,
                "chain_depth": max(int(m["stack"]["chain_depth"]) for m in members_sorted),
                "prs": members_sorted,
            }
        )
    return groups_out


class LazyInboxStoreHolder:
    """Defers SQLite file creation until an `/api/v1/inbox` route is invoked."""

    def __init__(
        self,
        settings: Settings,
        store: PullRequestInboxStore | None = None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def store(self) -> PullRequestInboxStore:
        if self._store is None:
            db_path = self._settings.resolved_platform_auth_db_path().parent / "pr_inbox.db"
            self._store = PullRequestInboxStore(db_path)
        return self._store


def build_inbox_router(
    runtime: PlatformAuthRuntime,
    holder: LazyInboxStoreHolder,
    *,
    event_bus: PlatformEventBus | None = None,
) -> APIRouter:
    """Create the `/api/v1/inbox` Unified PR Inbox router."""
    router = APIRouter(prefix="/api/v1/inbox", tags=["inbox"])
    require_read = runtime.require_scope("reviews:read")
    require_write = runtime.require_scope("reviews:write")

    @router.get("/prs")
    async def list_inbox_pull_requests(
        request: Request,
        bucket: TriageBucket | None = None,
        repository: str | None = None,
        grade: QualityGateGrade | None = None,
        stacked_only: bool = Query(default=False),
        author: str | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        require_read(request)
        return holder.store.query_inbox(
            bucket=bucket,
            repository=repository,
            grade=grade,
            stacked_only=stacked_only,
            author=author,
            search=search,
        )

    @router.post("/prs", status_code=status.HTTP_201_CREATED)
    async def upsert_inbox_pull_request(
        payload: UpsertInboxPrRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        item = holder.store.upsert_pr(payload)
        if event_bus is not None:
            event_bus.publish(
                "inbox.pr_upserted",
                {
                    "pr_number": item["pr_number"],
                    "triage_bucket": item["triage_bucket"],
                    "actor": principal.user.login,
                },
                repository=item["repository"],
            )
        return {"pull_request": item}

    @router.get("/prs/{owner}/{repo}/{pr_number}")
    async def get_inbox_pull_request(
        owner: str,
        repo: str,
        pr_number: int,
        request: Request,
    ) -> dict[str, Any]:
        require_read(request)
        if pr_number < 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="pr_number must be a positive integer.",
            )
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        item = holder.store.get_pr(canonical, pr_number)
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Pull request {canonical}#{pr_number} not found.",
            )
        return {"pull_request": item}

    @router.post("/prs/{owner}/{repo}/{pr_number}/trigger-review")
    async def trigger_inbox_pull_request_review(
        owner: str,
        repo: str,
        pr_number: int,
        payload: TriggerReviewRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        if pr_number < 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="pr_number must be a positive integer.",
            )
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        updated = holder.store.trigger_review(
            canonical,
            pr_number,
            detection_mode=payload.detection_mode,
        )
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Pull request {canonical}#{pr_number} not found.",
            )
        if event_bus is not None:
            event_bus.publish(
                "review.queued",
                {
                    "pr_number": pr_number,
                    "detection_mode": updated["detection_mode"],
                    "triggered_by": principal.user.login,
                },
                repository=canonical,
            )
        return {"pull_request": updated}

    return router
