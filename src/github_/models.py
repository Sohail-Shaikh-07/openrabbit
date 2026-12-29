"""Typed models for the subset of the GitHub REST API OpenRabbit uses.

The shapes here are intentionally narrower than what the API returns. We only
parse the fields downstream code reads. Extra fields are ignored so a GitHub
schema addition does not break the client.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    model_validator,
)

PullRequestState = Literal["open", "closed", "all"]
ReviewEvent = Literal["APPROVE", "REQUEST_CHANGES", "COMMENT"]
FileStatus = Literal["added", "modified", "removed", "renamed", "copied", "changed", "unchanged"]
CheckRunStatus = Literal["queued", "in_progress", "completed"]
CheckRunConclusion = Literal[
    "action_required",
    "cancelled",
    "failure",
    "neutral",
    "success",
    "skipped",
    "stale",
    "timed_out",
]
CheckAnnotationLevel = Literal["notice", "warning", "failure"]
CommitStatusState = Literal["error", "failure", "pending", "success"]
PullRequestMergeMethod = Literal["merge", "squash", "rebase"]


class _APIObject(BaseModel):
    """Base model that ignores extra fields and forbids assignment of unknown ones."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class User(_APIObject):
    """A GitHub user, narrowed to login and id."""

    login: str
    id: int


class Team(_APIObject):
    """A GitHub organization team summary on ``PullRequest.requested_teams``."""

    slug: str
    name: str | None = None
    id: int | None = None


class Repository(_APIObject):
    """A GitHub repository, narrowed to identifying fields."""

    id: int
    name: str
    full_name: str
    default_branch: str
    private: bool


class RepositoryFileContent(_APIObject):
    """Repository content metadata and encoded bytes returned by GitHub."""

    model_config = ConfigDict(
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    type: str
    encoding: str | None = None
    content: str | None = None
    size: int


class RepositoryDirectoryEntry(_APIObject):
    """One entry returned by ``GET /repos/{owner}/{repo}/contents/{dir}``."""

    type: str
    name: str
    path: str
    size: int = 0
    sha: str | None = None


class BranchCommit(_APIObject):
    """The commit at the tip of a branch."""

    sha: str


class Branch(_APIObject):
    """A repository branch."""

    name: str
    commit: BranchCommit
    protected: bool = False


class PullRequestRef(_APIObject):
    """The ``head`` or ``base`` ref on a pull request.

    Repository provenance (``repo.id``, ``repo.full_name``, and deleted-fork
    ``repo: null`` markers) is captured in transient private attributes so
    cross-repo/fork checks work reliably without serializing private fork
    metadata into ``model_dump()`` or persisted webhook state.
    """

    ref: str
    sha: str
    label: str
    _repo_id: int | None = PrivateAttr(default=None)
    _repo_full_name: str | None = PrivateAttr(default=None)
    _repo_explicitly_null: bool = PrivateAttr(default=False)

    @model_validator(mode="wrap")
    @classmethod
    def _capture_transient_repo_metadata(
        cls,
        value: Any,
        handler: ModelWrapValidatorHandler[Self],
    ) -> Self:
        if isinstance(value, cls):
            return value
        has_repo_key = isinstance(value, Mapping) and "repo" in value
        raw_repo = value.get("repo") if isinstance(value, Mapping) else None
        instance = handler(value)
        instance._set_transient_repo_metadata(raw_repo, has_repo_key=has_repo_key)
        return instance

    def _set_transient_repo_metadata(self, raw_repo: Any, *, has_repo_key: bool) -> None:
        if raw_repo is None:
            self._repo_explicitly_null = has_repo_key
            return
        raw_id = (
            raw_repo.get("id") if isinstance(raw_repo, Mapping) else getattr(raw_repo, "id", None)
        )
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            self._repo_id = raw_id
        raw_full = (
            raw_repo.get("full_name")
            if isinstance(raw_repo, Mapping)
            else getattr(raw_repo, "full_name", None)
        )
        if isinstance(raw_full, str) and raw_full.strip():
            self._repo_full_name = raw_full.strip()

    @property
    def repo_id(self) -> int | None:
        return self._repo_id

    @property
    def repo_full_name(self) -> str | None:
        return self._repo_full_name

    @property
    def repo_was_deleted(self) -> bool:
        return self._repo_explicitly_null


class Label(_APIObject):
    name: str


class Issue(_APIObject):
    """GitHub issue metadata used as compact PR context."""

    number: int
    title: str
    state: Literal["open", "closed"]
    body: str | None = None
    labels: list[Label] = Field(default_factory=list)
    html_url: str


class PullRequestSummary(_APIObject):
    """Trimmed pull request representation used by polling and listing."""

    number: int
    title: str
    state: Literal["open", "closed"]
    draft: bool = False
    user: User
    head: PullRequestRef
    base: PullRequestRef
    created_at: datetime
    updated_at: datetime
    merged_at: datetime | None = None
    html_url: str | None = None
    labels: list[Label] = Field(default_factory=list)
    requested_reviewers: list[User] = Field(default_factory=list)
    requested_teams: list[Team] = Field(default_factory=list)


class PullRequest(PullRequestSummary):
    """Full pull request representation with body and merge info."""

    body: str | None = None
    merged: bool = False
    mergeable: bool | None = None
    mergeable_state: str | None = None


class PullRequestFile(_APIObject):
    """A file changed in a pull request."""

    sha: str | None = None
    filename: str
    status: FileStatus
    additions: int
    deletions: int
    changes: int
    patch: str | None = None
    previous_filename: str | None = None


class CommitAuthor(_APIObject):
    """Authoring metadata on a commit."""

    name: str | None = None
    email: str | None = None
    date: datetime | None = None


class CommitInfo(_APIObject):
    """The nested ``commit`` object on a pull request commit."""

    message: str
    author: CommitAuthor | None = None
    committer: CommitAuthor | None = None


class PullRequestCommit(_APIObject):
    """A commit on a pull request or repository branch."""

    sha: str
    commit: CommitInfo
    author: User | None = None


class ReviewComment(_APIObject):
    """One inline comment posted as part of a review."""

    path: str
    body: str
    line: int | None = None
    side: Literal["LEFT", "RIGHT"] | None = None
    start_line: int | None = None
    start_side: Literal["LEFT", "RIGHT"] | None = None


class Review(_APIObject):
    """Result of posting a review."""

    id: int
    body: str | None = None
    state: str
    html_url: str
    submitted_at: datetime | None = None


class PullRequestReview(_APIObject):
    """A review already present on a pull request."""

    id: int
    user: User
    body: str | None = None
    state: str
    commit_id: str | None = None
    html_url: str
    submitted_at: datetime | None = None


class PullRequestReviewComment(_APIObject):
    """An inline review comment already present on a pull request."""

    id: int
    user: User
    body: str
    path: str
    line: int | None = None
    start_line: int | None = None
    original_line: int | None = None
    in_reply_to_id: int | None = None
    commit_id: str | None = None
    html_url: str
    created_at: datetime
    updated_at: datetime


class ReviewThreadCommentSummary(_APIObject):
    """Compact comment summary returned inside a GraphQL PR review thread."""

    id: int
    author_login: str
    body: str = ""


class PullRequestReviewThread(_APIObject):
    """Resolution status and metadata for one GitHub PR review thread."""

    node_id: str
    is_resolved: bool
    is_outdated: bool = False
    path: str | None = None
    line: int | None = None
    comments: list[ReviewThreadCommentSummary] = Field(default_factory=list)


class IssueComment(_APIObject):
    """A top-level issue/PR conversation comment."""

    id: int
    user: User
    body: str
    html_url: str
    created_at: datetime
    updated_at: datetime


ReactionContent = Literal["+1", "-1", "laugh", "confused", "heart", "hooray", "rocket", "eyes"]


class CommentReaction(_APIObject):
    """One GitHub emoji reaction on a PR review comment or issue comment (OP-202)."""

    id: int
    user: User | None = None
    content: str
    created_at: datetime | None = None


class CheckRunAnnotation(_APIObject):
    """Inline file annotation attached to a GitHub Check Run output."""

    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    annotation_level: CheckAnnotationLevel
    message: str
    title: str | None = None
    raw_details: str | None = None
    start_column: int | None = Field(default=None, ge=1)
    end_column: int | None = Field(default=None, ge=1)


class CheckRunOutput(_APIObject):
    """Summary, details text, and inline annotations for a GitHub Check Run."""

    title: str
    summary: str
    text: str | None = None
    annotations: list[CheckRunAnnotation] = Field(default_factory=list)
    annotations_count: int | None = None


class CheckRunAction(_APIObject):
    """Interactive action button displayed in the GitHub Checks tab."""

    label: str = Field(max_length=20)
    description: str = Field(max_length=40)
    identifier: str = Field(max_length=20)


class CheckRun(_APIObject):
    """Representation of a GitHub Check Run returned by the REST API."""

    id: int
    name: str
    head_sha: str
    status: CheckRunStatus
    conclusion: CheckRunConclusion | None = None
    html_url: str | None = None
    details_url: str | None = None
    external_id: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    output: CheckRunOutput | None = None


class CommitStatusItem(_APIObject):
    """One status context entry inside GitHub's combined commit status response."""

    context: str
    state: CommitStatusState
    description: str | None = None
    target_url: str | None = None
    id: int | None = None


class CombinedCommitStatus(_APIObject):
    """Combined legacy commit status returned by ``GET /repos/{o}/{r}/commits/{ref}/status``."""

    state: CommitStatusState
    sha: str
    total_count: int = 0
    statuses: list[CommitStatusItem] = Field(default_factory=list)


class PullRequestMergeResult(_APIObject):
    """Outcome payload returned by ``PUT /repos/{o}/{r}/pulls/{number}/merge``."""

    merged: bool
    sha: str | None = None
    message: str = ""
