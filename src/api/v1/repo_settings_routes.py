"""Multi-Repository Bulk Governance Settings store and `/api/v1/repos` API (OP-209).

Powers OpenRabbit's Multi-Repo Settings UI (inspired by Macroscope's bulk repo
editor):
- Persists managed repositories and per-repo explicit overrides in SQLite.
- Resolves 5-tier effective settings via ``configs.hierarchy.resolve_effective_settings``.
- Computes uniform vs ``Mixed`` states across arbitrary repo selections via
  ``configs.hierarchy.summarize_multi_repo_governance``.
- Applies targeted bulk patches atomically so untouched ``Mixed`` fields are
  preserved per repository, including Macroscope's explicit clear-policy-inheritance
  rule (clearing ``policy_repo`` does not fall back to workspace defaults).
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.v1.auth_routes import PlatformAuthRuntime
from api.v1.events import PlatformEventBus
from configs.hierarchy import (
    ResolvedEffectiveSettings,
    resolve_effective_settings,
    summarize_multi_repo_governance,
)
from configs.schema import (
    ApprovabilityConclusion,
    ApprovabilityInvocation,
    ApprovabilityMinSeverity,
    ApprovabilityMode,
    CheckRunAgentsInvocation,
    CorrectnessInvocation,
    DetectionMode,
    MinCommentSeverity,
    WorkspaceDefaultsSettings,
    parse_owner_repo,
)
from configs.settings import Settings, validate_no_inline_secrets


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_repo_handle(raw: str) -> tuple[str, str]:
    owner, repo = parse_owner_repo(raw, field_name="repository")
    canonical = f"{owner}/{repo}"
    return canonical.lower(), canonical


class RegisterRepositoryRequest(BaseModel):
    """Payload to register a repository in multi-repo governance."""

    model_config = ConfigDict(extra="forbid")

    full_name: str
    default_branch: str = Field(default="main", min_length=1, max_length=120)

    @field_validator("full_name")
    @classmethod
    def _check_repo(cls, value: str) -> str:
        _, canonical = _normalize_repo_handle(value)
        return canonical

    @field_validator("default_branch")
    @classmethod
    def _check_branch(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or any(ch in stripped for ch in ("\r", "\n", "\x00")):
            raise ValueError("default_branch must be a valid single-line branch name")
        return stripped


class SummarizeReposRequest(BaseModel):
    """Payload to compute uniform vs Mixed state across selected repositories."""

    model_config = ConfigDict(extra="forbid")

    repositories: list[str] = Field(default_factory=list)


class BulkRepoSettingsPatch(BaseModel):
    """Targeted governance patch applied only for fields present in ``model_fields_set``."""

    model_config = ConfigDict(extra="forbid")

    repositories: list[str] = Field(min_length=1)
    # Top-level Features
    correctness_invocation: CorrectnessInvocation | None = None
    check_run_agents_invocation: CheckRunAgentsInvocation | None = None
    approvability_invocation: ApprovabilityInvocation | None = None
    status_summaries_enabled: bool | None = None
    # Pull requests
    detection_mode: DetectionMode | None = None
    min_comment_severity: MinCommentSeverity | None = None
    max_automatic_reviews_per_pr: int | None = Field(default=None, ge=1, le=100)
    max_file_size_kb: int | None = Field(default=None, ge=1, le=102400)
    review_draft_prs: bool | None = None
    auto_merge_fix_prs: bool | None = None
    summarize_prs_on_github: bool | None = None
    auto_assign_reviewer: bool | None = None
    skip_dependabot: bool | None = None
    review_cross_repo_prs: bool | None = None
    skip_authors: list[str] | None = None
    skip_labels: list[str] | None = None
    skip_target_branches: list[str] | None = None
    always_review_labels: list[str] | None = None
    # Approvability
    approvability_min_blocking_severity: ApprovabilityMinSeverity | None = None
    approvability_auto_rerun: bool | None = None
    approvability_conclusion: ApprovabilityConclusion | None = None
    approvability_mode: ApprovabilityMode | None = None
    approvability_preview: bool | None = None
    # Policy Inheritance
    policy_repo: str | None = None
    clear_policy_inheritance: bool = False
    inherit_workspace_policy_repo: bool = False
    # Release Ref Patterns
    release_ref_patterns: list[str] | None = None


class WorkspaceDefaultsUpdateRequest(BaseModel):
    """Payload to update workspace-wide default review, approvability, and policy repo settings."""

    model_config = ConfigDict(extra="forbid")

    policy_repo: str | None = None
    policy_ref: str | None = None
    correctness_invocation: CorrectnessInvocation | None = None
    check_run_agents_invocation: CheckRunAgentsInvocation | None = None
    approvability_invocation: ApprovabilityInvocation | None = None
    status_summaries_enabled: bool | None = None
    detection_mode: DetectionMode | None = None
    min_comment_severity: MinCommentSeverity | None = None
    review_draft_prs: bool | None = None
    auto_merge_fix_prs: bool | None = None
    summarize_prs_on_github: bool | None = None
    auto_assign_reviewer: bool | None = None
    skip_dependabot: bool | None = None
    review_cross_repo_prs: bool | None = None
    approvability_min_blocking_severity: ApprovabilityMinSeverity | None = None
    approvability_auto_rerun: bool | None = None
    approvability_conclusion: ApprovabilityConclusion | None = None
    approvability_mode: ApprovabilityMode | None = None
    approvability_preview: bool | None = None


_REVIEW_DIRECT_FIELDS = (
    "correctness_invocation",
    "check_run_agents_invocation",
    "status_summaries_enabled",
    "detection_mode",
    "min_comment_severity",
    "max_automatic_reviews_per_pr",
    "max_file_size_kb",
    "review_draft_prs",
    "auto_merge_fix_prs",
    "auto_assign_reviewer",
    "skip_dependabot",
    "review_cross_repo_prs",
    "skip_authors",
    "skip_labels",
    "skip_target_branches",
    "always_review_labels",
    "release_ref_patterns",
)

_APPROVABILITY_FIELD_MAP: dict[str, str] = {
    "approvability_invocation": "invocation",
    "approvability_min_blocking_severity": "min_blocking_severity",
    "approvability_auto_rerun": "auto_rerun",
    "approvability_conclusion": "conclusion",
    "approvability_mode": "mode",
    "approvability_preview": "preview",
}


def _serialize_effective_repo(
    full_name: str,
    default_branch: str,
    resolved: ResolvedEffectiveSettings,
    *,
    policy_cleared: bool,
    updated_at: str,
) -> dict[str, Any]:
    rev = resolved.settings.review
    app = resolved.settings.approvability
    return {
        "full_name": full_name,
        "default_branch": default_branch,
        "updated_at": updated_at,
        "policy_inheritance_cleared": policy_cleared,
        "effective": {
            "correctness_invocation": rev.correctness_invocation,
            "check_run_agents_invocation": rev.check_run_agents_invocation,
            "approvability_invocation": app.invocation,
            "status_summaries_enabled": rev.status_summaries_enabled,
            "detection_mode": rev.detection_mode,
            "min_comment_severity": rev.min_comment_severity,
            "max_automatic_reviews_per_pr": rev.max_automatic_reviews_per_pr,
            "max_file_size_kb": rev.max_file_size_kb,
            "review_draft_prs": rev.review_draft_prs,
            "auto_merge_fix_prs": rev.auto_merge_fix_prs,
            "summarize_prs_on_github": (
                rev.auto_summarize_prs and rev.post_summary_in_pr_description
            ),
            "auto_assign_reviewer": rev.auto_assign_reviewer,
            "skip_dependabot": rev.skip_dependabot,
            "review_cross_repo_prs": rev.review_cross_repo_prs,
            "skip_authors": list(rev.skip_authors),
            "skip_labels": list(rev.skip_labels),
            "skip_target_branches": list(rev.skip_target_branches),
            "always_review_labels": list(rev.always_review_labels),
            "release_ref_patterns": list(rev.release_ref_patterns),
            "approvability_min_blocking_severity": app.min_blocking_severity,
            "approvability_auto_rerun": app.auto_rerun,
            "approvability_conclusion": app.conclusion,
            "approvability_mode": app.mode,
            "approvability_preview": app.preview,
            "policy_repo": resolved.effective_policy_repo,
        },
        "provenance": dict(resolved.provenance),
    }


def _json_safe_value(value: Any) -> Any:
    if isinstance(value, tuple):
        return [_json_safe_value(v) for v in value]
    return value


class MultiRepoGovernanceStore:
    """SQLite persistence backing multi-repo bulk settings and Workspace Defaults."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        initial_workspace: WorkspaceDefaultsSettings | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initial_workspace = initial_workspace
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS managed_repositories (
                    repo_key TEXT PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    default_branch TEXT NOT NULL DEFAULT 'main',
                    raw_overrides_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS workspace_governance_defaults (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    raw_workspace_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );
                """)
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT singleton_id FROM workspace_governance_defaults WHERE singleton_id = 1"
                ).fetchone()
                if row is None:
                    seed_raw: dict[str, Any] = (
                        self._initial_workspace.model_dump(exclude_unset=True)
                        if self._initial_workspace is not None
                        else {}
                    )
                    conn.execute(
                        """
                        INSERT INTO workspace_governance_defaults (
                            singleton_id, raw_workspace_json, updated_at
                        ) VALUES (1, ?, ?)
                        """,
                        (json.dumps(seed_raw), _utc_now_iso()),
                    )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def _load_workspace_raw_conn(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute(
            "SELECT raw_workspace_json FROM workspace_governance_defaults WHERE singleton_id = 1"
        ).fetchone()
        if row is None:
            return {}
        loaded = json.loads(str(row["raw_workspace_json"]))
        return dict(loaded) if isinstance(loaded, dict) else {}

    def _resolve_row(
        self,
        row: sqlite3.Row,
        workspace_raw: Mapping[str, Any],
    ) -> tuple[str, str, ResolvedEffectiveSettings, bool, str]:
        full_name = str(row["full_name"])
        default_branch = str(row["default_branch"])
        updated_at = str(row["updated_at"])
        raw_overrides = json.loads(str(row["raw_overrides_json"]))
        if not isinstance(raw_overrides, dict):
            raw_overrides = {}

        repo_section = raw_overrides.get("repository")
        policy_cleared = bool(
            isinstance(repo_section, dict)
            and "policy_repo" in repo_section
            and repo_section["policy_repo"] is None
        )

        ws_validated = WorkspaceDefaultsSettings.model_validate(dict(workspace_raw))
        local_validated = Settings.model_validate(raw_overrides)
        resolved = resolve_effective_settings(
            local_validated,
            workspace_defaults=ws_validated,
            local_repo_raw=raw_overrides,
            workspace_raw=workspace_raw,
        )
        return full_name, default_branch, resolved, policy_cleared, updated_at

    def get_workspace_defaults(self) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            ws_raw = self._load_workspace_raw_conn(conn)
        ws = WorkspaceDefaultsSettings.model_validate(ws_raw)
        return {
            "policy_repo": ws.policy_repo,
            "policy_ref": ws.policy_ref,
            "correctness_invocation": ws.review.correctness_invocation,
            "check_run_agents_invocation": ws.review.check_run_agents_invocation,
            "approvability_invocation": ws.approvability.invocation,
            "status_summaries_enabled": ws.review.status_summaries_enabled,
            "detection_mode": ws.review.detection_mode,
            "min_comment_severity": ws.review.min_comment_severity,
            "review_draft_prs": ws.review.review_draft_prs,
            "auto_merge_fix_prs": ws.review.auto_merge_fix_prs,
            "summarize_prs_on_github": (
                ws.review.auto_summarize_prs and ws.review.post_summary_in_pr_description
            ),
            "auto_assign_reviewer": ws.review.auto_assign_reviewer,
            "skip_dependabot": ws.review.skip_dependabot,
            "review_cross_repo_prs": ws.review.review_cross_repo_prs,
            "approvability_min_blocking_severity": ws.approvability.min_blocking_severity,
            "approvability_auto_rerun": ws.approvability.auto_rerun,
            "approvability_conclusion": ws.approvability.conclusion,
            "approvability_mode": ws.approvability.mode,
            "approvability_preview": ws.approvability.preview,
        }

    def update_workspace_defaults(self, patch: WorkspaceDefaultsUpdateRequest) -> dict[str, Any]:
        fields_set = patch.model_fields_set
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ws_raw = self._load_workspace_raw_conn(conn)
                review_dict = dict(ws_raw.get("review") or {})
                app_dict = dict(ws_raw.get("approvability") or {})

                if "policy_repo" in fields_set:
                    if (
                        patch.policy_repo is None
                        or not patch.policy_repo.strip()
                        or patch.policy_repo.strip().lower() == "none"
                    ):
                        ws_raw["policy_repo"] = None
                    else:
                        _, canonical_policy = _normalize_repo_handle(patch.policy_repo)
                        ws_raw["policy_repo"] = canonical_policy
                if "policy_ref" in fields_set:
                    ws_raw["policy_ref"] = (
                        patch.policy_ref.strip()
                        if (patch.policy_ref and patch.policy_ref.strip())
                        else None
                    )

                for rev_field in (
                    "correctness_invocation",
                    "check_run_agents_invocation",
                    "status_summaries_enabled",
                    "detection_mode",
                    "min_comment_severity",
                    "review_draft_prs",
                    "auto_merge_fix_prs",
                    "auto_assign_reviewer",
                    "skip_dependabot",
                    "review_cross_repo_prs",
                ):
                    if rev_field in fields_set:
                        val = getattr(patch, rev_field)
                        if val is not None:
                            review_dict[rev_field] = val

                if (
                    "summarize_prs_on_github" in fields_set
                    and patch.summarize_prs_on_github is not None
                ):
                    review_dict["auto_summarize_prs"] = patch.summarize_prs_on_github
                    review_dict["post_summary_in_pr_description"] = patch.summarize_prs_on_github

                for src_field, dst_field in _APPROVABILITY_FIELD_MAP.items():
                    if src_field in fields_set:
                        val = getattr(patch, src_field)
                        if val is not None:
                            app_dict[dst_field] = val

                if review_dict:
                    ws_raw["review"] = review_dict
                if app_dict:
                    ws_raw["approvability"] = app_dict

                validate_no_inline_secrets(ws_raw)
                WorkspaceDefaultsSettings.model_validate(ws_raw)

                conn.execute(
                    """
                    UPDATE workspace_governance_defaults
                    SET raw_workspace_json = ?, updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (json.dumps(ws_raw), _utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return self.get_workspace_defaults()

    def upsert_repository(
        self,
        full_name: str,
        *,
        default_branch: str = "main",
    ) -> dict[str, Any]:
        repo_key, canonical = _normalize_repo_handle(full_name)
        now_iso = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM managed_repositories WHERE repo_key = ?",
                    (repo_key,),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO managed_repositories (
                            repo_key, full_name, default_branch, raw_overrides_json,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, '{}', ?, ?)
                        """,
                        (repo_key, canonical, default_branch.strip(), now_iso, now_iso),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE managed_repositories
                        SET full_name = ?, default_branch = ?, updated_at = ?
                        WHERE repo_key = ?
                        """,
                        (canonical, default_branch.strip(), now_iso, repo_key),
                    )
                row = conn.execute(
                    "SELECT * FROM managed_repositories WHERE repo_key = ?",
                    (repo_key,),
                ).fetchone()
                ws_raw = self._load_workspace_raw_conn(conn)
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        assert row is not None
        r_name, r_branch, resolved, cleared, r_updated = self._resolve_row(row, ws_raw)
        return _serialize_effective_repo(
            r_name,
            r_branch,
            resolved,
            policy_cleared=cleared,
            updated_at=r_updated,
        )

    def delete_repository(self, full_name: str) -> bool:
        repo_key, _ = _normalize_repo_handle(full_name)
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "DELETE FROM managed_repositories WHERE repo_key = ?",
                    (repo_key,),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return cur.rowcount > 0

    def list_repositories(self) -> list[dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM managed_repositories ORDER BY repo_key ASC"
            ).fetchall()
            ws_raw = self._load_workspace_raw_conn(conn)
        result: list[dict[str, Any]] = []
        for row in rows:
            r_name, r_branch, resolved, cleared, r_updated = self._resolve_row(row, ws_raw)
            result.append(
                _serialize_effective_repo(
                    r_name,
                    r_branch,
                    resolved,
                    policy_cleared=cleared,
                    updated_at=r_updated,
                )
            )
        return result

    def summarize_repositories(
        self,
        repo_names: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            ws_raw = self._load_workspace_raw_conn(conn)
            all_rows = conn.execute(
                "SELECT * FROM managed_repositories ORDER BY repo_key ASC"
            ).fetchall()

        by_key = {str(r["repo_key"]): r for r in all_rows}
        if repo_names:
            selected_rows: list[sqlite3.Row] = []
            seen_keys: set[str] = set()
            for raw_name in repo_names:
                key, canonical = _normalize_repo_handle(raw_name)
                if key not in by_key:
                    raise KeyError(f"Repository {canonical!r} is not registered.")
                if key not in seen_keys:
                    seen_keys.add(key)
                    selected_rows.append(by_key[key])
        else:
            selected_rows = list(all_rows)

        resolved_map: dict[str, ResolvedEffectiveSettings] = {}
        for row in selected_rows:
            r_name, _, resolved, _, _ = self._resolve_row(row, ws_raw)
            resolved_map[r_name] = resolved

        summaries = summarize_multi_repo_governance(resolved_map)
        return {
            "total_repositories": len(all_rows),
            "selected_repositories": list(resolved_map.keys()),
            "fields": {
                fname: {
                    "field_name": summary.field_name,
                    "is_mixed": summary.is_mixed,
                    "uniform_value": _json_safe_value(summary.uniform_value),
                    "distinct_values": [_json_safe_value(v) for v in summary.distinct_values],
                }
                for fname, summary in summaries.items()
            },
        }

    def apply_bulk_patch(self, patch: BulkRepoSettingsPatch) -> list[dict[str, Any]]:
        """Atomically apply only explicitly specified fields to all selected repositories."""
        fields_set = patch.model_fields_set - {"repositories"}
        target_keys: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw_repo in patch.repositories:
            r_key, canonical = _normalize_repo_handle(raw_repo)
            if r_key not in seen:
                seen.add(r_key)
                target_keys.append((r_key, canonical))

        if patch.clear_policy_inheritance and patch.inherit_workspace_policy_repo:
            raise ValueError(
                "Cannot set both clear_policy_inheritance and inherit_workspace_policy_repo"
            )

        now_iso = _utc_now_iso()
        updated_records: list[dict[str, Any]] = []

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ws_raw = self._load_workspace_raw_conn(conn)
                ws_validated = WorkspaceDefaultsSettings.model_validate(ws_raw)

                for r_key, canonical in target_keys:
                    row = conn.execute(
                        "SELECT * FROM managed_repositories WHERE repo_key = ?",
                        (r_key,),
                    ).fetchone()
                    if row is None:
                        conn.execute("ROLLBACK")
                        raise KeyError(f"Repository {canonical!r} is not registered.")

                    raw_overrides = json.loads(str(row["raw_overrides_json"]))
                    if not isinstance(raw_overrides, dict):
                        raw_overrides = {}

                    rev_dict = dict(raw_overrides.get("review") or {})
                    app_dict = dict(raw_overrides.get("approvability") or {})
                    repo_dict = dict(raw_overrides.get("repository") or {})

                    for field_name in _REVIEW_DIRECT_FIELDS:
                        if field_name in fields_set:
                            val = getattr(patch, field_name)
                            if val is None and field_name not in {
                                "max_automatic_reviews_per_pr",
                                "max_file_size_kb",
                            }:
                                continue
                            rev_dict[field_name] = val

                    if (
                        "summarize_prs_on_github" in fields_set
                        and patch.summarize_prs_on_github is not None
                    ):
                        rev_dict["auto_summarize_prs"] = patch.summarize_prs_on_github
                        rev_dict["post_summary_in_pr_description"] = patch.summarize_prs_on_github

                    for src_field, dst_field in _APPROVABILITY_FIELD_MAP.items():
                        if src_field in fields_set:
                            val = getattr(patch, src_field)
                            if val is not None:
                                app_dict[dst_field] = val

                    if patch.clear_policy_inheritance:
                        repo_dict["policy_repo"] = None
                        repo_dict.pop("policy_path", None)
                    elif patch.inherit_workspace_policy_repo:
                        repo_dict.pop("policy_repo", None)
                        repo_dict.pop("policy_path", None)
                    elif "policy_repo" in fields_set:
                        raw_pol = patch.policy_repo
                        if (
                            raw_pol is None
                            or not raw_pol.strip()
                            or raw_pol.strip().lower() == "none"
                        ):
                            # Explicit None/empty clears policy inheritance per Macroscope rules!
                            repo_dict["policy_repo"] = None
                            repo_dict.pop("policy_path", None)
                        else:
                            _, canonical_pol = _normalize_repo_handle(raw_pol)
                            repo_dict["policy_repo"] = canonical_pol
                            repo_dict.pop("policy_path", None)

                    if rev_dict:
                        raw_overrides["review"] = rev_dict
                    else:
                        raw_overrides.pop("review", None)
                    if app_dict:
                        raw_overrides["approvability"] = app_dict
                    else:
                        raw_overrides.pop("approvability", None)
                    if repo_dict:
                        raw_overrides["repository"] = repo_dict
                    else:
                        raw_overrides.pop("repository", None)

                    validate_no_inline_secrets(raw_overrides)
                    local_validated = Settings.model_validate(raw_overrides)
                    resolve_effective_settings(
                        local_validated,
                        workspace_defaults=ws_validated,
                        local_repo_raw=raw_overrides,
                        workspace_raw=ws_raw,
                    )

                    conn.execute(
                        """
                        UPDATE managed_repositories
                        SET raw_overrides_json = ?, updated_at = ?
                        WHERE repo_key = ?
                        """,
                        (json.dumps(raw_overrides), now_iso, r_key),
                    )

                for r_key, _ in target_keys:
                    updated_row = conn.execute(
                        "SELECT * FROM managed_repositories WHERE repo_key = ?",
                        (r_key,),
                    ).fetchone()
                    assert updated_row is not None
                    r_name, r_branch, resolved, cleared, r_upd = self._resolve_row(
                        updated_row, ws_raw
                    )
                    updated_records.append(
                        _serialize_effective_repo(
                            r_name,
                            r_branch,
                            resolved,
                            policy_cleared=cleared,
                            updated_at=r_upd,
                        )
                    )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        return updated_records


class LazyGovernanceStoreHolder:
    """Defers SQLite file creation until a `/api/v1/repos` route is actually invoked."""

    def __init__(
        self,
        settings: Settings,
        store: MultiRepoGovernanceStore | None = None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def store(self) -> MultiRepoGovernanceStore:
        if self._store is None:
            db_path = (
                self._settings.resolved_platform_auth_db_path().parent / "multi_repo_governance.db"
            )
            self._store = MultiRepoGovernanceStore(
                db_path,
                initial_workspace=self._settings.workspace,
            )
            if self._settings.repository.target and not self._store.list_repositories():
                self._store.upsert_repository(self._settings.repository.target)
        return self._store


def build_repo_settings_router(
    runtime: PlatformAuthRuntime,
    holder: LazyGovernanceStoreHolder,
    event_bus: PlatformEventBus | None = None,
) -> APIRouter:
    """Create the `/api/v1/repos` multi-repository bulk governance router."""
    router = APIRouter(prefix="/api/v1/repos", tags=["repo-settings"])
    require_read = runtime.require_scope("settings:read")
    require_write = runtime.require_scope("settings:write")

    @router.get("")
    async def list_managed_repositories(request: Request) -> dict[str, Any]:
        require_read(request)
        repos = holder.store.list_repositories()
        summary = holder.store.summarize_repositories()
        return {
            "repositories": repos,
            "summary": summary,
            "workspace_defaults": holder.store.get_workspace_defaults(),
        }

    @router.post("", status_code=status.HTTP_201_CREATED)
    async def register_managed_repository(
        payload: RegisterRepositoryRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        if not principal.has_role("admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin role is required to register repositories.",
            )
        record = holder.store.upsert_repository(
            payload.full_name,
            default_branch=payload.default_branch,
        )
        if event_bus is not None:
            event_bus.publish(
                "governance.repo_added",
                {"actor": principal.user.login},
                repository=record["full_name"],
            )
        return {"repository": record}

    @router.delete("/{owner}/{repo}")
    async def remove_managed_repository(
        owner: str,
        repo: str,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        if not principal.has_role("admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin role is required to remove repositories.",
            )
        try:
            _, canonical = _normalize_repo_handle(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        removed = holder.store.delete_repository(canonical)
        if not removed:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Repository not found.",
            )
        return {"status": "removed", "full_name": canonical}

    @router.post("/summarize")
    async def summarize_selected_repositories(
        payload: SummarizeReposRequest,
        request: Request,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            return holder.store.summarize_repositories(payload.repositories or None)
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=exc.args[0],
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @router.patch("/bulk-settings")
    async def bulk_update_repository_settings(
        payload: BulkRepoSettingsPatch,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        if not principal.has_role("admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin role is required to update repository governance.",
            )
        try:
            updated = holder.store.apply_bulk_patch(payload)
            summary = holder.store.summarize_repositories(payload.repositories)
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=exc.args[0],
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        if event_bus is not None:
            touched_fields = sorted(payload.model_fields_set - {"repositories"})
            event_bus.publish(
                "governance.bulk_updated",
                {
                    "actor": principal.user.login,
                    "repo_count": len(updated),
                    "fields": touched_fields,
                },
            )
        return {"updated_repositories": updated, "summary": summary}

    @router.get("/defaults")
    async def get_workspace_defaults(request: Request) -> dict[str, Any]:
        require_read(request)
        return {"workspace_defaults": holder.store.get_workspace_defaults()}

    @router.put("/defaults")
    async def update_workspace_defaults(
        payload: WorkspaceDefaultsUpdateRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        if not principal.has_role("admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin role is required to update workspace defaults.",
            )
        try:
            defaults = holder.store.update_workspace_defaults(payload)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        if event_bus is not None:
            event_bus.publish(
                "governance.defaults_updated",
                {"actor": principal.user.login},
            )
        return {"workspace_defaults": defaults}

    return router
