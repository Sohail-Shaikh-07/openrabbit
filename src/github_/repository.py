"""High-level handle for a single GitHub repository.

The :class:`RepositoryHandle` bundles ``owner`` and ``repo`` with a
:class:`GitHubClient` so callers do not have to thread those names through
every API method. Polling, PR parsing, and the review publisher all build on
this handle.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from github_.client import GitHubClient
from github_.models import (
    Branch,
    CheckRun,
    CheckRunAnnotation,
    CombinedCommitStatus,
    Issue,
    IssueComment,
    Label,
    PullRequest,
    PullRequestCommit,
    PullRequestFile,
    PullRequestMergeMethod,
    PullRequestMergeResult,
    PullRequestReview,
    PullRequestReviewComment,
    PullRequestReviewThread,
    PullRequestState,
    PullRequestSummary,
    Repository,
    RepositoryDirectoryEntry,
    Review,
    ReviewComment,
    ReviewEvent,
)


@dataclass(frozen=True)
class RepositoryHandle:
    """A typed handle to one repository plus the client used to reach it."""

    owner: str
    repo: str
    client: GitHubClient

    @classmethod
    def from_full_name(cls, full_name: str, client: GitHubClient) -> RepositoryHandle:
        """Parse ``owner/repo`` and build a handle.

        Raises:
            ValueError: If ``full_name`` is not in ``owner/repo`` form.
        """
        if full_name.count("/") != 1 or not all(part.strip() for part in full_name.split("/")):
            raise ValueError(f"expected 'owner/repo', got {full_name!r}")
        owner, repo = full_name.split("/")
        return cls(owner=owner, repo=repo, client=client)

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"

    async def get(self) -> Repository:
        return await self.client.get_repository(self.owner, self.repo)

    async def get_file_text(self, path: str, ref: str, *, max_bytes: int) -> str:
        return await self.client.get_file_text(
            self.owner,
            self.repo,
            path,
            ref,
            max_bytes=max_bytes,
        )

    async def list_directory_contents(
        self,
        path: str,
        *,
        ref: str | None = None,
    ) -> list[RepositoryDirectoryEntry]:
        return await self.client.list_directory_contents(
            self.owner,
            self.repo,
            path,
            ref=ref,
        )

    async def list_branches(self) -> list[Branch]:
        return await self.client.list_branches(self.owner, self.repo)

    async def list_labels(self) -> list[Label]:
        return await self.client.list_labels(self.owner, self.repo)

    async def add_issue_labels(self, number: int, labels: list[str]) -> list[Label]:
        return await self.client.add_issue_labels(self.owner, self.repo, number, labels)

    async def list_pull_requests(
        self,
        *,
        state: PullRequestState = "open",
        max_items: int | None = None,
    ) -> list[PullRequestSummary]:
        return await self.client.list_pull_requests(
            self.owner,
            self.repo,
            state=state,
            max_items=max_items,
        )

    async def get_pull_request(self, number: int) -> PullRequest:
        return await self.client.get_pull_request(self.owner, self.repo, number)

    async def create_pull_request(
        self,
        *,
        title: str,
        head: str,
        base: str,
        body: str = "",
        draft: bool = False,
    ) -> PullRequest:
        return await self.client.create_pull_request(
            self.owner,
            self.repo,
            title=title,
            head=head,
            base=base,
            body=body,
            draft=draft,
        )

    async def merge_pull_request(
        self,
        number: int,
        *,
        commit_title: str | None = None,
        commit_message: str | None = None,
        sha: str | None = None,
        merge_method: PullRequestMergeMethod = "squash",
    ) -> PullRequestMergeResult:
        return await self.client.merge_pull_request(
            self.owner,
            self.repo,
            number,
            commit_title=commit_title,
            commit_message=commit_message,
            sha=sha,
            merge_method=merge_method,
        )

    async def get_collaborator_permission(self, username: str) -> str:
        return await self.client.get_collaborator_permission(self.owner, self.repo, username)

    async def get_combined_commit_status(self, ref: str) -> CombinedCommitStatus:
        return await self.client.get_combined_commit_status(self.owner, self.repo, ref)

    async def list_check_runs_for_ref(
        self,
        ref: str,
        *,
        check_name: str | None = None,
        per_page: int = 100,
    ) -> list[CheckRun]:
        return await self.client.list_check_runs_for_ref(
            self.owner,
            self.repo,
            ref,
            check_name=check_name,
            per_page=per_page,
        )

    async def list_check_run_annotations(
        self,
        check_run_id: int,
        *,
        per_page: int = 50,
    ) -> list[CheckRunAnnotation]:
        return await self.client.list_check_run_annotations(
            self.owner,
            self.repo,
            check_run_id,
            per_page=per_page,
        )

    async def commit_files_to_branch(
        self,
        *,
        branch: str,
        base_commit_sha: str,
        files: Mapping[str, str],
        message: str,
        force_update_openrabbit_branch: bool = False,
    ) -> str:
        return await self.client.commit_files_to_branch(
            self.owner,
            self.repo,
            branch=branch,
            base_commit_sha=base_commit_sha,
            files=files,
            message=message,
            force_update_openrabbit_branch=force_update_openrabbit_branch,
        )

    async def delete_branch_ref(self, branch: str) -> None:
        await self.client.delete_branch_ref(self.owner, self.repo, branch)

    async def update_pull_request(
        self,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
    ) -> PullRequest:
        return await self.client.update_pull_request(
            self.owner,
            self.repo,
            number,
            title=title,
            body=body,
        )

    async def get_issue(self, number: int) -> Issue:
        return await self.client.get_issue(self.owner, self.repo, number)

    async def search_issues(self, query: str, *, per_page: int = 20) -> list[Issue]:
        return await self.client.search_issues(
            self.owner,
            self.repo,
            query,
            per_page=per_page,
        )

    async def list_pull_files(self, number: int) -> list[PullRequestFile]:
        return await self.client.list_pull_files(self.owner, self.repo, number)

    async def list_pull_commits(self, number: int) -> list[PullRequestCommit]:
        return await self.client.list_pull_commits(self.owner, self.repo, number)

    async def search_user_login_by_email(self, email: str) -> str | None:
        return await self.client.search_user_login_by_email(email)

    async def list_repository_commits(
        self,
        *,
        path: str | None = None,
        sha: str | None = None,
        per_page: int = 30,
    ) -> list[PullRequestCommit]:
        return await self.client.list_repository_commits(
            self.owner,
            self.repo,
            path=path,
            sha=sha,
            per_page=per_page,
        )

    async def request_pull_reviewers(
        self,
        number: int,
        *,
        reviewers: Sequence[str] = (),
        team_reviewers: Sequence[str] = (),
    ) -> PullRequest:
        return await self.client.request_pull_reviewers(
            self.owner,
            self.repo,
            number,
            reviewers=reviewers,
            team_reviewers=team_reviewers,
        )

    async def list_pull_reviews(self, number: int) -> list[PullRequestReview]:
        return await self.client.list_pull_reviews(self.owner, self.repo, number)

    async def list_pull_review_comments(self, number: int) -> list[PullRequestReviewComment]:
        return await self.client.list_pull_review_comments(self.owner, self.repo, number)

    async def get_pull_review_comment(self, comment_id: int) -> PullRequestReviewComment:
        return await self.client.get_pull_review_comment(self.owner, self.repo, comment_id)

    async def create_pull_review_comment_reply(
        self,
        number: int,
        comment_id: int,
        *,
        body: str,
    ) -> PullRequestReviewComment:
        return await self.client.create_pull_review_comment_reply(
            self.owner,
            self.repo,
            number,
            comment_id,
            body=body,
        )

    async def list_pull_review_threads(self, number: int) -> list[PullRequestReviewThread]:
        return await self.client.list_pull_review_threads(self.owner, self.repo, number)

    async def list_issue_comments(self, number: int) -> list[IssueComment]:
        return await self.client.list_issue_comments(self.owner, self.repo, number)

    async def create_review(
        self,
        number: int,
        *,
        body: str,
        event: ReviewEvent,
        comments: list[ReviewComment] | None = None,
        commit_id: str | None = None,
    ) -> Review:
        return await self.client.create_review(
            self.owner,
            self.repo,
            number,
            body=body,
            event=event,
            comments=comments,
            commit_id=commit_id,
        )

    async def create_issue_comment(self, number: int, *, body: str) -> IssueComment:
        return await self.client.create_issue_comment(self.owner, self.repo, number, body=body)

    async def update_issue_comment(self, comment_id: int, *, body: str) -> IssueComment:
        return await self.client.update_issue_comment(self.owner, self.repo, comment_id, body=body)
