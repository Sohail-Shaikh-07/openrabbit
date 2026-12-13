"""Pull request eligibility filters, review caps, and severity comment gates (OP-191).

Evaluates repository- and author-resolved :class:`configs.schema.ReviewSettings`
against incoming pull request metadata and trigger sources with full Macroscope
parity:

- Cross-repository / fork PR gating (``review_cross_repo_prs``, failing closed
  when a fork ``head.repo`` was deleted).
- ``skip_authors`` (including ``[bot]`` accounts), overriding personal author
  settings and ``always_review_labels`` so only explicit manual ``@openrabbit``
  mentions or Check Run re-requests can execute.
- ``skip_dependabot``, ``review_draft_prs``, ``skip_labels``, and
  ``skip_target_branches``.
- ``max_automatic_reviews_per_pr`` cap, exempting ``manual_mention``,
  ``check_run_rerequest``, ``ready_for_review``, and ad-hoc
  ``always_review_label`` invocations.
- ``apply_repo_defaults_to_check_run_agent`` so Check Run Agents without their
  own author/label/target/draft frontmatter inherit repository filters while
  agents with explicit frontmatter filters keep their own scope.
- ``filter_by_min_comment_severity`` for ``min_comment_severity`` gating.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from configs.hierarchy import DEPENDABOT_LOGINS
from configs.schema import MinCommentSeverity, ReviewSettings
from review_controls.glob_paths import matches_any_branch_pattern

if TYPE_CHECKING:
    from review_controls.check_run_agents import CheckRunAgentDefinition

ReviewTriggerSource = Literal[
    "automatic",
    "manual_mention",
    "check_run_rerequest",
    "ready_for_review",
    "always_review_label",
]

SEVERITY_RANK: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


@dataclass(frozen=True)
class PREligibilityDecision:
    """Eligibility outcome for Correctness and Check Run Agents on one PR event."""

    correctness_eligible: bool
    correctness_reason: str
    check_run_agents_eligible: bool
    check_run_agents_reason: str
    allow_per_agent_filter_override: bool
    is_cross_repo: bool
    has_always_review_label: bool
    counts_toward_automatic_review_cap: bool

    @property
    def any_eligible(self) -> bool:
        return self.correctness_eligible or self.check_run_agents_eligible


def _extract_ref_repo_identity(ref: Any) -> tuple[int | None, str | None, bool]:
    repo_id = getattr(ref, "repo_id", None)
    repo_full = getattr(ref, "repo_full_name", None)
    repo_deleted = bool(getattr(ref, "repo_was_deleted", False))

    nested_repo = getattr(ref, "repo", None)
    if nested_repo is not None:
        if repo_id is None:
            raw_id = getattr(nested_repo, "id", None)
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                repo_id = raw_id
        if not repo_full:
            raw_full = getattr(nested_repo, "full_name", None)
            if isinstance(raw_full, str) and raw_full.strip():
                repo_full = raw_full.strip()

    cleaned_full = repo_full.strip() if isinstance(repo_full, str) and repo_full.strip() else None
    valid_id = repo_id if isinstance(repo_id, int) and not isinstance(repo_id, bool) else None
    return (valid_id, cleaned_full, repo_deleted)


def is_cross_repo_pull_request(pull_request: Any) -> bool:
    """Return ``True`` when ``pull_request`` originates from a fork or external repository.

    Fails closed (returns ``True``) when GitHub's payload explicitly includes
    ``head.repo = null`` (which occurs when the fork repository was deleted).
    """
    head = getattr(pull_request, "head", None)
    base = getattr(pull_request, "base", None)
    if head is None or base is None:
        return False

    head_id, head_full, head_deleted = _extract_ref_repo_identity(head)
    base_id, base_full, _ = _extract_ref_repo_identity(base)
    base_has_repo = base_id is not None or base_full is not None
    head_has_repo = head_id is not None or head_full is not None

    if head_id is not None and base_id is not None and head_id != base_id:
        return True
    if head_full is not None and base_full is not None:
        return head_full.casefold() != base_full.casefold()

    # Deleted fork repository: `base.repo` is populated while `head.repo` is `None`.
    if base_has_repo and (head_deleted or not head_has_repo):
        return True
    if head_full is not None and not base_has_repo:
        base_label = str(getattr(base, "label", "") or "").strip()
        if "/" in head_full and ":" in base_label:
            return head_full.split("/", 1)[0].casefold() != base_label.split(":", 1)[0].casefold()

    head_label = str(getattr(head, "label", "") or "").strip()
    base_label = str(getattr(base, "label", "") or "").strip()
    if ":" in head_label and ":" in base_label:
        head_owner = head_label.split(":", 1)[0].strip().casefold()
        base_owner = base_label.split(":", 1)[0].strip().casefold()
        if head_owner and base_owner:
            return head_owner != base_owner

    return False


def _extract_pr_labels(pull_request: Any) -> set[str]:
    raw_labels = getattr(pull_request, "labels", None) or []
    result: set[str] = set()
    for item in raw_labels:
        name = str(getattr(item, "name", item) or "").strip().casefold()
        if name:
            result.add(name)
    return result


def evaluate_pr_review_eligibility(
    pull_request: Any,
    settings: ReviewSettings,
    *,
    trigger: ReviewTriggerSource = "automatic",
    automatic_reviews_completed: int = 0,
    has_check_run_agent_files: bool = False,
    allow_manual_cross_repo: bool = False,
    allow_closed_manual: bool = True,
) -> PREligibilityDecision:
    """Evaluate whether Correctness and Check Run Agents should run for ``pull_request``."""
    if automatic_reviews_completed < 0:
        raise ValueError("automatic_reviews_completed must be non-negative")
    is_manual = trigger in {"manual_mention", "check_run_rerequest"}
    is_cross_repo = is_cross_repo_pull_request(pull_request)
    pr_labels = _extract_pr_labels(pull_request)
    always_labels = {lbl.strip().casefold() for lbl in settings.always_review_labels if lbl.strip()}
    has_always_label = trigger == "always_review_label" or bool(pr_labels & always_labels)

    state = str(getattr(pull_request, "state", "open") or "open").strip().lower()
    merged = bool(getattr(pull_request, "merged", False))
    if (state != "open" or merged) and not (allow_closed_manual and trigger == "manual_mention"):
        return PREligibilityDecision(
            correctness_eligible=False,
            correctness_reason="pull_request_not_open",
            check_run_agents_eligible=False,
            check_run_agents_reason="pull_request_not_open",
            allow_per_agent_filter_override=False,
            is_cross_repo=is_cross_repo,
            has_always_review_label=has_always_label,
            counts_toward_automatic_review_cap=False,
        )

    # 1. Cross-repo / fork PR gate: fail closed unless `review_cross_repo_prs` (or explicit override).
    if (
        is_cross_repo
        and not settings.review_cross_repo_prs
        and not (allow_manual_cross_repo and is_manual)
    ):
        return PREligibilityDecision(
            correctness_eligible=False,
            correctness_reason="cross_repo_pr_disabled",
            check_run_agents_eligible=False,
            check_run_agents_reason="cross_repo_pr_disabled",
            allow_per_agent_filter_override=False,
            is_cross_repo=True,
            has_always_review_label=has_always_label,
            counts_toward_automatic_review_cap=False,
        )

    author_login = (
        str(getattr(getattr(pull_request, "user", None), "login", "") or "").strip().casefold()
    )
    skip_authors = {item.strip().casefold() for item in settings.skip_authors if item.strip()}
    is_skipped_author = bool(author_login and author_login in skip_authors)
    is_skipped_dependabot = bool(
        author_login and settings.skip_dependabot and author_login in DEPENDABOT_LOGINS
    )
    skip_labels = {lbl.strip().casefold() for lbl in settings.skip_labels if lbl.strip()}
    has_skip_label = bool(pr_labels & skip_labels)
    base_branch = str(getattr(getattr(pull_request, "base", None), "ref", "") or "").strip()
    is_skipped_branch = bool(
        base_branch
        and settings.skip_target_branches
        and matches_any_branch_pattern(base_branch, settings.skip_target_branches)
    )
    is_draft = bool(getattr(pull_request, "draft", False))

    # `always_review_labels` acts as an ad-hoc trigger UNLESS overridden by `skip_authors`.
    effective_always_review = has_always_label and not is_skipped_author

    def _evaluate_feature(
        *,
        invocation: str,
        is_cra: bool,
    ) -> tuple[bool, str]:
        if invocation == "off":
            return (False, "check_run_agents_disabled" if is_cra else "correctness_disabled")
        if is_cra and invocation == "automatic_with_files" and not has_check_run_agent_files:
            return (False, "no_check_run_agent_files")

        if is_skipped_author and not is_manual:
            return (False, "skipped_by_author")

        if invocation == "manual" and not (is_manual or effective_always_review):
            return (False, "manual_invocation_only")

        if has_skip_label and not (is_manual or trigger == "always_review_label"):
            return (False, "skipped_by_label")

        if is_skipped_dependabot and not (is_manual or effective_always_review):
            return (False, "skipped_dependabot")

        if is_skipped_branch and not (is_manual or trigger == "always_review_label"):
            return (False, "skipped_by_target_branch")

        if (
            is_draft
            and not settings.review_draft_prs
            and not (is_manual or effective_always_review)
        ):
            return (False, "draft_pull_request")

        # Max Automatic Reviews cap: `manual_mention`, `check_run_rerequest`,
        # `ready_for_review`, and ad-hoc `always_review_label` triggers are exempt.
        is_cap_exempt = trigger in {
            "manual_mention",
            "check_run_rerequest",
            "ready_for_review",
            "always_review_label",
        }
        if (
            not is_cap_exempt
            and settings.max_automatic_reviews_per_pr is not None
            and automatic_reviews_completed >= settings.max_automatic_reviews_per_pr
        ):
            return (False, "max_automatic_reviews_reached")

        return (True, "eligible")

    corr_ok, corr_reason = _evaluate_feature(
        invocation=settings.correctness_invocation,
        is_cra=False,
    )
    cra_ok, cra_reason = _evaluate_feature(
        invocation=settings.check_run_agents_invocation,
        is_cra=True,
    )

    # Individual Check Run Agents with their own author/label/target/draft frontmatter
    # can override repo-level author/label/target/draft filters when the CRA suite itself
    # isn't hard-disabled by `off`, `no_check_run_agent_files`, `manual_invocation_only`,
    # `max_automatic_reviews_reached`, `cross_repo_pr_disabled`, or `pull_request_not_open`.
    per_agent_overridable_reasons = {
        "eligible",
        "skipped_by_author",
        "skipped_by_label",
        "skipped_dependabot",
        "skipped_by_target_branch",
        "draft_pull_request",
    }
    allow_per_agent_override = cra_reason in per_agent_overridable_reasons
    counts_toward_cap = (corr_ok or cra_ok) and trigger == "automatic"

    return PREligibilityDecision(
        correctness_eligible=corr_ok,
        correctness_reason=corr_reason,
        check_run_agents_eligible=cra_ok,
        check_run_agents_reason=cra_reason,
        allow_per_agent_filter_override=allow_per_agent_override,
        is_cross_repo=is_cross_repo,
        has_always_review_label=has_always_label,
        counts_toward_automatic_review_cap=counts_toward_cap,
    )


def apply_repo_defaults_to_check_run_agent(
    definition: CheckRunAgentDefinition,
    settings: ReviewSettings,
) -> CheckRunAgentDefinition:
    """Fill unset author/label/branch/draft filters on ``definition`` from ``settings``.

    Follows Macroscope's inheritance rule: repository ``skip_authors``,
    ``skip_dependabot``, ``skip_labels``, ``always_review_labels``,
    ``skip_target_branches``, and ``review_draft_prs`` apply only to Check Run
    Agents that did NOT define their own corresponding filter in frontmatter.
    """
    has_own_author_filter = bool(definition.skip_authors)
    if has_own_author_filter:
        effective_skip_authors = definition.skip_authors
    else:
        combined_authors = list(settings.skip_authors)
        if settings.skip_dependabot:
            for dep_login in sorted(DEPENDABOT_LOGINS):
                if dep_login not in {item.casefold() for item in combined_authors}:
                    combined_authors.append(dep_login)
        effective_skip_authors = tuple(combined_authors)

    has_own_label_filter = bool(definition.skip_labels or definition.always_review_labels)
    effective_skip_labels = (
        definition.skip_labels if has_own_label_filter else tuple(settings.skip_labels)
    )
    effective_always_labels = (
        definition.always_review_labels
        if has_own_label_filter
        else tuple(settings.always_review_labels)
    )

    has_own_target_filter = bool(definition.target_branches or definition.skip_target_branches)
    effective_skip_targets = (
        definition.skip_target_branches
        if has_own_target_filter
        else tuple(settings.skip_target_branches)
    )

    effective_review_drafts = (
        definition.review_drafts
        if definition.review_drafts is not None
        else settings.review_draft_prs
    )

    return replace(
        definition,
        skip_authors=effective_skip_authors,
        skip_labels=effective_skip_labels,
        always_review_labels=effective_always_labels,
        skip_target_branches=effective_skip_targets,
        review_drafts=effective_review_drafts,
    )


def _extract_severity_name(item: Any) -> str:
    target = getattr(item, "finding", item)
    severity = getattr(target, "severity", None)
    name = getattr(severity, "name", severity)
    return str(name or "").strip().lower()


def filter_by_min_comment_severity[T](
    items: Sequence[T],
    min_severity: MinCommentSeverity,
) -> list[T]:
    """Return items whose severity is at or above ``min_severity`` (``'off'`` keeps all)."""
    if min_severity == "off":
        return list(items)
    threshold = SEVERITY_RANK[min_severity]
    return [
        item for item in items if SEVERITY_RANK.get(_extract_severity_name(item), 0) >= threshold
    ]


__all__ = [
    "SEVERITY_RANK",
    "PREligibilityDecision",
    "ReviewTriggerSource",
    "apply_repo_defaults_to_check_run_agent",
    "evaluate_pr_review_eligibility",
    "filter_by_min_comment_severity",
    "is_cross_repo_pull_request",
]
