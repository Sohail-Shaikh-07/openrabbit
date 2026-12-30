"""Local structured memory for OpenRabbit PR reviews."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memory.backends import PullRequestMemoryBackend
from memory.fingerprints import fingerprint_finding
from memory.history import ConversationEvent, PullRequestHistory, format_history_context
from memory.models import (
    FindingComparison,
    FindingMemoryRecord,
    FindingStatus,
    LearningMemoryRecord,
    PullRequestMemoryHistory,
    ReviewMemoryWrite,
)
from memory.store import SQLitePullRequestMemory

if TYPE_CHECKING:
    from memory.reaction_learning import (
        NEGATIVE_REACTIONS,
        POSITIVE_REACTIONS,
        AdaptiveFeedbackStore,
        AdaptiveLearningConfig,
        FeedbackEventRecord,
        FeedbackIngestionOutcome,
        FeedbackPolarity,
        FeedbackSourceKind,
        PatternFeedbackStats,
        classify_reaction_content,
        classify_thread_reply_feedback,
        extract_rule_id_from_title,
        is_eligible_feedback_author,
        is_protected_security_target,
        normalize_finding_pattern,
        pattern_for_comment_meta,
        pattern_for_finding,
    )

_REACTION_LEARNING_EXPORTS = frozenset(
    {
        "NEGATIVE_REACTIONS",
        "POSITIVE_REACTIONS",
        "AdaptiveFeedbackStore",
        "AdaptiveLearningConfig",
        "FeedbackEventRecord",
        "FeedbackIngestionOutcome",
        "FeedbackPolarity",
        "FeedbackSourceKind",
        "PatternFeedbackStats",
        "classify_reaction_content",
        "classify_thread_reply_feedback",
        "extract_rule_id_from_title",
        "is_eligible_feedback_author",
        "is_protected_security_target",
        "normalize_finding_pattern",
        "pattern_for_comment_meta",
        "pattern_for_finding",
    }
)


def __getattr__(name: str) -> Any:
    if name in _REACTION_LEARNING_EXPORTS:
        from memory import reaction_learning

        return getattr(reaction_learning, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "NEGATIVE_REACTIONS",
    "POSITIVE_REACTIONS",
    "AdaptiveFeedbackStore",
    "AdaptiveLearningConfig",
    "ConversationEvent",
    "FeedbackEventRecord",
    "FeedbackIngestionOutcome",
    "FeedbackPolarity",
    "FeedbackSourceKind",
    "FindingComparison",
    "FindingMemoryRecord",
    "FindingStatus",
    "LearningMemoryRecord",
    "PatternFeedbackStats",
    "PullRequestHistory",
    "PullRequestMemoryBackend",
    "PullRequestMemoryHistory",
    "ReviewMemoryWrite",
    "SQLitePullRequestMemory",
    "classify_reaction_content",
    "classify_thread_reply_feedback",
    "extract_rule_id_from_title",
    "fingerprint_finding",
    "format_history_context",
    "is_eligible_feedback_author",
    "is_protected_security_target",
    "normalize_finding_pattern",
    "pattern_for_comment_meta",
    "pattern_for_finding",
]
