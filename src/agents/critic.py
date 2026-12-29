"""Self-Reflection Critic verifier and 0-5 PR Confidence Scorer.

Implements two high-signal verification passes between parallel specialist
agent execution and downstream ranking/publishing:

1. **Self-Reflection Critic** (inspired by Qodo Merge self-reflection and
   Macroscope multi-pass verification): filters empty or speculative low-signal
   findings, suppresses patterns explicitly excluded by repository learnings,
   deduplicates cross-agent overlapping findings under the domain-authoritative
   category while boosting corroborated confidence, and optionally runs a
   compact LLM batch verification pass when an :class:`~agents.llm.LLMClient`
   is attached.
2. **PR Confidence Score (0-5)** (inspired by Greptile confidence scores and
   CodeRabbit merge-risk ratings): produces a context-aware ``0/5`` to ``5/5``
   merge readiness score and ``minimal``-to-``critical`` risk level weighted by
   finding severities, sensitive path blast radius, and local quality-gate
   failures.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from agents.llm import LLMClient
from agents.models import AgentResult, Finding, ReviewState, Severity
from agents.prompting import format_changed_line_evidence, format_prompt_diff

if TYPE_CHECKING:
    from memory.reaction_learning import AdaptiveFeedbackStore

logger = logging.getLogger(__name__)

MergeRisk = Literal["minimal", "low", "medium", "high", "critical"]

_SPECULATIVE_CONFIDENCE_CEILING = 0.75
_DETERMINISTIC_RULE_TAG_RE = re.compile(r"\[(?:SEC|SCA|IAC|HLTH)\d{3}\]")
_NON_SUPPRESSIBLE_SECURITY_TAG_RE = re.compile(
    r"\[(?:SEC\d{3}|SCA001|IAC001|IAC002|IAC007|IAC009)\]",
    re.IGNORECASE,
)

_CATEGORY_AUTHORITY: dict[str, int] = {
    "security": 6,
    "bug": 5,
    "architecture": 4,
    "performance": 3,
    "tests": 2,
    "style": 1,
}

_SPECULATIVE_PHRASES: tuple[str, ...] = (
    "might possibly",
    "could potentially",
    "consider maybe",
    "just in case",
    "optional nit",
    "minor nitpick",
    "purely stylistic",
    "personal preference",
)

_SENSITIVE_PATH_MARKERS: tuple[str, ...] = (
    "auth",
    "security",
    "crypto",
    "secret",
    "token",
    "webhook",
    "payment",
    "billing",
    "admin",
    "permission",
    "rbac",
    "migration",
    "alembic",
    "terraform",
    ".github/workflows",
)

_SUPPRESSION_PREFIXES: tuple[str, ...] = (
    "do not flag ",
    "don't flag ",
    "ignore ",
    "suppress ",
    "skip flagging ",
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "for",
        "from",
        "in",
        "into",
        "is",
        "missing",
        "of",
        "on",
        "or",
        "potential",
        "possible",
        "risk",
        "the",
        "to",
        "unsafe",
        "vulnerability",
        "with",
    }
)

_CRITIC_PROMPT_TEMPLATE = """You are OpenRabbit's senior self-reflection critic.
Verify each candidate code review finding against the changed-line evidence and diff excerpt.

Rules:
- Keep findings (keep: true) only when concrete evidence in the diff supports the defect or risk.
- Reject findings (keep: false) that invent unseen code, misread the diff, or offer vague stylistic advice.
- Adjust confidence in [0.0, 1.0] to reflect how directly the diff proves the issue.

{changed_line_evidence}

Diff excerpt:
{diff}

Candidate findings JSON:
{candidates_json}

Reply with ONLY valid JSON in this exact shape:
{{"verdicts": [{{"id": 0, "keep": true, "confidence": 0.9, "reason": "short justification"}}]}}
"""


@dataclass(frozen=True)
class CriticRejectedFinding:
    """One finding dropped during self-reflection verification."""

    finding: Finding
    agent: str
    reason: str


@dataclass(frozen=True)
class CriticReport:
    """Structured output of :class:`SelfReflectionCritic`."""

    verified_findings: list[Finding]
    rejected_findings: list[CriticRejectedFinding]
    corroborated_count: int = 0
    model_critic_used: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "verified_count": len(self.verified_findings),
            "rejected_count": len(self.rejected_findings),
            "corroborated_count": self.corroborated_count,
            "model_critic_used": self.model_critic_used,
            "rejected_reasons": _count_reasons(self.rejected_findings),
        }


@dataclass(frozen=True)
class ConfidenceAssessment:
    """Greptile- and CodeRabbit-style PR merge confidence and risk rating."""

    score: int
    max_score: int
    merge_risk: MergeRisk
    label: str
    rationale: str
    sensitive_paths_touched: tuple[str, ...] = ()
    failed_quality_gates: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "max_score": self.max_score,
            "display": f"{self.score}/{self.max_score}",
            "merge_risk": self.merge_risk,
            "label": self.label,
            "rationale": self.rationale,
            "sensitive_paths_touched": list(self.sensitive_paths_touched),
            "failed_quality_gates": list(self.failed_quality_gates),
        }


class SelfReflectionCritic:
    """Hybrid deterministic + optional LLM critic for multi-agent findings."""

    def __init__(
        self,
        *,
        llm_client: LLMClient | None = None,
        feedback_store: AdaptiveFeedbackStore | None = None,
        repo: str | None = None,
    ) -> None:
        self._llm_client = llm_client
        self._feedback_store = feedback_store
        self._repo = repo

    async def verify(self, state: ReviewState) -> CriticReport:
        """Verify ``agent_results`` in *state* and return a :class:`CriticReport`."""
        agent_results: list[AgentResult] = list(state.get("agent_results") or [])
        suppression_phrases = _extract_suppression_phrases(state.get("pr_history"))
        resolved_repo = self._repo or _resolve_repo_from_state(state)

        stage1_candidates: list[tuple[str, Finding]] = []
        rejected: list[CriticRejectedFinding] = []

        for agent_result in agent_results:
            for finding in agent_result.findings:
                drop_reason = _deterministic_drop_reason(finding, suppression_phrases)
                if drop_reason is not None:
                    rejected.append(
                        CriticRejectedFinding(
                            finding=finding,
                            agent=agent_result.agent,
                            reason=drop_reason,
                        )
                    )
                    continue
                if self._feedback_store is not None and resolved_repo:
                    calibrated, fb_drop = self._feedback_store.calibrate_finding(
                        resolved_repo,
                        finding,
                    )
                    if calibrated is None:
                        rejected.append(
                            CriticRejectedFinding(
                                finding=finding,
                                agent=agent_result.agent,
                                reason=fb_drop or "suppressed_by_adaptive_feedback",
                            )
                        )
                        continue
                    finding = calibrated
                stage1_candidates.append((agent_result.agent, finding))

        verified, corroborated_count, duplicates = _corroborate_and_deduplicate(stage1_candidates)
        rejected.extend(duplicates)

        model_used = False
        if self._llm_client is not None and verified:
            verified, model_rejected, model_used = await self._run_model_critique(
                state,
                verified,
            )
            rejected.extend(model_rejected)

        return CriticReport(
            verified_findings=verified,
            rejected_findings=rejected,
            corroborated_count=corroborated_count,
            model_critic_used=model_used,
        )

    async def _run_model_critique(
        self,
        state: ReviewState,
        candidates: list[Finding],
    ) -> tuple[list[Finding], list[CriticRejectedFinding], bool]:
        assert self._llm_client is not None
        payload_items = [
            {
                "id": idx,
                "severity": item.severity.name,
                "category": item.category,
                "file": item.file,
                "line": item.line,
                "confidence": item.confidence,
                "title": item.title,
                "reason": item.reason,
            }
            for idx, item in enumerate(candidates)
        ]
        prompt = _CRITIC_PROMPT_TEMPLATE.format(
            changed_line_evidence=format_changed_line_evidence(state.get("pr_payload")),
            diff=format_prompt_diff(state.get("pr_payload"))[:6000],
            candidates_json=json.dumps(payload_items, indent=2),
        )
        try:
            raw = await self._llm_client.generate(prompt)
            verdicts = _parse_critic_verdicts(raw)
        except Exception:
            logger.warning("Model self-reflection critic failed; retaining deterministic findings")
            return candidates, [], False

        if verdicts is None:
            return candidates, [], False

        kept: list[Finding] = []
        rejected: list[CriticRejectedFinding] = []
        for idx, finding in enumerate(candidates):
            verdict = verdicts.get(idx)
            if verdict is None:
                kept.append(finding)
                continue
            if not verdict["keep"]:
                if _DETERMINISTIC_RULE_TAG_RE.search(finding.title) is not None:
                    kept.append(finding)
                    continue
                rejected.append(
                    CriticRejectedFinding(
                        finding=finding,
                        agent="model_critic",
                        reason="model_critic_rejected",
                    )
                )
                continue
            adjusted = verdict.get("confidence")
            if isinstance(adjusted, float):
                kept.append(replace(finding, confidence=adjusted))
            else:
                kept.append(finding)
        return kept, rejected, True


def compute_confidence_assessment(
    findings: Iterable[Finding],
    *,
    pr_payload: Any = None,
    quality_results: Iterable[Any] | None = None,
) -> ConfidenceAssessment:
    """Compute a 0-5 PR merge confidence score and merge-risk classification."""
    finding_list = list(findings)
    sensitive_paths = _detect_sensitive_paths(pr_payload, finding_list)
    failed_gates = _detect_failed_quality_gates(quality_results)

    counts = {level: 0 for level in Severity}
    sensitive_high_or_above = 0
    sensitive_medium = 0
    for finding in finding_list:
        counts[finding.severity] += 1
        if _is_sensitive_path(finding.file):
            if finding.severity >= Severity.high:
                sensitive_high_or_above += 1
            elif finding.severity is Severity.medium:
                sensitive_medium += 1

    if counts[Severity.critical] >= 2 or (
        counts[Severity.critical] >= 1 and sensitive_high_or_above >= 1
    ):
        score = 0
    elif counts[Severity.critical] >= 1 or counts[Severity.high] >= 3:
        score = 1
    elif counts[Severity.high] >= 1 or counts[Severity.medium] >= 4 or sensitive_medium >= 2:
        score = 2
    elif counts[Severity.medium] >= 1 or counts[Severity.low] >= 4:
        score = 3
    elif counts[Severity.low] >= 1:
        score = 4
    else:
        score = 5

    if failed_gates and score > 3:
        score = 3
    if sensitive_paths and finding_list and score == 4 and counts[Severity.low] >= 2:
        score = 3

    merge_risk, label = _score_metadata(score)
    rationale = _build_rationale(
        score=score,
        counts=counts,
        sensitive_paths=sensitive_paths,
        failed_gates=failed_gates,
    )
    return ConfidenceAssessment(
        score=score,
        max_score=5,
        merge_risk=merge_risk,
        label=label,
        rationale=rationale,
        sensitive_paths_touched=sensitive_paths,
        failed_quality_gates=failed_gates,
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_non_suppressible_security_finding(finding: Finding) -> bool:
    if _NON_SUPPRESSIBLE_SECURITY_TAG_RE.search(finding.title) is not None:
        return True
    return finding.category.strip().lower() == "security" and finding.severity is Severity.critical


def _resolve_repo_from_state(state: ReviewState) -> str | None:
    pr_history = state.get("pr_history")
    repo_val = getattr(pr_history, "repo", None)
    if isinstance(repo_val, str) and repo_val.strip():
        return repo_val.strip()
    pr_payload = state.get("pr_payload")
    pr_repo = getattr(pr_payload, "repository", None) or getattr(pr_payload, "repo", None)
    if isinstance(pr_repo, str) and pr_repo.strip():
        return pr_repo.strip()
    return None


def _deterministic_drop_reason(
    finding: Finding,
    suppression_phrases: tuple[str, ...],
) -> str | None:
    title = finding.title.strip()
    reason = finding.reason.strip()
    if not title or not reason or finding.confidence <= 0.0:
        return "empty_evidence"

    combined = f"{title} {reason} {finding.suggestion}".lower()
    if not _is_non_suppressible_security_finding(finding) and any(
        phrase in combined for phrase in suppression_phrases
    ):
        return "suppressed_by_learning"

    if finding.confidence < _SPECULATIVE_CONFIDENCE_CEILING and any(
        marker in combined for marker in _SPECULATIVE_PHRASES
    ):
        return "speculative_low_confidence"

    return None


def _extract_suppression_phrases(pr_history: Any) -> tuple[str, ...]:
    if pr_history is None:
        return ()
    learnings = getattr(pr_history, "learnings", None)
    if not isinstance(learnings, Iterable):
        return ()

    phrases: list[str] = []
    for item in learnings:
        raw = str(getattr(item, "instruction", item) or "").strip().lower()
        for prefix in _SUPPRESSION_PREFIXES:
            if raw.startswith(prefix):
                target = raw[len(prefix) :].strip(" .:;!?'\"")
                if len(target) >= 4:
                    phrases.append(target)
                break
    return tuple(dict.fromkeys(phrases))


def _corroborate_and_deduplicate(
    candidates: list[tuple[str, Finding]],
) -> tuple[list[Finding], int, list[CriticRejectedFinding]]:
    clusters: list[list[tuple[str, Finding]]] = []
    for agent_name, finding in candidates:
        matched_cluster: list[tuple[str, Finding]] | None = None
        for cluster in clusters:
            if any(_same_underlying_issue(existing, finding) for _, existing in cluster):
                matched_cluster = cluster
                break
        if matched_cluster is None:
            clusters.append([(agent_name, finding)])
        else:
            matched_cluster.append((agent_name, finding))

    verified: list[Finding] = []
    rejected: list[CriticRejectedFinding] = []
    corroborated_count = 0

    for cluster in clusters:
        best_index = max(
            range(len(cluster)),
            key=lambda idx: _authority_key(cluster[idx][1]),
        )
        best_agent, best_finding = cluster[best_index]
        distinct_agents = {agent_name for agent_name, _ in cluster}
        if len(distinct_agents) >= 2:
            corroborated_count += 1
            boost = 0.05 * (len(distinct_agents) - 1)
            best_finding = replace(
                best_finding,
                confidence=min(1.0, round(best_finding.confidence + boost, 4)),
            )
        verified.append(best_finding)
        for idx, (agent_name, item) in enumerate(cluster):
            if idx == best_index:
                continue
            rejected.append(
                CriticRejectedFinding(
                    finding=item,
                    agent=agent_name,
                    reason=(
                        "corroborated_duplicate"
                        if agent_name != best_agent
                        else "same_agent_duplicate"
                    ),
                )
            )
    return verified, corroborated_count, rejected


def _authority_key(finding: Finding) -> tuple[int, int, float]:
    return (
        int(finding.severity),
        _CATEGORY_AUTHORITY.get(finding.category.lower(), 0),
        finding.confidence,
    )


def _same_underlying_issue(a: Finding, b: Finding) -> bool:
    if _normalise_path(a.file) != _normalise_path(b.file):
        return False
    a_rule = _DETERMINISTIC_RULE_TAG_RE.search(a.title)
    b_rule = _DETERMINISTIC_RULE_TAG_RE.search(b.title)
    if a_rule is not None and b_rule is not None:
        return a.line == b.line and a_rule.group(0) == b_rule.group(0) and a.reason == b.reason
    if a.title.strip().lower() == b.title.strip().lower() and abs(a.line - b.line) <= 2:
        return True
    if a.line != b.line:
        return False
    a_tokens = _significant_tokens(a.title)
    b_tokens = _significant_tokens(b.title)
    if len(a_tokens) >= 2 and len(b_tokens) >= 2:
        overlap = len(a_tokens & b_tokens) / min(len(a_tokens), len(b_tokens))
        if overlap >= 0.6:
            return True
    a_kind = _semantic_kind(a)
    b_kind = _semantic_kind(b)
    if a_kind and a_kind == b_kind:
        a_all = _significant_tokens(f"{a.title} {a.reason}")
        b_all = _significant_tokens(f"{b.title} {b.reason}")
        return bool(a_all & b_all)
    return False


def _semantic_kind(finding: Finding) -> str:
    text = f"{finding.category} {finding.title} {finding.reason}".lower()
    if "sql" in text or "injection" in text or "raw query" in text:
        return "sql_injection"
    if any(k in text for k in ("secret", "credential", "api key", "private key")):
        return "secret_exposure"
    if any(k in text for k in ("null", "none", "nil")) and any(
        k in text for k in ("dereference", "attribute", "guard", "optional")
    ):
        return "null_dereference"
    if any(k in text for k in ("authorization", "permission", "privilege", "rbac")):
        return "authorization"
    if "n+1" in text or "loop query" in text:
        return "n_plus_one"
    if "race condition" in text or "data race" in text:
        return "race_condition"
    return ""


def _significant_tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9_]+", text.lower())
    return {w for w in words if len(w) >= 3 and w not in _STOPWORDS}


def _normalise_path(path: str) -> str:
    return path.strip().replace("\\", "/").lstrip("/")


def _parse_critic_verdicts(raw: str) -> dict[int, dict[str, Any]] | None:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    verdicts_raw = parsed.get("verdicts")
    if not isinstance(verdicts_raw, list):
        return None

    verdicts: dict[int, dict[str, Any]] = {}
    for entry in verdicts_raw:
        if not isinstance(entry, dict):
            continue
        item_id = entry.get("id")
        keep = entry.get("keep")
        if not isinstance(item_id, int) or isinstance(item_id, bool) or not isinstance(keep, bool):
            continue
        confidence_raw = entry.get("confidence")
        confidence: float | None = None
        if isinstance(confidence_raw, (int, float)) and not isinstance(confidence_raw, bool):
            bounded = float(confidence_raw)
            if 0.0 <= bounded <= 1.0:
                confidence = round(bounded, 4)
        verdicts[item_id] = {
            "keep": keep,
            "confidence": confidence,
            "reason": str(entry.get("reason") or ""),
        }
    return verdicts


def _detect_sensitive_paths(pr_payload: Any, findings: list[Finding]) -> tuple[str, ...]:
    paths: list[str] = []
    files = getattr(pr_payload, "files", None)
    if isinstance(files, list):
        for item in files:
            path = _normalise_path(str(getattr(item, "path", "") or ""))
            if path and _is_sensitive_path(path):
                paths.append(path)
    for finding in findings:
        path = _normalise_path(finding.file)
        if path and _is_sensitive_path(path):
            paths.append(path)
    return tuple(dict.fromkeys(paths))


def _is_sensitive_path(path: str) -> bool:
    lowered = _normalise_path(path).lower()
    return any(marker in lowered for marker in _SENSITIVE_PATH_MARKERS)


def _detect_failed_quality_gates(quality_results: Iterable[Any] | None) -> tuple[str, ...]:
    if quality_results is None:
        return ()
    failed: list[str] = []
    for item in quality_results:
        status_raw = getattr(item, "status", None)
        status_value = str(getattr(status_raw, "value", status_raw) or "").lower()
        if status_value in {"failed", "timed_out", "error"}:
            tool = str(getattr(item, "tool", "") or "unknown")
            failed.append(tool)
    return tuple(dict.fromkeys(failed))


def _score_metadata(score: int) -> tuple[MergeRisk, str]:
    mapping: dict[int, tuple[MergeRisk, str]] = {
        5: ("minimal", "Production-ready; safe to merge"),
        4: ("low", "Minor polish needed"),
        3: ("medium", "Address review feedback before merge"),
        2: ("high", "Significant defects found; rework required"),
        1: ("critical", "Critical defects found; block merge"),
        0: ("critical", "Severe security or correctness risk; do not merge"),
    }
    return mapping.get(score, ("high", "Review required"))


def _build_rationale(
    *,
    score: int,
    counts: dict[Severity, int],
    sensitive_paths: tuple[str, ...],
    failed_gates: tuple[str, ...],
) -> str:
    parts: list[str] = []
    total = sum(counts.values())
    if total == 0:
        parts.append("No actionable review findings.")
    else:
        breakdown = ", ".join(
            f"{counts[level]} {level.name}"
            for level in (Severity.critical, Severity.high, Severity.medium, Severity.low)
            if counts[level] > 0
        )
        parts.append(f"Verified findings: {breakdown}.")
    if sensitive_paths:
        parts.append(f"Touches {len(sensitive_paths)} security- or infra-sensitive path(s).")
    if failed_gates:
        parts.append(f"Failing quality gate(s): {', '.join(failed_gates)}.")
    if score == 5 and not failed_gates:
        parts.append("Safe for merge.")
    return " ".join(parts)


def _count_reasons(items: list[CriticRejectedFinding]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item.reason] = counts.get(item.reason, 0) + 1
    return counts


__all__ = [
    "ConfidenceAssessment",
    "CriticRejectedFinding",
    "CriticReport",
    "MergeRisk",
    "SelfReflectionCritic",
    "compute_confidence_assessment",
]
