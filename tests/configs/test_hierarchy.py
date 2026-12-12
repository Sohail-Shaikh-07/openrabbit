"""Unit and integration tests for the 5-tier hierarchical settings resolver (OP-190)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from configs.hierarchy import (
    load_and_resolve_effective_settings,
    resolve_effective_settings,
    summarize_multi_repo_governance,
)
from configs.policy_inheritance import (
    PolicyInheritanceError,
    PolicyTemplateContext,
    load_local_policy_bundle,
    resolve_policy_cascade,
)
from configs.schema import (
    ApprovabilitySettings,
    PersonalAuthorOverrides,
    RepositorySettings,
    ReviewSettings,
    WorkspaceDefaultsSettings,
)
from configs.settings import Settings
from review_controls.approvability import parse_approvability_markdown


def test_personal_and_workspace_schema_validation() -> None:
    prefs = PersonalAuthorOverrides.model_validate(
        {
            "correctness": "ALWAYS_ON",
            "check_run_agents": "always_on",
            "detection_mode": "ULTRA",
            "min_comment_severity": "HIGH",
            "review_draft_prs": True,
            "auto_merge_fix_prs": False,
            "summarize_prs_on_github": "always_on",
        }
    )
    assert prefs.correctness == "automatic"
    assert prefs.check_run_agents == "always"
    assert prefs.detection_mode == "ultra"
    assert prefs.min_comment_severity == "high"
    assert prefs.review_draft_prs == "on"
    assert prefs.auto_merge_fix_prs == "off"
    assert prefs.summarize_prs_on_github == "on"

    ws = WorkspaceDefaultsSettings.model_validate(
        {
            "policy_repo": "acme/.openrabbit-policy",
            "review": {
                "skip_authors": ["  my-bot[bot] ", "my-bot[bot]", "kayvz"],
                "release_ref_patterns": ["v*", "release/*"],
            },
            "personal_overrides": {"Alice": {"detection_mode": "precise"}},
        }
    )
    assert ws.review.skip_authors == ["my-bot[bot]", "kayvz"]
    assert "alice" in ws.personal_overrides

    with pytest.raises(ValidationError, match="Duplicate case-insensitive GitHub login"):
        WorkspaceDefaultsSettings.model_validate(
            {
                "personal_overrides": {
                    "Alice": {"detection_mode": "precise"},
                    "alice": {"detection_mode": "budget"},
                }
            }
        )

    with pytest.raises(ValidationError, match="newline or NUL"):
        ReviewSettings(skip_labels=["bad\nlabel"])


def test_five_tier_precedence_and_provenance(tmp_path: Path) -> None:
    policy_dir = tmp_path / "org-policy"
    (policy_dir / ".openrabbit" / "correctness").mkdir(parents=True)
    (policy_dir / ".openrabbit" / "config.yml").write_text(
        "review:\n"
        "  detection_mode: precise\n"
        "  min_comment_severity: medium\n"
        "  max_file_size_kb: 512\n"
        "approvability:\n"
        "  mode: strict\n"
        "  preview: false\n",
        encoding="utf-8",
    )
    (policy_dir / ".openrabbit" / "ignore").write_text("vendor/\n", encoding="utf-8")
    (policy_dir / ".openrabbit" / "correctness" / "sql.md").write_text(
        "---\ntitle: SQL Rule\n---\nParameterize SQL in {{ .RepoName }}.\n",
        encoding="utf-8",
    )
    (policy_dir / ".openrabbit" / "approvability.md").write_text(
        "---\npreview: true\nconclusion: failure\n---\nRequire tests in {{ .RepoFullName }}.\n",
        encoding="utf-8",
    )

    local_dir = tmp_path / "checkout"
    (local_dir / ".openrabbit").mkdir(parents=True)

    cascade = resolve_policy_cascade(
        load_local_policy_bundle(local_dir, origin="local"),
        load_local_policy_bundle(policy_dir, origin="policy"),
        template_context=PolicyTemplateContext.from_repo_full_name("acme/checkout"),
    )

    ws = WorkspaceDefaultsSettings(
        policy_repo="acme/org-policy",
        review=ReviewSettings(
            detection_mode="budget",
            min_comment_severity="low",
            max_automatic_reviews_per_pr=3,
            review_draft_prs=False,
        ),
        approvability=ApprovabilitySettings(
            mode="permissive",
            min_blocking_severity="high",
        ),
        personal_overrides={
            "alice": PersonalAuthorOverrides(
                detection_mode="ultra",
                review_draft_prs="on",
                auto_merge_fix_prs="on",
                summarize_prs_on_github="off",
            )
        },
    )

    # Local repo overrides `min_comment_severity` to "high", leaving `detection_mode` to inherit
    # `precise` from Policy Repo (which is then overridden to `ultra` for author `Alice`!)
    local_settings = Settings(
        review=ReviewSettings(min_comment_severity="high"),
        approvability=ApprovabilitySettings(preview=False, conclusion="neutral"),
    )

    resolved = resolve_effective_settings(
        local_settings,
        workspace_defaults=ws,
        policy_cascade=cascade,
        author_login="  Alice ",
    )

    rev = resolved.settings.review
    app = resolved.settings.approvability

    # Built-in default untouched across all layers
    assert rev.auto_assign_reviewer is False
    assert resolved.origin_for("review.auto_assign_reviewer") == "builtin_default"

    # Workspace default wins when untouched by Policy Repo, Local Repo, and Personal
    assert rev.max_automatic_reviews_per_pr == 3
    assert resolved.origin_for("review.max_automatic_reviews_per_pr") == "workspace_default"
    assert app.min_blocking_severity == "high"
    assert resolved.origin_for("approvability.min_blocking_severity") == "workspace_default"
    assert resolved.effective_policy_repo == "acme/org-policy"
    assert resolved.origin_for("repository.policy_repo") == "workspace_default"

    # Policy Repo overrides Workspace Default
    assert rev.max_file_size_kb == 512
    assert resolved.origin_for("review.max_file_size_kb") == "policy_repo"
    assert rev.ignore_patterns == ["vendor/"]
    assert resolved.origin_for("review.ignore_patterns") == "policy_repo"
    assert len(rev.path_instructions) == 1
    assert "Parameterize SQL in checkout." in rev.path_instructions[0].instructions
    assert resolved.origin_for("review.path_instructions") == "policy_repo"
    assert app.mode == "strict"
    assert resolved.origin_for("approvability.mode") == "policy_repo"

    # Local Repo overrides Policy Repo & Workspace Default
    assert rev.min_comment_severity == "high"
    assert resolved.origin_for("review.min_comment_severity") == "local_repo"

    # Approvability frontmatter ALWAYS overrides Local Repo & Workspace Default
    assert app.preview is True
    assert app.conclusion == "failure"
    assert resolved.origin_for("approvability.preview") == "approvability_frontmatter"
    assert resolved.origin_for("approvability.conclusion") == "approvability_frontmatter"
    assert resolved.effective_approvability_policy is not None
    assert resolved.effective_approvability_policy.preview is True

    # Personal Author Override wins for author-scoped review preferences
    assert rev.detection_mode == "ultra"
    assert resolved.origin_for("review.detection_mode") == "personal_override"
    assert rev.review_draft_prs is True
    assert resolved.origin_for("review.review_draft_prs") == "personal_override"
    assert rev.auto_merge_fix_prs is True
    assert resolved.origin_for("review.auto_merge_fix_prs") == "personal_override"
    assert rev.auto_summarize_prs is False
    assert rev.post_summary_in_pr_description is False


def test_skip_authors_and_dependabot_override_personal_settings() -> None:
    repo_settings = Settings(
        review=ReviewSettings(
            correctness_invocation="automatic",
            check_run_agents_invocation="always",
            skip_authors=["Release-Bot[bot]", "kayvz"],
            skip_dependabot=True,
        )
    )
    personal = {
        "kayvz": PersonalAuthorOverrides(
            correctness="automatic",
            check_run_agents="always",
            review_draft_prs="on",
            detection_mode="precise",
        ),
        "dependabot[bot]": PersonalAuthorOverrides(
            correctness="automatic",
            review_draft_prs="on",
        ),
    }

    skipped_human = resolve_effective_settings(
        repo_settings,
        personal_overrides=personal,
        author_login="Kayvz",
    )
    assert skipped_human.author_in_skip_authors is True
    assert skipped_human.automatic_reviews_suppressed_for_author is True
    assert skipped_human.settings.review.correctness_invocation == "manual"
    assert skipped_human.settings.review.check_run_agents_invocation == "manual"
    assert skipped_human.origin_for("review.correctness_invocation") == "repo_skip_authors_clamp"
    assert skipped_human.settings.review.review_draft_prs is False
    assert skipped_human.suppressed_personal_fields == (
        "correctness",
        "check_run_agents",
        "review_draft_prs",
    )
    # Manual `@openrabbit review` still honors non-trigger detection_mode preference
    assert skipped_human.settings.review.detection_mode == "precise"

    # When repo already set `correctness_invocation="off"`, `skip_authors` must NOT upgrade it to "manual"
    off_repo = Settings(
        review=ReviewSettings(
            correctness_invocation="off",
            skip_authors=["kayvz"],
        )
    )
    skipped_off = resolve_effective_settings(off_repo, author_login="kayvz")
    assert skipped_off.settings.review.correctness_invocation == "off"

    # Dependabot skip suppresses automatic trigger overrides while preserving `correctness_invocation`
    # for `Always Review` label evaluation in eligibility checks
    dep_res = resolve_effective_settings(
        repo_settings,
        personal_overrides=personal,
        author_login="dependabot[bot]",
    )
    assert dep_res.author_is_skipped_dependabot is True
    assert dep_res.automatic_reviews_suppressed_for_author is True
    assert dep_res.settings.review.correctness_invocation == "automatic"
    assert dep_res.settings.review.review_draft_prs is False
    assert "review_draft_prs" in dep_res.suppressed_personal_fields


@pytest.mark.asyncio
async def test_explicit_policy_clear_blocks_workspace_policy_fallback_and_broken_policy_fails_closed(
    tmp_path: Path,
) -> None:
    policy_dir = tmp_path / "ws" / "shared-policy"
    (policy_dir / ".openrabbit").mkdir(parents=True)
    (policy_dir / ".openrabbit" / "config.yml").write_text(
        "review:\n  detection_mode: ultra\n",
        encoding="utf-8",
    )
    repo_dir = tmp_path / "ws" / "app"
    repo_dir.mkdir(parents=True)

    ws = WorkspaceDefaultsSettings(
        policy_repo="acme/ws-default-policy",
        review=ReviewSettings(detection_mode="budget"),
    )

    # Explicit clear (`policy_repo=None`) must NOT call GitHub for `acme/ws-default-policy`
    cleared_repo = Settings(
        repository=RepositorySettings.model_validate({"target": "acme/app", "policy_repo": None})
    )
    resolved_cleared = await load_and_resolve_effective_settings(
        cleared_repo,
        workspace_defaults=ws,
        workspace_root=repo_dir,
        github_client=None,
    )
    assert resolved_cleared.effective_policy_repo is None
    assert resolved_cleared.origin_for("repository.policy_repo") == "local_repo"
    assert resolved_cleared.settings.review.detection_mode == "budget"

    # Broken approvability.md fails closed (`effective_approvability_policy is None`, `approvability_error` set)
    (repo_dir / ".openrabbit").mkdir()
    (repo_dir / ".openrabbit" / "approvability.md").write_text(
        "---\nmode: invalid_mode\n---\nBroken.\n",
        encoding="utf-8",
    )
    broken_app = await load_and_resolve_effective_settings(
        cleared_repo,
        workspace_defaults=ws,
        workspace_root=repo_dir,
    )
    assert broken_app.effective_approvability_policy is None
    assert broken_app.approvability_error is not None

    # Broken correctness rule fails closed with PolicyInheritanceError
    (repo_dir / ".openrabbit" / "correctness").mkdir()
    (repo_dir / ".openrabbit" / "correctness" / "bad.md").write_text(
        "---\nenabled: 123\n---\nBad.\n",
        encoding="utf-8",
    )
    with pytest.raises(PolicyInheritanceError):
        await load_and_resolve_effective_settings(
            cleared_repo,
            workspace_defaults=ws,
            workspace_root=repo_dir,
        )


def test_summarize_multi_repo_governance_uniform_vs_mixed_badges() -> None:
    md_strict = parse_approvability_markdown(
        "---\nmode: strict\npreview: true\n---\nStrict policy.\n"
    )
    repo_a = resolve_effective_settings(
        Settings(
            repository=RepositorySettings(policy_repo="acme/policy"),
            review=ReviewSettings(
                correctness_invocation="automatic",
                detection_mode="precise",
                max_automatic_reviews_per_pr=1,
            ),
        ),
        approvability_policy=md_strict,
    )
    repo_b = resolve_effective_settings(
        Settings(
            repository=RepositorySettings(policy_repo="acme/policy"),
            review=ReviewSettings(
                correctness_invocation="manual",
                detection_mode="precise",
                max_automatic_reviews_per_pr=3,
            ),
        )
    )

    summary = summarize_multi_repo_governance(
        {
            "acme/service-a": repo_a,
            "acme/service-b": repo_b,
        }
    )

    assert summary["detection_mode"].is_mixed is False
    assert summary["detection_mode"].uniform_value == "precise"
    assert summary["policy_repo"].is_mixed is False
    assert summary["policy_repo"].uniform_value == "acme/policy"

    assert summary["correctness_invocation"].is_mixed is True
    assert summary["correctness_invocation"].uniform_value is None
    assert summary["correctness_invocation"].distinct_values == ("automatic", "manual")

    assert summary["approvability_mode"].is_mixed is True
    assert summary["approvability_mode"].distinct_values == ("strict", "permissive")

    assert summary["approvability_preview"].is_mixed is True
    assert summary["approvability_preview"].distinct_values == (True, False)

    assert summarize_multi_repo_governance({}) == {}
