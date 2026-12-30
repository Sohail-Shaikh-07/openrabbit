"""Greptile-style Emoji Reaction and Thread-Reply Adaptive Learning Loop (OP-202).

Captures developer feedback on OpenRabbit inline PR review comments from two
signals:

1. **GitHub Emoji Reactions**:
   - Positive (``+1``): ``"+1"``, ``"heart"``, ``"hooray"``, ``"rocket"``
   - Negative (``-1``): ``"-1"``, ``"confused"``
2. **Inline Review Thread Replies**:
   - Dismissal / false-positive replies (e.g. ``"false positive"``, ``"not a bug"``,
     ``"intended behavior"``, ``"not helpful"``) -> ``-1``
   - Helpful / confirmed-fix replies (e.g. ``"good catch"``, ``"helpful"``,
     ``"spot on"``, ``"fixed in ..."``) -> ``+1``

Uses Laplace-smoothed approval ratios to calibrate per-pattern and per-category
finding confidence scores, and automatically promotes non-critical patterns that
accumulate repeated negative feedback into repository suppressions
(``Do not flag <pattern>``) inside :class:`~memory.store.SQLitePullRequestMemory`.

Security Guardrails:
* Bot accounts (``*[bot]`` and configured OpenRabbit bot logins) cannot vote.
* Each human author has at most one active reaction vote and one reply vote per
  review comment (flipping ``+1`` -> ``-1`` updates the vote in place; removing
  a reaction on GitHub clears it during ``sync_comment_reactions``).
* Critical deterministic security rules (``SEC*``, ``SCA001``, ``IAC001``,
  ``IAC002``, ``IAC007``, ``IAC009``) and ``critical`` security findings can
  never be auto-suppressed or down-weighted below baseline confidence.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from agents.models import Finding
from memory.models import LearningMemoryRecord

if TYPE_CHECKING:
    from github_.inline_comments import OpenRabbitCommentMeta
    from github_.models import CommentReaction, PullRequestReviewComment
    from memory.store import SQLitePullRequestMemory

FeedbackPolarity = Literal[1, -1]
FeedbackSourceKind = Literal["reaction", "thread_reply"]

DEFAULT_FEEDBACK_BOT_LOGINS: frozenset[str] = frozenset(
    {
        "openrabbit",
        "openrabbit[bot]",
        "openrabbit-ai",
        "openrabbit-ai[bot]",
        "openrabbit-code-reviewer",
        "openrabbit-code-reviewer[bot]",
    }
)

POSITIVE_REACTIONS: frozenset[str] = frozenset({"+1", "heart", "hooray", "rocket"})
NEGATIVE_REACTIONS: frozenset[str] = frozenset({"-1", "confused"})

_RULE_TAG_RE = re.compile(r"\[((?:SEC|SCA|IAC|HLTH)\d{3})\]", re.IGNORECASE)
_PROTECTED_SECURITY_RULE_RE = re.compile(
    r"^(?:SEC\d{3}|SCA001|IAC001|IAC002|IAC007|IAC009)$",
    re.IGNORECASE,
)
_BACKTICK_SPAN_RE = re.compile(r"`[^`]{1,120}`")
_NON_WORD_RE = re.compile(r"[^a-z0-9_/\s-]+")

_NEGATED_FALSE_POSITIVE_RE = re.compile(
    r"\b(?:not|isn['\u2019]?t|wasn['\u2019]?t|never)\s+(?:a\s+)?false\s+positive\b",
    re.IGNORECASE,
)
_NEGATED_POSITIVE_RE = re.compile(
    r"\b(?:not|isn['\u2019]?t|wasn['\u2019]?t|hardly|never)\s+"
    r"(?:helpful|useful|accurate|correct|valid|relevant|a\s+good\s+catch)\b",
    re.IGNORECASE,
)
_NEGATIVE_REPLY_RE = re.compile(
    r"\b(?:"
    r"false\s+positive"
    r"|not\s+a\s+(?:bug|vulnerability|leak|secret|problem|defect)"
    r"|not\s+an\s+issue"
    r"|intended\s+behavio(?:u)?r"
    r"|working\s+as\s+(?:intended|designed|expected)"
    r"|by\s+design"
    r"|won['\u2019]?t\s+fix"
    r"|wontfix"
    r"|hallucinat(?:ion|ed|ing)"
    r"|noisy\s+(?:comment|finding|warning)"
    r"|incorrect\s+(?:finding|comment|warning)"
    r"|irrelevant\s+(?:finding|comment)"
    r")\b",
    re.IGNORECASE,
)
_POSITIVE_REPLY_RE = re.compile(
    r"\b(?:"
    r"(?:good|great|nice|awesome|solid)\s+(?:catch|find|point|callout)"
    r"|very\s+helpful"
    r"|super\s+helpful"
    r"|this\s+is\s+helpful"
    r"|thanks[,!]?\s+(?:fixed|addressed|updated|good\s+catch)"
    r"|fixed\s+in\s+[0-9a-f]{7,40}"
    r"|addressed\s+in\s+[0-9a-f]{7,40}"
    r"|spot\s+on"
    r"|valid\s+(?:issue|bug|catch|finding)"
    r")\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AdaptiveLearningConfig:
    """Tuning parameters for adaptive confidence calibration and auto-suppression."""

    prior_alpha: float = 2.0
    prior_beta: float = 2.0
    min_multiplier: float = 0.65
    max_multiplier: float = 1.25
    pattern_weight: float = 0.70
    category_weight: float = 0.30
    min_calibrated_confidence: float = 0.55
    auto_suppress_min_downvotes: int = 3
    auto_suppress_min_net_negative: int = 2

    def __post_init__(self) -> None:
        if self.prior_alpha <= 0 or self.prior_beta <= 0:
            raise ValueError("prior_alpha and prior_beta must be > 0")
        if not (0.1 <= self.min_multiplier <= 1.0 <= self.max_multiplier <= 2.0):
            raise ValueError("multiplier bounds must bracket 1.0 within [0.1, 2.0]")
        if self.auto_suppress_min_downvotes < 1 or self.auto_suppress_min_net_negative < 1:
            raise ValueError("auto-suppression thresholds must be >= 1")


@dataclass(frozen=True)
class FeedbackEventRecord:
    """One persisted reaction or thread-reply feedback signal."""

    id: int
    repo: str
    pr_number: int
    comment_id: int
    author: str
    source_kind: FeedbackSourceKind
    signal: str
    polarity: FeedbackPolarity
    category: str
    severity: str
    rule_id: str | None
    pattern_key: str
    suppression_phrase: str
    protected_security: bool
    created_at: datetime


@dataclass(frozen=True)
class PatternFeedbackStats:
    """Aggregated feedback statistics and confidence multiplier for a pattern or category."""

    key: str
    category: str
    rule_id: str | None
    upvotes: int
    downvotes: int
    distinct_downvoters: int
    approval_ratio: float
    confidence_multiplier: float
    auto_suppressed: bool
    protected_security: bool

    @property
    def net_score(self) -> int:
        return self.upvotes - self.downvotes

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "category": self.category,
            "rule_id": self.rule_id,
            "upvotes": self.upvotes,
            "downvotes": self.downvotes,
            "distinct_downvoters": self.distinct_downvoters,
            "net_score": self.net_score,
            "approval_ratio": round(self.approval_ratio, 4),
            "confidence_multiplier": round(self.confidence_multiplier, 4),
            "auto_suppressed": self.auto_suppressed,
            "protected_security": self.protected_security,
        }


@dataclass(frozen=True)
class FeedbackIngestionOutcome:
    """Result of recording or syncing reaction / reply feedback."""

    recorded_events: tuple[FeedbackEventRecord, ...]
    pattern_stats: PatternFeedbackStats | None = None
    promoted_learning: LearningMemoryRecord | None = None


# ---------------------------------------------------------------------------
# Classification & Pattern Normalization Helpers
# ---------------------------------------------------------------------------


def is_eligible_feedback_author(
    login: str | None,
    *,
    user_type: str | None = None,
    bot_logins: Collection[str] = DEFAULT_FEEDBACK_BOT_LOGINS,
) -> bool:
    """Return ``True`` when ``login`` represents a human GitHub account."""
    if not login:
        return False
    cleaned = login.strip().lower()
    if not cleaned or cleaned.endswith("[bot]"):
        return False
    if user_type and user_type.strip().lower() == "bot":
        return False
    normalized_bots = {b.strip().lower() for b in bot_logins}
    return cleaned not in normalized_bots


def classify_reaction_content(content: str) -> FeedbackPolarity | None:
    """Map a GitHub reaction ``content`` string onto ``+1``, ``-1``, or ``None``."""
    cleaned = content.strip().lower()
    if cleaned in POSITIVE_REACTIONS:
        return 1
    if cleaned in NEGATIVE_REACTIONS:
        return -1
    return None


def classify_thread_reply_feedback(body: str) -> FeedbackPolarity | None:
    """Classify an inline PR review thread reply as positive (``+1``), negative (``-1``), or neutral."""
    from github_.inline_replies import strip_non_trigger_content

    sanitized = strip_non_trigger_content(body).strip()
    if not sanitized:
        return None
    # Explicit commands (`/openrabbit ...`) are operational commands, not sentiment votes
    if sanitized.lower().startswith("/openrabbit"):
        return None

    has_negated_fp = _NEGATED_FALSE_POSITIVE_RE.search(sanitized) is not None
    scrubbed_for_neg = _NEGATED_FALSE_POSITIVE_RE.sub(" ", sanitized)

    is_negative = (
        _NEGATED_POSITIVE_RE.search(scrubbed_for_neg) is not None
        or _NEGATIVE_REPLY_RE.search(scrubbed_for_neg) is not None
    )
    is_positive = has_negated_fp or (
        _NEGATED_POSITIVE_RE.search(sanitized) is None
        and _POSITIVE_REPLY_RE.search(sanitized) is not None
    )

    if is_negative and not is_positive:
        return -1
    if is_positive and not is_negative:
        return 1
    return None


def extract_rule_id_from_title(title: str) -> str | None:
    match = _RULE_TAG_RE.search(title)
    return match.group(1).upper() if match is not None else None


def is_protected_security_target(
    *,
    category: str,
    severity: str,
    rule_id: str | None,
) -> bool:
    """Return ``True`` when a rule or finding is protected against auto-suppression."""
    if rule_id is not None and _PROTECTED_SECURITY_RULE_RE.match(rule_id) is not None:
        return True
    return category.strip().lower() == "security" and severity.strip().lower() == "critical"


def normalize_finding_pattern(
    *,
    title: str,
    category: str,
) -> tuple[str, str, str | None]:
    """Derive ``(pattern_key, suppression_phrase, rule_id)`` from a finding or comment title."""
    rule_id = extract_rule_id_from_title(title)
    clean_cat = category.strip().lower() or "general"
    if rule_id is not None:
        return f"rule:{rule_id}", f"[{rule_id.lower()}]", rule_id

    without_backticks = _BACKTICK_SPAN_RE.sub(" ", title.lower())
    without_punct = _NON_WORD_RE.sub(" ", without_backticks)
    normalized_title = " ".join(without_punct.split())[:120]
    if not normalized_title:
        normalized_title = clean_cat
    return f"title:{clean_cat}:{normalized_title}", normalized_title, None


def pattern_for_finding(finding: Finding) -> tuple[str, str, str | None, bool]:
    """Return ``(pattern_key, suppression_phrase, rule_id, protected_security)`` for *finding*."""
    p_key, phrase, rule_id = normalize_finding_pattern(
        title=finding.title,
        category=finding.category,
    )
    protected = is_protected_security_target(
        category=finding.category,
        severity=finding.severity.name,
        rule_id=rule_id,
    )
    return p_key, phrase, rule_id, protected


def pattern_for_comment_meta(meta: OpenRabbitCommentMeta) -> tuple[str, str, str | None, bool]:
    """Return ``(pattern_key, suppression_phrase, rule_id, protected_security)`` for *meta*."""
    p_key, phrase, rule_id = normalize_finding_pattern(
        title=meta.title,
        category=meta.category,
    )
    protected = is_protected_security_target(
        category=meta.category,
        severity=meta.severity,
        rule_id=rule_id,
    )
    return p_key, phrase, rule_id, protected


def _compute_laplace_multiplier(
    upvotes: int,
    downvotes: int,
    config: AdaptiveLearningConfig,
) -> tuple[float, float]:
    approval = (upvotes + config.prior_alpha) / (
        upvotes + downvotes + config.prior_alpha + config.prior_beta
    )
    span = config.max_multiplier - config.min_multiplier
    # Map approval in [0, 1] linearly onto [min_multiplier, max_multiplier] centered near 1.0 at 0.5
    if approval >= 0.5:
        multiplier = 1.0 + (approval - 0.5) * 2.0 * (config.max_multiplier - 1.0)
    else:
        multiplier = 1.0 - (0.5 - approval) * 2.0 * (1.0 - config.min_multiplier)
    _ = span
    bounded = min(config.max_multiplier, max(config.min_multiplier, multiplier))
    return approval, bounded


# ---------------------------------------------------------------------------
# SQLite-backed Adaptive Feedback Store
# ---------------------------------------------------------------------------


class AdaptiveFeedbackStore:
    """Persist PR reaction and thread-reply feedback and calibrate review findings."""

    def __init__(
        self,
        path: Path,
        *,
        config: AdaptiveLearningConfig | None = None,
        bot_logins: Collection[str] = DEFAULT_FEEDBACK_BOT_LOGINS,
    ) -> None:
        self.path = path
        self.config = config or AdaptiveLearningConfig()
        self._bot_logins = frozenset(b.strip().lower() for b in bot_logins)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialise()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as con:
            con.row_factory = sqlite3.Row
            try:
                yield con
                con.commit()
            except Exception:
                con.rollback()
                raise

    def _initialise(self) -> None:
        with self._connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS feedback_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    comment_id INTEGER NOT NULL,
                    author TEXT NOT NULL,
                    source_kind TEXT NOT NULL,
                    signal TEXT NOT NULL,
                    polarity INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    rule_id TEXT,
                    pattern_key TEXT NOT NULL,
                    suppression_phrase TEXT NOT NULL,
                    protected_security INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(repo, comment_id, author, source_kind)
                );

                CREATE INDEX IF NOT EXISTS idx_feedback_repo_pattern
                    ON feedback_events(repo, pattern_key);

                CREATE INDEX IF NOT EXISTS idx_feedback_repo_category
                    ON feedback_events(repo, category);
                """)

    def record_reaction(
        self,
        *,
        repo: str,
        pr_number: int,
        comment_id: int,
        comment_meta: OpenRabbitCommentMeta,
        author_login: str,
        content: str,
        user_type: str | None = None,
        created_at: datetime | None = None,
        memory: SQLitePullRequestMemory | None = None,
        source_url: str = "",
    ) -> FeedbackIngestionOutcome:
        """Record or update one author's emoji reaction on an OpenRabbit review comment."""
        if not is_eligible_feedback_author(
            author_login,
            user_type=user_type,
            bot_logins=self._bot_logins,
        ):
            return FeedbackIngestionOutcome(recorded_events=())
        polarity = classify_reaction_content(content)
        if polarity is None:
            return FeedbackIngestionOutcome(recorded_events=())

        event = self._upsert_event(
            repo=repo,
            pr_number=pr_number,
            comment_id=comment_id,
            author=author_login.strip().lower(),
            source_kind="reaction",
            signal=content.strip().lower(),
            polarity=polarity,
            meta=comment_meta,
            created_at=created_at or datetime.now(UTC),
        )
        stats = self.get_pattern_stats(repo, event.pattern_key)
        promoted = self._maybe_promote_suppression(
            repo=repo,
            pr_number=pr_number,
            comment_id=comment_id,
            author=event.author,
            suppression_phrase=event.suppression_phrase,
            stats=stats,
            memory=memory,
            source_url=source_url,
        )
        return FeedbackIngestionOutcome(
            recorded_events=(event,),
            pattern_stats=stats,
            promoted_learning=promoted,
        )

    def sync_comment_reactions(
        self,
        *,
        repo: str,
        pr_number: int,
        comment: PullRequestReviewComment,
        reactions: Sequence[CommentReaction],
        memory: SQLitePullRequestMemory | None = None,
    ) -> FeedbackIngestionOutcome:
        """Reconcile stored reaction votes for *comment* with GitHub's current reactions."""
        from github_.inline_comments import extract_openrabbit_comment_meta

        meta = extract_openrabbit_comment_meta(comment.body)
        if meta is None:
            return FeedbackIngestionOutcome(recorded_events=())

        # Aggregate net directional reaction per human user on this comment
        net_by_author: dict[str, tuple[int, str, datetime]] = {}
        for reaction in reactions:
            user = reaction.user
            login = user.login if user is not None else None
            if not is_eligible_feedback_author(login, bot_logins=self._bot_logins):
                continue
            pol = classify_reaction_content(reaction.content)
            if pol is None:
                continue
            assert login is not None
            norm_author = login.strip().lower()
            ts = reaction.created_at or datetime.now(UTC)
            prev_sum, _, prev_ts = net_by_author.get(norm_author, (0, "", ts))
            net_by_author[norm_author] = (
                prev_sum + pol,
                reaction.content.strip().lower(),
                max(prev_ts, ts),
            )

        active_authors = {author for author, (net, _, _) in net_by_author.items() if net != 0}
        with self._connect() as con:
            existing_rows = con.execute(
                """
                SELECT author FROM feedback_events
                WHERE repo = ? AND comment_id = ? AND source_kind = 'reaction'
                """,
                (repo, comment.id),
            ).fetchall()
            for row in existing_rows:
                old_author = str(row["author"])
                if old_author not in active_authors:
                    con.execute(
                        """
                        DELETE FROM feedback_events
                        WHERE repo = ? AND comment_id = ? AND author = ? AND source_kind = 'reaction'
                        """,
                        (repo, comment.id, old_author),
                    )

        recorded: list[FeedbackEventRecord] = []
        for author in sorted(active_authors):
            net_val, last_sig, last_ts = net_by_author[author]
            pol_val: FeedbackPolarity = 1 if net_val > 0 else -1
            recorded.append(
                self._upsert_event(
                    repo=repo,
                    pr_number=pr_number,
                    comment_id=comment.id,
                    author=author,
                    source_kind="reaction",
                    signal=last_sig,
                    polarity=pol_val,
                    meta=meta,
                    created_at=last_ts,
                )
            )

        p_key, phrase, _, _ = pattern_for_comment_meta(meta)
        stats = self.get_pattern_stats(repo, p_key)
        promoted: LearningMemoryRecord | None = None
        if recorded and stats is not None:
            neg_authors = [ev.author for ev in recorded if ev.polarity == -1]
            if neg_authors:
                promoted = self._maybe_promote_suppression(
                    repo=repo,
                    pr_number=pr_number,
                    comment_id=comment.id,
                    author=neg_authors[0],
                    suppression_phrase=phrase,
                    stats=stats,
                    memory=memory,
                    source_url=comment.html_url,
                )
        return FeedbackIngestionOutcome(
            recorded_events=tuple(recorded),
            pattern_stats=stats,
            promoted_learning=promoted,
        )

    def record_thread_reply(
        self,
        *,
        repo: str,
        pr_number: int,
        root_comment_id: int,
        root_meta: OpenRabbitCommentMeta,
        author_login: str,
        reply_body: str,
        user_type: str | None = None,
        created_at: datetime | None = None,
        memory: SQLitePullRequestMemory | None = None,
        source_url: str = "",
    ) -> FeedbackIngestionOutcome:
        """Classify and record adaptive feedback from a developer reply in a review thread."""
        if not is_eligible_feedback_author(
            author_login,
            user_type=user_type,
            bot_logins=self._bot_logins,
        ):
            return FeedbackIngestionOutcome(recorded_events=())
        polarity = classify_thread_reply_feedback(reply_body)
        if polarity is None:
            return FeedbackIngestionOutcome(recorded_events=())

        signal_label = "helpful_reply" if polarity == 1 else "dismissal_reply"
        event = self._upsert_event(
            repo=repo,
            pr_number=pr_number,
            comment_id=root_comment_id,
            author=author_login.strip().lower(),
            source_kind="thread_reply",
            signal=signal_label,
            polarity=polarity,
            meta=root_meta,
            created_at=created_at or datetime.now(UTC),
        )
        stats = self.get_pattern_stats(repo, event.pattern_key)
        promoted = self._maybe_promote_suppression(
            repo=repo,
            pr_number=pr_number,
            comment_id=root_comment_id,
            author=event.author,
            suppression_phrase=event.suppression_phrase,
            stats=stats,
            memory=memory,
            source_url=source_url,
        )
        return FeedbackIngestionOutcome(
            recorded_events=(event,),
            pattern_stats=stats,
            promoted_learning=promoted,
        )

    def get_pattern_stats(self, repo: str, pattern_key: str) -> PatternFeedbackStats | None:
        """Return aggregated feedback and Laplace multiplier for one ``pattern_key``."""
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT author, polarity, category, rule_id, protected_security
                FROM feedback_events
                WHERE repo = ? AND pattern_key = ?
                """,
                (repo, pattern_key),
            ).fetchall()
        if not rows:
            return None

        upvotes = sum(1 for r in rows if int(r["polarity"]) > 0)
        downvotes = sum(1 for r in rows if int(r["polarity"]) < 0)
        distinct_downvoters = len({str(r["author"]) for r in rows if int(r["polarity"]) < 0})
        category = str(rows[0]["category"])
        raw_rule = rows[0]["rule_id"]
        rule_id = str(raw_rule) if isinstance(raw_rule, str) and raw_rule else None
        protected = any(bool(r["protected_security"]) for r in rows)

        approval, raw_mult = _compute_laplace_multiplier(upvotes, downvotes, self.config)
        multiplier = max(1.0, raw_mult) if protected else raw_mult
        auto_suppressed = (
            not protected
            and distinct_downvoters >= self.config.auto_suppress_min_downvotes
            and (downvotes - upvotes) >= self.config.auto_suppress_min_net_negative
        )
        return PatternFeedbackStats(
            key=pattern_key,
            category=category,
            rule_id=rule_id,
            upvotes=upvotes,
            downvotes=downvotes,
            distinct_downvoters=distinct_downvoters,
            approval_ratio=approval,
            confidence_multiplier=multiplier,
            auto_suppressed=auto_suppressed,
            protected_security=protected,
        )

    def list_pattern_stats(self, repo: str) -> list[PatternFeedbackStats]:
        """Return feedback statistics across all recorded patterns in ``repo``."""
        with self._connect() as con:
            keys = [
                str(r["pattern_key"])
                for r in con.execute(
                    "SELECT DISTINCT pattern_key FROM feedback_events WHERE repo = ? ORDER BY pattern_key",
                    (repo,),
                ).fetchall()
            ]
        out: list[PatternFeedbackStats] = []
        for k in keys:
            st = self.get_pattern_stats(repo, k)
            if st is not None:
                out.append(st)
        return out

    def get_category_multiplier(self, repo: str, category: str) -> float:
        """Return Laplace-smoothed confidence multiplier across a finding category."""
        clean_cat = category.strip().lower()
        with self._connect() as con:
            rows = con.execute(
                """
                SELECT polarity FROM feedback_events
                WHERE repo = ? AND category = ?
                """,
                (repo, clean_cat),
            ).fetchall()
        if not rows:
            return 1.0
        upvotes = sum(1 for r in rows if int(r["polarity"]) > 0)
        downvotes = sum(1 for r in rows if int(r["polarity"]) < 0)
        _, mult = _compute_laplace_multiplier(upvotes, downvotes, self.config)
        return mult

    def calibrate_finding(
        self,
        repo: str,
        finding: Finding,
    ) -> tuple[Finding | None, str | None]:
        """Adjust *finding* confidence from historical feedback or suppress noisy patterns.

        Returns ``(calibrated_finding, None)`` when retained, or ``(None, drop_reason)``
        when auto-suppressed or calibrated below ``min_calibrated_confidence``.
        """
        p_key, _, _, protected = pattern_for_finding(finding)
        p_stats = self.get_pattern_stats(repo, p_key)
        cat_mult = self.get_category_multiplier(repo, finding.category)

        if p_stats is None and cat_mult == 1.0:
            return finding, None

        if p_stats is not None and p_stats.auto_suppressed and not protected:
            return None, "suppressed_by_adaptive_feedback"

        p_mult = p_stats.confidence_multiplier if p_stats is not None else 1.0
        blended = self.config.pattern_weight * p_mult + self.config.category_weight * cat_mult
        blended = min(self.config.max_multiplier, max(self.config.min_multiplier, blended))
        if protected:
            blended = max(1.0, blended)

        new_conf = min(1.0, max(0.0, round(finding.confidence * blended, 4)))
        if not protected and new_conf < self.config.min_calibrated_confidence:
            return None, "below_adaptive_confidence_threshold"

        if new_conf == finding.confidence:
            return finding, None
        return replace(finding, confidence=new_conf), None

    def calibrate_findings(
        self,
        repo: str,
        findings: Iterable[Finding],
    ) -> tuple[list[Finding], list[tuple[Finding, str]]]:
        """Batch-calibrate *findings* and return ``(kept_findings, dropped_with_reason)``."""
        kept: list[Finding] = []
        dropped: list[tuple[Finding, str]] = []
        for item in findings:
            calibrated, reason = self.calibrate_finding(repo, item)
            if calibrated is None:
                dropped.append((item, reason or "suppressed_by_adaptive_feedback"))
            else:
                kept.append(calibrated)
        return kept, dropped

    def _upsert_event(
        self,
        *,
        repo: str,
        pr_number: int,
        comment_id: int,
        author: str,
        source_kind: FeedbackSourceKind,
        signal: str,
        polarity: FeedbackPolarity,
        meta: OpenRabbitCommentMeta,
        created_at: datetime,
    ) -> FeedbackEventRecord:
        p_key, phrase, rule_id, protected = pattern_for_comment_meta(meta)
        iso_ts = created_at.astimezone(UTC).isoformat()
        clean_cat = meta.category.strip().lower() or "general"
        clean_sev = meta.severity.strip().lower() or "medium"

        with self._connect() as con:
            con.execute(
                """
                INSERT INTO feedback_events (
                    repo, pr_number, comment_id, author, source_kind, signal,
                    polarity, category, severity, rule_id, pattern_key,
                    suppression_phrase, protected_security, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, comment_id, author, source_kind) DO UPDATE SET
                    pr_number = excluded.pr_number,
                    signal = excluded.signal,
                    polarity = excluded.polarity,
                    category = excluded.category,
                    severity = excluded.severity,
                    rule_id = excluded.rule_id,
                    pattern_key = excluded.pattern_key,
                    suppression_phrase = excluded.suppression_phrase,
                    protected_security = excluded.protected_security,
                    created_at = excluded.created_at
                """,
                (
                    repo,
                    pr_number,
                    comment_id,
                    author,
                    source_kind,
                    signal,
                    int(polarity),
                    clean_cat,
                    clean_sev,
                    rule_id,
                    p_key,
                    phrase,
                    int(protected),
                    iso_ts,
                ),
            )
            row = con.execute(
                """
                SELECT id FROM feedback_events
                WHERE repo = ? AND comment_id = ? AND author = ? AND source_kind = ?
                """,
                (repo, comment_id, author, source_kind),
            ).fetchone()
            row_id = int(row["id"]) if row is not None else 0

        return FeedbackEventRecord(
            id=row_id,
            repo=repo,
            pr_number=pr_number,
            comment_id=comment_id,
            author=author,
            source_kind=source_kind,
            signal=signal,
            polarity=polarity,
            category=clean_cat,
            severity=clean_sev,
            rule_id=rule_id,
            pattern_key=p_key,
            suppression_phrase=phrase,
            protected_security=protected,
            created_at=created_at.astimezone(UTC),
        )

    def _maybe_promote_suppression(
        self,
        *,
        repo: str,
        pr_number: int,
        comment_id: int,
        author: str,
        suppression_phrase: str,
        stats: PatternFeedbackStats | None,
        memory: SQLitePullRequestMemory | None,
        source_url: str,
    ) -> LearningMemoryRecord | None:
        if memory is None or stats is None or not stats.auto_suppressed or stats.protected_security:
            return None
        clean_phrase = " ".join(suppression_phrase.split()).strip(" .:;!?'\"")
        if len(clean_phrase) < 4:
            return None
        instruction = f"Do not flag {clean_phrase}"
        existing = memory.list_learnings(repo, active_only=True, limit=100)
        if any(rec.instruction.strip().lower() == instruction.lower() for rec in existing):
            return None
        return memory.add_learning(
            repo=repo,
            instruction=instruction,
            scope="repository",
            source_pr_number=pr_number,
            source_comment_id=comment_id,
            source_url=source_url,
            author=author,
        )


__all__ = [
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
]
