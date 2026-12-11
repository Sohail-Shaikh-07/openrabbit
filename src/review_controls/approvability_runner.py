"""Approvability Preview Mode, GitHub APPROVE publisher, and thread auto-rerun (OP-188).

Coordinates the full runtime lifecycle around :class:`ApprovabilityPolicyEngine`:

1. **Preview Mode vs Active Approval**:
   * When ``preview: true``, publishes the ``OpenRabbit - Approvability`` Check
     Run (``Would auto-approve (Preview Mode)`` or ``Would require human review
     (Preview Mode)``) and records an audit ledger entry without ever submitting
     a GitHub ``APPROVE`` review.
   * When ``preview: false`` and the verdict is ``approve``, checks existing PR
     reviews to avoid duplicate approvals on the same ``head_sha``, submits
     ``APPROVE`` pinned to ``commit_id=head_sha`` (TOCTOU-safe), and handles
     GitHub ``422`` self-approval rejections gracefully in PAT mode.
2. **Thread-Resolution Auto-Rerun (``pull_request_review_thread``)**:
   * Queries live PR review thread ``isResolved`` state via GitHub GraphQL
     (:meth:`RepositoryHandle.list_pull_review_threads`), folding in the
     just-resolved ``thread_node_id`` to tolerate read-after-write replication
     lag.
   * When the final outstanding review thread on the PR is resolved
     (``unresolved_threads == 0``):
     - If the cached snapshot for the current ``head_sha`` was already withheld
       solely due to review threads/comments (``eligible_once_threads_resolved``
       and ``custom_guidelines_verified``), transitions immediately regardless
       of ``auto_rerun`` (Macroscope ``Would Approve`` resolution parity).
     - Otherwise, when ``policy.auto_rerun`` is enabled, triggers a full
       Approvability re-evaluation on the current ``head_sha``.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from agents.critic import ConfidenceAssessment
from agents.llm import LLMClient
from agents.models import Finding, Severity
from cli.logging import get_logger
from configs.schema import ApprovabilitySettings
from github_.check_runs import CHECK_NAME_APPROVABILITY, GitHubCheckRunPublisher
from github_.client import GitHubAPIError
from github_.diff import parse_patch
from github_.inline_replies import DEFAULT_OPENRABBIT_BOT_LOGINS
from github_.models import CheckRun, PullRequest, Review
from github_.pr import ParsedFile, PullRequestPayload
from github_.repository import RepositoryHandle
from quality.models import ToolRunResult, ToolStatus
from ranking.ranker import RankedFinding
from review_controls.approvability import (
    ApprovabilityDecision,
    ApprovabilityDiscoveryResult,
    ApprovabilityPolicy,
    ApprovabilityPolicyEngine,
    ApprovabilityVerdictKind,
    discover_approvability_policy,
    resolve_effective_approvability_policy,
)
from review_controls.check_run_agents import CheckRunAgentSuiteResult

_log = get_logger(__name__)

APPROVABILITY_STATE_FILENAME = "approvability_state.json"
MAX_LEDGER_ENTRIES = 200
MAX_SNAPSHOTS = 200

ApprovalSubmissionStatus = Literal[
    "approved",
    "already_approved",
    "preview_only",
    "not_eligible",
    "rejected_by_github",
]
ThreadRerunAction = Literal[
    "evaluated",
    "threads_remaining",
    "recorded_unresolved",
    "auto_rerun_disabled",
    "skipped_closed_pr",
    "ignored_action",
]


class ReviewThreadEventLike(Protocol):
    """Structural interface satisfied by ``ReviewThreadWebhookEvent``."""

    @property
    def action(self) -> str: ...

    @property
    def repository(self) -> str: ...

    @property
    def pr_number(self) -> int: ...

    @property
    def thread_node_id(self) -> str: ...

    @property
    def comment_ids(self) -> tuple[int, ...]: ...

    @property
    def resolved_by_login(self) -> str | None: ...

    @property
    def installation_id(self) -> int | None: ...


@dataclass(frozen=True)
class SerializedFinding:
    """Compact JSON-serializable representation of an unanchored finding."""

    severity: str
    category: str
    file: str
    line: int
    title: str
    reason: str
    suggestion: str
    confidence: float = 0.85

    @classmethod
    def from_finding(cls, finding: Finding) -> SerializedFinding:
        return cls(
            severity=finding.severity.name,
            category=finding.category,
            file=finding.file,
            line=finding.line,
            title=finding.title,
            reason=finding.reason,
            suggestion=finding.suggestion,
            confidence=finding.confidence,
        )

    def to_finding(self) -> Finding:
        sev = Severity[self.severity] if self.severity in Severity.__members__ else Severity.medium
        return Finding(
            severity=sev,
            category=self.category,
            file=self.file,
            line=self.line,
            title=self.title,
            reason=self.reason,
            suggestion=self.suggestion,
            confidence=self.confidence,
        )


@dataclass(frozen=True)
class ApprovabilitySnapshot:
    """Latest Approvability evaluation state for one ``(repository, pr_number)``."""

    repository: str
    pr_number: int
    head_sha: str
    verdict: ApprovabilityVerdictKind
    eligible_once_threads_resolved: bool
    custom_guidelines_verified: bool
    preview: bool
    mode: str
    unresolved_threads: int
    updated_at: str
    unanchored_findings: tuple[SerializedFinding, ...] = ()
    sticky_non_thread_blockers: tuple[str, ...] = ()
    confidence_score: int | None = None
    confidence_max: int = 5
    confidence_label: str = ""
    confidence_risk: str = "low"


@dataclass(frozen=True)
class ApprovabilityLedgerEntry:
    """Audit record of an Approvability active or Preview Mode verdict."""

    repository: str
    pr_number: int
    head_sha: str
    trigger: str
    verdict: ApprovabilityVerdictKind
    mode: str
    preview: bool
    approval_status: ApprovalSubmissionStatus
    reasons: tuple[str, ...]
    recorded_at: str


@dataclass(frozen=True)
class ApprovabilityStateData:
    """Persisted Approvability snapshots and verdict ledger."""

    snapshots: dict[str, ApprovabilitySnapshot] = field(default_factory=dict)
    ledger: tuple[ApprovabilityLedgerEntry, ...] = ()


class ApprovabilityStateStore(Protocol):
    """Storage interface for Approvability snapshots and audit ledger entries."""

    def load(self) -> ApprovabilityStateData: ...

    def save(self, state: ApprovabilityStateData) -> None: ...


class InMemoryApprovabilityStateStore:
    """In-memory Approvability state store for unit tests."""

    def __init__(self, initial: ApprovabilityStateData | None = None) -> None:
        self._state = initial or ApprovabilityStateData()

    def load(self) -> ApprovabilityStateData:
        return self._state

    def save(self, state: ApprovabilityStateData) -> None:
        self._state = state


class FileApprovabilityStateStore:
    """Atomic JSON-on-disk Approvability state store."""

    SCHEMA_VERSION = 1

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> ApprovabilityStateData:
        if not self._path.is_file():
            return ApprovabilityStateData()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ApprovabilityStateData()
        if not isinstance(raw, dict) or raw.get("version") != self.SCHEMA_VERSION:
            return ApprovabilityStateData()

        snapshots: dict[str, ApprovabilitySnapshot] = {}
        raw_snaps = raw.get("snapshots")
        if isinstance(raw_snaps, dict):
            for key, val in raw_snaps.items():
                if not isinstance(val, dict):
                    continue
                try:
                    raw_unanchored = val.get("unanchored_findings") or []
                    unanchored = tuple(
                        SerializedFinding(**item)
                        for item in raw_unanchored
                        if isinstance(item, dict)
                    )
                    snapshots[str(key)] = ApprovabilitySnapshot(
                        repository=str(val["repository"]),
                        pr_number=int(val["pr_number"]),
                        head_sha=str(val["head_sha"]),
                        verdict=val["verdict"],
                        eligible_once_threads_resolved=bool(
                            val.get("eligible_once_threads_resolved", False)
                        ),
                        custom_guidelines_verified=bool(
                            val.get("custom_guidelines_verified", False)
                        ),
                        preview=bool(val.get("preview", False)),
                        mode=str(val.get("mode", "permissive")),
                        unresolved_threads=int(val.get("unresolved_threads", 0)),
                        updated_at=str(val.get("updated_at", "")),
                        unanchored_findings=unanchored,
                        sticky_non_thread_blockers=tuple(
                            str(b) for b in (val.get("sticky_non_thread_blockers") or [])
                        ),
                        confidence_score=(
                            int(val["confidence_score"])
                            if isinstance(val.get("confidence_score"), int)
                            else None
                        ),
                        confidence_max=int(val.get("confidence_max", 5)),
                        confidence_label=str(val.get("confidence_label", "")),
                        confidence_risk=str(val.get("confidence_risk", "low")),
                    )
                except (KeyError, TypeError, ValueError):
                    continue

        ledger: list[ApprovabilityLedgerEntry] = []
        raw_ledger = raw.get("ledger")
        if isinstance(raw_ledger, list):
            for entry in raw_ledger:
                if not isinstance(entry, dict):
                    continue
                try:
                    ledger.append(
                        ApprovabilityLedgerEntry(
                            repository=str(entry["repository"]),
                            pr_number=int(entry["pr_number"]),
                            head_sha=str(entry["head_sha"]),
                            trigger=str(entry.get("trigger", "review")),
                            verdict=entry["verdict"],
                            mode=str(entry.get("mode", "permissive")),
                            preview=bool(entry.get("preview", False)),
                            approval_status=entry["approval_status"],
                            reasons=tuple(str(r) for r in (entry.get("reasons") or [])),
                            recorded_at=str(entry.get("recorded_at", "")),
                        )
                    )
                except (KeyError, TypeError, ValueError):
                    continue

        return ApprovabilityStateData(snapshots=snapshots, ledger=tuple(ledger))

    def save(self, state: ApprovabilityStateData) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.SCHEMA_VERSION,
            "snapshots": {key: asdict(snap) for key, snap in sorted(state.snapshots.items())},
            "ledger": [asdict(item) for item in state.ledger[-MAX_LEDGER_ENTRIES:]],
        }
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self._path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class ApprovabilityExecutionResult:
    """End-to-end outcome of evaluating and publishing Approvability on a PR."""

    decision: ApprovabilityDecision
    approval_status: ApprovalSubmissionStatus
    check_run: CheckRun | None = None
    review: Review | None = None


@dataclass(frozen=True)
class ApprovabilityThreadActionResult:
    """Outcome of handling a ``pull_request_review_thread`` webhook event."""

    action: ThreadRerunAction
    unresolved_threads: int
    execution: ApprovabilityExecutionResult | None = None


def _pr_key(repository: str, pr_number: int) -> str:
    return f"{repository.strip().casefold()}#{pr_number}"


def _format_approval_review_body(decision: ApprovabilityDecision) -> str:
    lines = [
        "**OpenRabbit Automatic Approval**",
        "",
        f"Approved under `{decision.mode}` Approvability policy.",
    ]
    if decision.reasons:
        lines.append("")
        for reason in decision.reasons[:5]:
            lines.append(f"- {reason}")
    return "\n".join(lines)


async def _has_active_bot_approval_on_sha(
    handle: RepositoryHandle,
    *,
    pr_number: int,
    head_sha: str,
    bot_logins: frozenset[str],
) -> bool:
    reviews = await handle.list_pull_reviews(pr_number)
    latest_by_bot: dict[str, tuple[str, str | None]] = {}
    for rev in reviews:
        login = rev.user.login.strip().casefold()
        if login not in bot_logins:
            continue
        state_upper = rev.state.strip().upper()
        if state_upper == "COMMENTED":
            continue
        latest_by_bot[login] = (state_upper, rev.commit_id)
    return any(
        state == "APPROVED" and commit_id == head_sha for state, commit_id in latest_by_bot.values()
    )


async def _build_minimal_pr_payload(
    handle: RepositoryHandle,
    pull_request: PullRequest,
) -> PullRequestPayload:
    files = await handle.list_pull_files(pull_request.number)
    parsed = [
        ParsedFile(
            file=f,
            hunks=parse_patch(f.patch) if f.patch else [],
        )
        for f in files
    ]
    return PullRequestPayload(
        pull_request=pull_request,
        files=parsed,
        commits=[],
        linked_issues=[],
    )


FullReviewApprovabilityRunner = Callable[
    [PullRequest, RepositoryHandle],
    Awaitable["ApprovabilityExecutionResult"],
]


class ApprovabilityCoordinator:
    """Executes Approvability evaluations, Preview/Active publishing, and thread auto-reruns."""

    def __init__(
        self,
        *,
        workspace_root: Path | None = None,
        settings: ApprovabilitySettings | None = None,
        engine: ApprovabilityPolicyEngine | None = None,
        llm_client: LLMClient | None = None,
        state_store: ApprovabilityStateStore | None = None,
        bot_logins: Collection[str] = DEFAULT_OPENRABBIT_BOT_LOGINS,
        publish_check_runs: bool = True,
        full_review_runner: FullReviewApprovabilityRunner | None = None,
    ) -> None:
        self._workspace_root = workspace_root
        self._settings = settings or ApprovabilitySettings()
        self._engine = engine or ApprovabilityPolicyEngine(llm_client=llm_client)
        self._state_store = state_store or InMemoryApprovabilityStateStore()
        self._bot_logins = frozenset(
            login.strip().casefold() for login in bot_logins if login.strip()
        )
        self._publish_check_runs = publish_check_runs
        self._full_review_runner = full_review_runner
        self._state_lock = asyncio.Lock()
        self._pr_locks: dict[str, asyncio.Lock] = {}
        self._pr_refcounts: dict[str, int] = {}

    @asynccontextmanager
    async def _acquire_pr_lock(self, key: str) -> AsyncIterator[None]:
        lock = self._pr_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._pr_locks[key] = lock
        self._pr_refcounts[key] = self._pr_refcounts.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            rem = self._pr_refcounts.get(key, 1) - 1
            if rem <= 0:
                self._pr_refcounts.pop(key, None)
                self._pr_locks.pop(key, None)
            else:
                self._pr_refcounts[key] = rem

    def _discover_policy(
        self,
        override_policy: ApprovabilityPolicy | None = None,
    ) -> ApprovabilityDiscoveryResult:
        if override_policy is not None:
            return ApprovabilityDiscoveryResult(policy=override_policy, error=None)
        if self._workspace_root is not None:
            return discover_approvability_policy(self._workspace_root)
        return ApprovabilityDiscoveryResult(policy=None, error=None)

    async def evaluate_and_publish(
        self,
        pr_payload: Any,
        *,
        handle: RepositoryHandle,
        policy: ApprovabilityPolicy | None = None,
        findings: Sequence[Finding | RankedFinding] = (),
        unanchored_findings: Sequence[Finding] = (),
        unresolved_threads: int | None = None,
        confidence: ConfidenceAssessment | None = None,
        quality_results: Sequence[ToolRunResult] = (),
        check_run_suite: CheckRunAgentSuiteResult | None = None,
        ci_checks_passed: bool | None = None,
        manual_trigger: bool = False,
        trigger: str = "review",
    ) -> ApprovabilityExecutionResult:
        """Evaluate Approvability, publish Check Run, submit APPROVE if active, and persist snapshot."""
        pr = getattr(pr_payload, "pull_request", None)
        pr_number = int(getattr(pr, "number", 0) or 0)
        head_sha = str(getattr(getattr(pr, "head", None), "sha", "") or "")
        key = _pr_key(handle.full_name, pr_number)

        async with self._acquire_pr_lock(key):
            return await self._evaluate_and_publish_locked(
                pr_payload,
                handle=handle,
                pr_number=pr_number,
                head_sha=head_sha,
                policy=policy,
                findings=findings,
                unanchored_findings=unanchored_findings,
                unresolved_threads=unresolved_threads,
                confidence=confidence,
                quality_results=quality_results,
                check_run_suite=check_run_suite,
                ci_checks_passed=ci_checks_passed,
                manual_trigger=manual_trigger,
                trigger=trigger,
            )

    async def _evaluate_and_publish_locked(
        self,
        pr_payload: Any,
        *,
        handle: RepositoryHandle,
        pr_number: int,
        head_sha: str,
        policy: ApprovabilityPolicy | None,
        findings: Sequence[Finding | RankedFinding],
        unanchored_findings: Sequence[Finding],
        unresolved_threads: int | None,
        confidence: ConfidenceAssessment | None,
        quality_results: Sequence[ToolRunResult],
        check_run_suite: CheckRunAgentSuiteResult | None,
        ci_checks_passed: bool | None,
        manual_trigger: bool,
        trigger: str,
        extra_blockers: Sequence[str] = (),
    ) -> ApprovabilityExecutionResult:
        effective_extra_blockers = list(extra_blockers)
        threads_count = unresolved_threads
        if threads_count is None and pr_number > 0:
            try:
                live_threads = await handle.list_pull_review_threads(pr_number)
                threads_count = sum(1 for t in live_threads if not t.is_resolved)
            except GitHubAPIError as exc:
                _log.warning(
                    "approvability.threads_query_failed",
                    repo=handle.full_name,
                    pr=pr_number,
                    status_code=exc.status_code,
                )
                threads_count = 0
                effective_extra_blockers.append(
                    "Could not verify unresolved review threads via GitHub GraphQL."
                )
        resolved_threads_count = max(0, threads_count or 0)

        if policy is not None:
            decision = await self._engine.evaluate(
                policy,
                pr_payload,
                findings=findings,
                unresolved_threads=resolved_threads_count,
                confidence=confidence,
                quality_results=quality_results,
                check_run_suite=check_run_suite,
                ci_checks_passed=ci_checks_passed,
                external_blockers=effective_extra_blockers,
            )
        else:
            discovery = self._discover_policy()
            decision = await self._engine.evaluate_discovery(
                discovery,
                pr_payload,
                settings=self._settings,
                findings=findings,
                unresolved_threads=resolved_threads_count,
                confidence=confidence,
                quality_results=quality_results,
                check_run_suite=check_run_suite,
                ci_checks_passed=ci_checks_passed,
                external_blockers=effective_extra_blockers,
                manual_trigger=manual_trigger,
            )

        check_run: CheckRun | None = None
        if self._publish_check_runs and head_sha and decision.verdict != "skipped":
            publisher = GitHubCheckRunPublisher(handle.client, handle.owner, handle.repo)
            check_run = await publisher.complete_check_run(
                head_sha=head_sha,
                spec=decision.check_spec,
            )

        submitted_review: Review | None = None
        if decision.verdict == "would_approve":
            approval_status: ApprovalSubmissionStatus = "preview_only"
        elif decision.should_submit_github_approval and pr_number > 0 and head_sha:
            already = await _has_active_bot_approval_on_sha(
                handle,
                pr_number=pr_number,
                head_sha=head_sha,
                bot_logins=self._bot_logins,
            )
            if already:
                approval_status = "already_approved"
            else:
                try:
                    submitted_review = await handle.create_review(
                        pr_number,
                        body=_format_approval_review_body(decision),
                        event="APPROVE",
                        commit_id=head_sha,
                    )
                except GitHubAPIError as exc:
                    if exc.status_code == 422:
                        _log.warning(
                            "approvability.approve_rejected",
                            repo=handle.full_name,
                            pr=pr_number,
                            status_code=exc.status_code,
                        )
                        approval_status = "rejected_by_github"
                    else:
                        raise
                else:
                    approval_status = "approved"
        else:
            approval_status = "not_eligible"

        sticky_blockers: list[str] = list(extra_blockers)
        failed_tools = [
            r.tool
            for r in quality_results
            if r.status in {ToolStatus.failed, ToolStatus.timed_out, ToolStatus.error}
        ]
        if failed_tools:
            sticky_blockers.append(
                "Local quality gate(s) failed: " + ", ".join(f"`{t}`" for t in failed_tools) + "."
            )
        if check_run_suite is not None:
            failed_cras = [
                it.definition.title
                for it in check_run_suite.items
                if (it.check_spec is not None and it.check_spec.conclusion == "failure")
                or it.status == "error"
            ]
            if failed_cras:
                sticky_blockers.append(
                    "Check Run Agent(s) failed or errored: "
                    + ", ".join(f"`{n}`" for n in failed_cras[:4])
                    + "."
                )
        if ci_checks_passed is False:
            sticky_blockers.append("One or more CI checks failed on the pull request head.")

        now_iso = datetime.now(UTC).isoformat()
        snap_key = _pr_key(handle.full_name, pr_number)
        serialized_unanchored = tuple(
            SerializedFinding.from_finding(f) for f in unanchored_findings
        )
        snapshot = ApprovabilitySnapshot(
            repository=handle.full_name,
            pr_number=pr_number,
            head_sha=head_sha,
            verdict=decision.verdict,
            eligible_once_threads_resolved=decision.eligible_once_threads_resolved,
            custom_guidelines_verified=decision.custom_guidelines_verified,
            preview=decision.preview,
            mode=decision.mode,
            unresolved_threads=resolved_threads_count,
            updated_at=now_iso,
            unanchored_findings=serialized_unanchored,
            sticky_non_thread_blockers=tuple(dict.fromkeys(sticky_blockers)),
            confidence_score=confidence.score if confidence is not None else None,
            confidence_max=confidence.max_score if confidence is not None else 5,
            confidence_label=confidence.label if confidence is not None else "",
            confidence_risk=confidence.merge_risk if confidence is not None else "low",
        )
        ledger_entry = ApprovabilityLedgerEntry(
            repository=handle.full_name,
            pr_number=pr_number,
            head_sha=head_sha,
            trigger=trigger,
            verdict=decision.verdict,
            mode=decision.mode,
            preview=decision.preview,
            approval_status=approval_status,
            reasons=decision.reasons,
            recorded_at=now_iso,
        )

        async with self._state_lock:
            current = self._state_store.load()
            updated_snaps = dict(current.snapshots)
            updated_snaps[snap_key] = snapshot
            if len(updated_snaps) > MAX_SNAPSHOTS:
                oldest_keys = sorted(
                    updated_snaps,
                    key=lambda k: updated_snaps[k].updated_at,
                )[: len(updated_snaps) - MAX_SNAPSHOTS]
                for old_key in oldest_keys:
                    updated_snaps.pop(old_key, None)
            updated_ledger = (*current.ledger, ledger_entry)[-MAX_LEDGER_ENTRIES:]
            self._state_store.save(
                ApprovabilityStateData(
                    snapshots=updated_snaps,
                    ledger=updated_ledger,
                )
            )

        return ApprovabilityExecutionResult(
            decision=decision,
            approval_status=approval_status,
            check_run=check_run,
            review=submitted_review,
        )

    async def handle_review_thread_event(
        self,
        event: ReviewThreadEventLike,
        *,
        handle: RepositoryHandle,
        policy: ApprovabilityPolicy | None = None,
    ) -> ApprovabilityThreadActionResult:
        """Handle ``pull_request_review_thread`` ``resolved`` / ``unresolved`` webhooks."""
        if event.action not in {"resolved", "unresolved"}:
            return ApprovabilityThreadActionResult(
                action="ignored_action",
                unresolved_threads=0,
            )

        key = _pr_key(handle.full_name, event.pr_number)
        async with self._acquire_pr_lock(key):
            if event.action == "unresolved":
                live_threads = await handle.list_pull_review_threads(event.pr_number)
                unresolved = sum(
                    1
                    for t in live_threads
                    if (not t.is_resolved) or t.node_id == event.thread_node_id
                )
                await self._update_snapshot_thread_count(key, max(1, unresolved))
                return ApprovabilityThreadActionResult(
                    action="recorded_unresolved",
                    unresolved_threads=max(1, unresolved),
                )

            pr = await handle.get_pull_request(event.pr_number)
            if pr.state != "open" or pr.merged:
                return ApprovabilityThreadActionResult(
                    action="skipped_closed_pr",
                    unresolved_threads=0,
                )

            live_threads = await handle.list_pull_review_threads(event.pr_number)
            unresolved = sum(
                1 for t in live_threads if not (t.is_resolved or t.node_id == event.thread_node_id)
            )
            if unresolved > 0:
                await self._update_snapshot_thread_count(key, unresolved)
                return ApprovabilityThreadActionResult(
                    action="threads_remaining",
                    unresolved_threads=unresolved,
                )

            async with self._state_lock:
                snapshot = self._state_store.load().snapshots.get(key)

            discovery = self._discover_policy(policy)
            effective_policy = (
                policy
                if policy is not None
                else resolve_effective_approvability_policy(
                    self._settings,
                    discovery.policy,
                )
            )

            same_sha_snapshot = (
                snapshot
                if (
                    snapshot is not None
                    and snapshot.head_sha == pr.head.sha
                    and snapshot.verdict != "skipped"
                )
                else None
            )
            fast_path_would_approve = bool(
                same_sha_snapshot is not None
                and same_sha_snapshot.eligible_once_threads_resolved
                and same_sha_snapshot.custom_guidelines_verified
            )

            if not fast_path_would_approve and not effective_policy.auto_rerun:
                await self._update_snapshot_thread_count(key, 0)
                return ApprovabilityThreadActionResult(
                    action="auto_rerun_disabled",
                    unresolved_threads=0,
                )

            if same_sha_snapshot is None and self._full_review_runner is not None:
                execution = await self._full_review_runner(pr, handle)
                return ApprovabilityThreadActionResult(
                    action="evaluated",
                    unresolved_threads=0,
                    execution=execution,
                )

            pr_payload = await _build_minimal_pr_payload(handle, pr)
            preserved_findings = (
                [sf.to_finding() for sf in same_sha_snapshot.unanchored_findings]
                if same_sha_snapshot is not None
                else []
            )
            preserved_confidence = (
                ConfidenceAssessment(
                    score=same_sha_snapshot.confidence_score,
                    max_score=same_sha_snapshot.confidence_max,
                    label=same_sha_snapshot.confidence_label or "Confidence",
                    merge_risk=same_sha_snapshot.confidence_risk,  # type: ignore[arg-type]
                    rationale="Restored from head SHA snapshot after thread resolution.",
                )
                if (
                    same_sha_snapshot is not None and same_sha_snapshot.confidence_score is not None
                )
                else None
            )

            preserved_blockers = (
                list(same_sha_snapshot.sticky_non_thread_blockers)
                if same_sha_snapshot is not None
                else [
                    "No verified review snapshot exists for the current head commit; "
                    "awaiting full review before automatic approval."
                ]
            )
            live_ci_passed: bool | None = None
            try:
                live_runs = await handle.client.list_check_runs_for_ref(
                    handle.owner,
                    handle.repo,
                    pr.head.sha,
                )
            except GitHubAPIError as exc:
                if exc.status_code != 403:
                    raise
            else:
                latest_by_name: dict[str, str | None] = {}
                for cr in live_runs:
                    if cr.name == CHECK_NAME_APPROVABILITY:
                        continue
                    latest_by_name[cr.name] = cr.conclusion
                if any(
                    conc in {"failure", "timed_out", "cancelled", "action_required"}
                    for conc in latest_by_name.values()
                ):
                    live_ci_passed = False

            execution = await self._evaluate_and_publish_locked(
                pr_payload,
                handle=handle,
                pr_number=pr.number,
                head_sha=pr.head.sha,
                policy=policy,
                findings=preserved_findings,
                unanchored_findings=preserved_findings,
                unresolved_threads=0,
                confidence=preserved_confidence,
                quality_results=(),
                check_run_suite=None,
                ci_checks_passed=live_ci_passed,
                manual_trigger=False,
                trigger="thread_resolved",
                extra_blockers=preserved_blockers,
            )
            return ApprovabilityThreadActionResult(
                action="evaluated",
                unresolved_threads=0,
                execution=execution,
            )

    async def _update_snapshot_thread_count(self, key: str, count: int) -> None:
        async with self._state_lock:
            current = self._state_store.load()
            snap = current.snapshots.get(key)
            if snap is None:
                return
            updated_snaps = dict(current.snapshots)
            updated_snaps[key] = replace(
                snap,
                unresolved_threads=count,
                updated_at=datetime.now(UTC).isoformat(),
            )
            self._state_store.save(
                ApprovabilityStateData(
                    snapshots=updated_snaps,
                    ledger=current.ledger,
                )
            )
