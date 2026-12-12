"""Hierarchical Workspace, Policy Repo, Local Repo, and Personal settings resolver (OP-190).

Implements deterministic effective-settings resolution across all five OpenRabbit
governance layers (from weakest to strongest):

1. ``builtin_default``: Schema defaults on :class:`configs.settings.Settings`.
2. ``workspace_default``: Organization/workspace-wide defaults
   (:class:`configs.schema.WorkspaceDefaultsSettings`).
3. ``policy_repo``: Inherited central Policy Repo files resolved by
   :mod:`configs.policy_inheritance` (unless explicitly cleared on the repo).
4. ``local_repo``: Repository-local ``.openrabbit/config.yml``,
   ``.openrabbit/ignore``, and ``.openrabbit/correctness/**/*.md``.
5. ``approvability_frontmatter`` / ``personal_override``:
   - Explicit ``.openrabbit/approvability.md`` frontmatter always overrides
     workspace and repository Approvability settings, and Approvability is never
     overridable by personal author settings.
   - Non-``repo_default`` fields in :class:`configs.schema.PersonalAuthorOverrides`
     override author-scoped PR review settings, EXCEPT when the PR author is
     listed in repository ``skip_authors`` (which clamps automatic checks to
     manual-only and suppresses personal trigger overrides).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from configs.policy_inheritance import (
    AsyncPolicyBundleCache,
    PolicyGitHubClientProtocol,
    ResolvedPolicyCascade,
    merge_correctness_path_instructions,
    resolve_repository_policy_inheritance,
    validate_policy_cascade_for_settings,
)
from configs.schema import (
    ApprovabilitySettings,
    PersonalAuthorOverrides,
    ReviewSettings,
    WorkspaceDefaultsSettings,
)
from configs.settings import (
    Settings,
    deep_merge_config,
    validate_no_inline_secrets,
)

if TYPE_CHECKING:
    from review_controls.approvability import ApprovabilityPolicy

SettingOrigin = Literal[
    "builtin_default",
    "workspace_default",
    "policy_repo",
    "local_repo",
    "approvability_frontmatter",
    "personal_override",
    "repo_skip_authors_clamp",
]

DEPENDABOT_LOGINS = frozenset(
    {
        "dependabot[bot]",
        "dependabot-preview[bot]",
        "dependabot",
    }
)

_APPROVABILITY_FRONTMATTER_SETTING_FIELDS = (
    "mode",
    "preview",
    "conclusion",
    "min_blocking_severity",
    "auto_rerun",
)


@dataclass(frozen=True)
class ResolvedEffectiveSettings:
    """Effective :class:`Settings` for a repository or PR author with field provenance."""

    settings: Settings
    provenance: Mapping[str, SettingOrigin] = field(default_factory=dict)
    effective_policy_repo: str | None = None
    policy_cascade: ResolvedPolicyCascade | None = None
    effective_approvability_policy: ApprovabilityPolicy | None = None
    approvability_error: tuple[str, str] | None = None
    author_login: str | None = None
    author_in_skip_authors: bool = False
    author_is_skipped_dependabot: bool = False
    applied_personal_fields: Mapping[str, Any] = field(default_factory=dict)
    suppressed_personal_fields: tuple[str, ...] = ()

    @property
    def automatic_reviews_suppressed_for_author(self) -> bool:
        """Return ``True`` when automatic PR checks are suppressed for ``author_login``."""
        return self.author_in_skip_authors or self.author_is_skipped_dependabot

    def origin_for(self, dotted_field: str) -> SettingOrigin:
        """Return the winning :data:`SettingOrigin` for ``review.<field>`` or ``approvability.<field>``."""
        return self.provenance.get(dotted_field, "builtin_default")


@dataclass(frozen=True)
class BulkFieldSummary:
    """Uniform vs ``Mixed`` summary of one setting across multiple selected repositories."""

    field_name: str
    is_mixed: bool
    uniform_value: Any = None
    distinct_values: tuple[Any, ...] = ()


def _seed_builtin_provenance() -> dict[str, SettingOrigin]:
    prov: dict[str, SettingOrigin] = {}
    for key in ReviewSettings.model_fields:
        prov[f"review.{key}"] = "builtin_default"
    for key in ApprovabilitySettings.model_fields:
        prov[f"approvability.{key}"] = "builtin_default"
    prov["repository.policy_repo"] = "builtin_default"
    return prov


def _record_section_provenance(
    provenance: dict[str, SettingOrigin],
    *,
    section: str,
    values: Mapping[str, Any],
    origin: SettingOrigin,
) -> None:
    for key in values:
        provenance[f"{section}.{key}"] = origin


def resolve_effective_settings(
    repo_settings: Settings,
    *,
    workspace_defaults: WorkspaceDefaultsSettings | None = None,
    policy_cascade: ResolvedPolicyCascade | None = None,
    approvability_policy: ApprovabilityPolicy | None = None,
    approvability_error: tuple[str, str] | None = None,
    personal_overrides: Mapping[str, PersonalAuthorOverrides] | None = None,
    author_login: str | None = None,
    local_repo_raw: Mapping[str, Any] | None = None,
    workspace_raw: Mapping[str, Any] | None = None,
    manual_approvability_trigger: bool = False,
) -> ResolvedEffectiveSettings:
    """Deterministically resolve effective settings across Workspace, Policy, Repo, and Personal tiers."""
    provenance = _seed_builtin_provenance()
    ws = workspace_defaults if workspace_defaults is not None else repo_settings.workspace

    # --- Layer 1: Workspace Defaults ---
    working: dict[str, Any] = {}
    if workspace_raw is not None:
        raw_ws_dict = dict(workspace_raw)
        validate_no_inline_secrets(raw_ws_dict)
        ws = WorkspaceDefaultsSettings.model_validate(raw_ws_dict)
        ws_dump = ws.model_dump(exclude_unset=True)
    else:
        ws_dump = ws.model_dump(exclude_unset=True)

    ws_review = ws_dump.get("review")
    if isinstance(ws_review, Mapping) and ws_review:
        working["review"] = dict(ws_review)
        _record_section_provenance(
            provenance,
            section="review",
            values=ws_review,
            origin="workspace_default",
        )
    ws_approvability = ws_dump.get("approvability")
    if isinstance(ws_approvability, Mapping) and ws_approvability:
        working["approvability"] = dict(ws_approvability)
        _record_section_provenance(
            provenance,
            section="approvability",
            values=ws_approvability,
            origin="workspace_default",
        )

    effective_policy_repo: str | None = None
    if ws.policy_repo is not None:
        effective_policy_repo = ws.policy_repo
        provenance["repository.policy_repo"] = "workspace_default"

    if local_repo_raw is not None:
        raw_local_dict = dict(local_repo_raw)
        validate_no_inline_secrets(raw_local_dict)
        local_validated = Settings.model_validate(raw_local_dict)
        explicit_local = local_validated.model_dump(exclude_unset=True)
        local_repo_cfg = local_validated.repository
    else:
        explicit_local = repo_settings.model_dump(exclude_unset=True)
        local_repo_cfg = repo_settings.repository
    explicit_local.pop("workspace", None)

    policy_explicitly_cleared = local_repo_cfg.policy_inheritance_explicitly_cleared
    if local_repo_cfg.policy_repo is not None:
        effective_policy_repo = local_repo_cfg.policy_repo
        provenance["repository.policy_repo"] = "local_repo"
    elif local_repo_cfg.policy_path is not None:
        effective_policy_repo = local_repo_cfg.policy_path
        provenance["repository.policy_repo"] = "local_repo"
    elif policy_explicitly_cleared:
        effective_policy_repo = None
        provenance["repository.policy_repo"] = "local_repo"

    # --- Layer 2: Inherited Central Policy Repo ---
    if policy_cascade is not None and not policy_explicitly_cleared:
        validate_policy_cascade_for_settings(policy_cascade)
        inherited_cfg = dict(policy_cascade.inherited_config_overrides)
        inh_review = inherited_cfg.get("review")
        if isinstance(inh_review, Mapping) and inh_review:
            working = deep_merge_config(working, {"review": dict(inh_review)})
            _record_section_provenance(
                provenance,
                section="review",
                values=inh_review,
                origin="policy_repo",
            )
        inh_app = inherited_cfg.get("approvability")
        if isinstance(inh_app, Mapping) and inh_app:
            working = deep_merge_config(working, {"approvability": dict(inh_app)})
            _record_section_provenance(
                provenance,
                section="approvability",
                values=inh_app,
                origin="policy_repo",
            )
        if policy_cascade.ignore_source == "policy":
            rev_map = dict(working.get("review") or {})
            policy_cfg_ig = (
                list(inh_review.get("ignore_patterns") or [])
                if isinstance(inh_review, Mapping)
                else []
            )
            rev_map["ignore_patterns"] = [*policy_cfg_ig, *policy_cascade.ignore_set.raw_lines]
            working["review"] = rev_map
            provenance["review.ignore_patterns"] = "policy_repo"
    elif policy_cascade is not None and policy_explicitly_cleared:
        policy_prefix = f"{policy_cascade.policy_source}:" if policy_cascade.policy_source else None
        has_local_cfg_err = policy_cascade.config_error is not None and (
            policy_prefix is None or not policy_cascade.config_error[0].startswith(policy_prefix)
        )
        has_local_ig_err = policy_cascade.ignore_error is not None and (
            policy_prefix is None or not policy_cascade.ignore_error[0].startswith(policy_prefix)
        )
        has_local_corr_err = any(
            policy_prefix is None or not path.startswith(policy_prefix)
            for path, _ in policy_cascade.correctness_errors
        )
        if has_local_cfg_err or has_local_ig_err or has_local_corr_err:
            validate_policy_cascade_for_settings(policy_cascade)

    # --- Layer 3: Local Repository `.openrabbit/config.yml` & local files ---
    local_review = explicit_local.get("review")
    if isinstance(local_review, Mapping) and local_review:
        _record_section_provenance(
            provenance,
            section="review",
            values=local_review,
            origin="local_repo",
        )
    local_app = explicit_local.get("approvability")
    if isinstance(local_app, Mapping) and local_app:
        _record_section_provenance(
            provenance,
            section="approvability",
            values=local_app,
            origin="local_repo",
        )

    working = deep_merge_config(working, explicit_local)

    if policy_cascade is not None:
        rev_map = dict(working.get("review") or {})
        local_set_ignore = isinstance(local_review, Mapping) and "ignore_patterns" in local_review
        if not local_set_ignore and policy_cascade.ignore_source == "local":
            # Empty local `.openrabbit/ignore` replaces the entire policy/workspace ignore list.
            rev_map["ignore_patterns"] = policy_cascade.ignore_set.raw_lines
            provenance["review.ignore_patterns"] = "local_repo"

        active_corr_rules = (
            tuple(r for r in policy_cascade.correctness_rules if r.origin == "local")
            if policy_explicitly_cleared
            else policy_cascade.correctness_rules
        )
        merged_pi, added_local, added_policy = merge_correctness_path_instructions(
            list(rev_map.get("path_instructions") or []),
            active_corr_rules,
        )
        if added_local or added_policy:
            rev_map["path_instructions"] = merged_pi
            if provenance.get("review.path_instructions") != "local_repo":
                provenance["review.path_instructions"] = (
                    "local_repo" if added_local else "policy_repo"
                )

        if rev_map or "review" in working:
            working["review"] = rev_map

    repo_resolved = Settings.model_validate(working)

    # --- Layer 4: Approvability Markdown Frontmatter Override ---
    from review_controls.approvability import resolve_effective_approvability_policy

    discovered_md_policy = approvability_policy
    resolved_app_error = approvability_error
    if discovered_md_policy is None and resolved_app_error is None and policy_cascade is not None:
        policy_prefix = f"{policy_cascade.policy_source}:" if policy_cascade.policy_source else None
        skip_inherited_app = policy_explicitly_cleared and (
            policy_cascade.approvability_source == "policy"
            or (
                policy_cascade.approvability_error is not None
                and policy_prefix is not None
                and policy_cascade.approvability_error[0].startswith(policy_prefix)
            )
        )
        if not skip_inherited_app:
            app_disc = policy_cascade.discover_approvability()
            discovered_md_policy = app_disc.policy
            resolved_app_error = app_disc.error

    app_dict = repo_resolved.approvability.model_dump()
    effective_app_policy: ApprovabilityPolicy | None = None
    if resolved_app_error is not None:
        # Fail closed when approvability.md is malformed.
        effective_app_policy = None
    else:
        if discovered_md_policy is not None:
            for field_name in _APPROVABILITY_FRONTMATTER_SETTING_FIELDS:
                if field_name in discovered_md_policy.explicit_fields:
                    app_dict[field_name] = getattr(discovered_md_policy, field_name)
                    provenance[f"approvability.{field_name}"] = "approvability_frontmatter"
        working["approvability"] = app_dict
        repo_resolved = Settings.model_validate(working)
        effective_app_policy = resolve_effective_approvability_policy(
            repo_resolved.approvability,
            discovered_md_policy,
            manual_trigger=manual_approvability_trigger,
        )

    # --- Layer 5: Personal Author Overrides & Repo `skip_authors` Governance Clamp ---
    normalized_author = (
        author_login.strip().lower() if author_login and author_login.strip() else None
    )
    skip_authors_lower = {item.strip().lower() for item in repo_resolved.review.skip_authors}
    in_skip_authors = normalized_author is not None and normalized_author in skip_authors_lower
    is_skipped_dependabot = (
        normalized_author is not None
        and repo_resolved.review.skip_dependabot
        and normalized_author in DEPENDABOT_LOGINS
    )

    merged_personal_map: dict[str, PersonalAuthorOverrides] = dict(ws.personal_overrides)
    if personal_overrides:
        for raw_login, prefs in personal_overrides.items():
            clean_login = raw_login.strip().lower()
            if clean_login:
                merged_personal_map[clean_login] = prefs

    applied_personal: dict[str, Any] = {}
    suppressed_personal: list[str] = []
    final_review_dict = repo_resolved.review.model_dump()

    author_prefs = merged_personal_map.get(normalized_author) if normalized_author else None
    if author_prefs is not None:
        # Trigger-controlling preferences are suppressed when repo `skip_authors` / Dependabot skip applies.
        if author_prefs.correctness != "repo_default":
            if in_skip_authors or is_skipped_dependabot:
                suppressed_personal.append("correctness")
            else:
                final_review_dict["correctness_invocation"] = author_prefs.correctness
                provenance["review.correctness_invocation"] = "personal_override"
                applied_personal["correctness"] = author_prefs.correctness

        if author_prefs.check_run_agents != "repo_default":
            if in_skip_authors or is_skipped_dependabot:
                suppressed_personal.append("check_run_agents")
            else:
                final_review_dict["check_run_agents_invocation"] = author_prefs.check_run_agents
                provenance["review.check_run_agents_invocation"] = "personal_override"
                applied_personal["check_run_agents"] = author_prefs.check_run_agents

        if author_prefs.review_draft_prs != "repo_default":
            if in_skip_authors or is_skipped_dependabot:
                suppressed_personal.append("review_draft_prs")
            else:
                draft_enabled = author_prefs.review_draft_prs == "on"
                final_review_dict["review_draft_prs"] = draft_enabled
                provenance["review.review_draft_prs"] = "personal_override"
                applied_personal["review_draft_prs"] = draft_enabled

        # Execution quality/output preferences still apply if a review is manually requested.
        if author_prefs.detection_mode != "repo_default":
            final_review_dict["detection_mode"] = author_prefs.detection_mode
            provenance["review.detection_mode"] = "personal_override"
            applied_personal["detection_mode"] = author_prefs.detection_mode

        if author_prefs.min_comment_severity != "repo_default":
            final_review_dict["min_comment_severity"] = author_prefs.min_comment_severity
            provenance["review.min_comment_severity"] = "personal_override"
            applied_personal["min_comment_severity"] = author_prefs.min_comment_severity

        if author_prefs.auto_merge_fix_prs != "repo_default":
            auto_merge_on = author_prefs.auto_merge_fix_prs == "on"
            final_review_dict["auto_merge_fix_prs"] = auto_merge_on
            provenance["review.auto_merge_fix_prs"] = "personal_override"
            applied_personal["auto_merge_fix_prs"] = auto_merge_on

        if author_prefs.summarize_prs_on_github != "repo_default":
            summarize_on = author_prefs.summarize_prs_on_github == "on"
            final_review_dict["auto_summarize_prs"] = summarize_on
            final_review_dict["post_summary_in_pr_description"] = summarize_on
            provenance["review.auto_summarize_prs"] = "personal_override"
            provenance["review.post_summary_in_pr_description"] = "personal_override"
            applied_personal["summarize_prs_on_github"] = summarize_on

    if in_skip_authors:
        # Macroscope parity: `skip_authors` overrides personal settings and Always Review labels;
        # only a manual `@openrabbit` review can trigger checks (unless repo disabled them to `off`).
        if final_review_dict.get("correctness_invocation") == "automatic":
            final_review_dict["correctness_invocation"] = "manual"
            provenance["review.correctness_invocation"] = "repo_skip_authors_clamp"
        if final_review_dict.get("check_run_agents_invocation") in {
            "automatic_with_files",
            "always",
        }:
            final_review_dict["check_run_agents_invocation"] = "manual"
            provenance["review.check_run_agents_invocation"] = "repo_skip_authors_clamp"

    working["review"] = final_review_dict
    final_settings = Settings.model_validate(working)
    final_settings._config_dir = repo_settings._config_dir
    final_settings._workspace_root = repo_settings._workspace_root

    return ResolvedEffectiveSettings(
        settings=final_settings,
        provenance=provenance,
        effective_policy_repo=effective_policy_repo,
        policy_cascade=policy_cascade,
        effective_approvability_policy=effective_app_policy,
        approvability_error=resolved_app_error,
        author_login=normalized_author,
        author_in_skip_authors=in_skip_authors,
        author_is_skipped_dependabot=is_skipped_dependabot,
        applied_personal_fields=applied_personal,
        suppressed_personal_fields=tuple(suppressed_personal),
    )


async def load_and_resolve_effective_settings(
    repo_settings: Settings,
    *,
    repo_full_name: str | None = None,
    default_branch: str = "main",
    author_login: str | None = None,
    workspace_defaults: WorkspaceDefaultsSettings | None = None,
    personal_overrides: Mapping[str, PersonalAuthorOverrides] | None = None,
    workspace_root: Path | None = None,
    allowed_policy_root: Path | None = None,
    github_client: PolicyGitHubClientProtocol | None = None,
    cache: AsyncPolicyBundleCache | None = None,
    include_macroscope_compat: bool = True,
    manual_approvability_trigger: bool = False,
) -> ResolvedEffectiveSettings:
    """Load local + central Policy Repo bundles and resolve full 5-tier effective settings."""
    ws = workspace_defaults if workspace_defaults is not None else repo_settings.workspace
    cascade = await resolve_repository_policy_inheritance(
        repo_settings,
        repo_full_name=repo_full_name,
        default_branch=default_branch,
        workspace_root=workspace_root,
        allowed_policy_root=allowed_policy_root,
        github_client=github_client,
        cache=cache,
        workspace_default_policy_repo=ws.policy_repo,
        workspace_default_policy_ref=ws.policy_ref,
        include_macroscope_compat=include_macroscope_compat,
    )
    return resolve_effective_settings(
        repo_settings,
        workspace_defaults=ws,
        policy_cascade=cascade,
        personal_overrides=personal_overrides,
        author_login=author_login,
        manual_approvability_trigger=manual_approvability_trigger,
    )


def _extract_governed_bulk_fields(item: ResolvedEffectiveSettings) -> dict[str, Any]:
    rev = item.settings.review
    app = item.settings.approvability
    return {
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
        "auto_assign_reviewer": rev.auto_assign_reviewer,
        "summarize_prs_on_github": rev.auto_summarize_prs and rev.post_summary_in_pr_description,
        "skip_dependabot": rev.skip_dependabot,
        "review_cross_repo_prs": rev.review_cross_repo_prs,
        "skip_authors": tuple(rev.skip_authors),
        "skip_labels": tuple(rev.skip_labels),
        "skip_target_branches": tuple(rev.skip_target_branches),
        "always_review_labels": tuple(rev.always_review_labels),
        "release_ref_patterns": tuple(rev.release_ref_patterns),
        "approvability_mode": app.mode,
        "approvability_preview": app.preview,
        "approvability_conclusion": app.conclusion,
        "approvability_min_blocking_severity": app.min_blocking_severity,
        "approvability_auto_rerun": app.auto_rerun,
        "policy_repo": item.effective_policy_repo,
    }


def summarize_multi_repo_governance(
    repositories: Mapping[str, ResolvedEffectiveSettings],
) -> dict[str, BulkFieldSummary]:
    """Compute uniform vs ``Mixed`` field states across a selection of repositories."""
    if not repositories:
        return {}

    ordered_repos = [repositories[name] for name in sorted(repositories)]
    extracted = [_extract_governed_bulk_fields(item) for item in ordered_repos]
    field_names = tuple(extracted[0].keys())

    summaries: dict[str, BulkFieldSummary] = {}
    for field_name in field_names:
        seen_typed: list[tuple[type[Any], Any]] = []
        distinct_vals: list[Any] = []
        for repo_fields in extracted:
            val = repo_fields[field_name]
            typed_marker = (type(val), val)
            if typed_marker not in seen_typed:
                seen_typed.append(typed_marker)
                distinct_vals.append(val)
        is_mixed = len(distinct_vals) > 1
        summaries[field_name] = BulkFieldSummary(
            field_name=field_name,
            is_mixed=is_mixed,
            uniform_value=None if is_mixed else distinct_vals[0],
            distinct_values=tuple(distinct_vals),
        )
    return summaries


__all__ = [
    "DEPENDABOT_LOGINS",
    "BulkFieldSummary",
    "ResolvedEffectiveSettings",
    "SettingOrigin",
    "load_and_resolve_effective_settings",
    "resolve_effective_settings",
    "summarize_multi_repo_governance",
]
