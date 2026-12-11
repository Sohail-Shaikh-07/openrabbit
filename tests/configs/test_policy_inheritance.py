"""Unit and integration tests for Central Policy Repo inheritance (OP-189)."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from configs.policy_inheritance import (
    AsyncPolicyBundleCache,
    PolicyInheritanceError,
    PolicyTemplateContext,
    interpolate_markdown_with_frontmatter,
    interpolate_policy_template,
    load_github_policy_bundle,
    load_local_policy_bundle,
    parse_correctness_markdown,
    parse_ignore_file,
    resolve_policy_cascade,
    resolve_repository_policy_inheritance,
)
from configs.schema import RepositorySettings, ReviewSettings
from configs.settings import Settings
from github_.client import GitHubClient
from github_.models import Repository, RepositoryDirectoryEntry
from review_controls import apply_review_controls


@dataclass
class _StubDiffFile:
    path: str
    changes: int = 4


@dataclass
class _StubPRPayload:
    head_sha: str
    files: list[_StubDiffFile]


def _b64_file_payload(text: str) -> dict[str, Any]:
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return {
        "type": "file",
        "encoding": "base64",
        "size": len(text.encode("utf-8")),
        "content": encoded,
    }


def test_repository_settings_policy_validation_and_explicit_clear() -> None:
    omitted = RepositorySettings()
    assert omitted.policy_repo is None
    assert omitted.policy_inheritance_explicitly_cleared is False

    cleared_null = RepositorySettings.model_validate({"policy_repo": None})
    assert cleared_null.policy_repo is None
    assert cleared_null.policy_inheritance_explicitly_cleared is True

    cleared_none_word = RepositorySettings.model_validate({"policy_repo": "None"})
    assert cleared_none_word.policy_repo is None
    assert cleared_none_word.policy_inheritance_explicitly_cleared is True

    cleared_empty = RepositorySettings.model_validate({"policy_repo": "   "})
    assert cleared_empty.policy_repo is None
    assert cleared_empty.policy_inheritance_explicitly_cleared is True

    configured = RepositorySettings.model_validate(
        {
            "target": "acme/payments",
            "policy_repo": "acme/.openrabbit-policy",
            "policy_ref": "v1.2",
            "policy_vars": {"ServiceTier": "tier-1", "TeamOwner": "@payments-sec"},
        }
    )
    assert configured.policy_repo == "acme/.openrabbit-policy"
    assert configured.policy_inheritance_explicitly_cleared is False

    with pytest.raises(ValidationError, match="owner/repo"):
        RepositorySettings(policy_repo="not-a-repo")

    with pytest.raises(ValidationError, match="not both"):
        RepositorySettings(policy_repo="acme/policy", policy_path="../policy")

    with pytest.raises(ValidationError, match="built-in policy variable"):
        RepositorySettings(policy_vars={"RepoName": "hijack"})

    with pytest.raises(ValidationError, match="newline or NUL"):
        RepositorySettings(policy_vars={"Team": "line1\ninjected"})


def test_template_interpolation_preserves_github_actions_and_prevents_yaml_injection() -> None:
    ctx = PolicyTemplateContext.from_repo_full_name(
        "acme/checkout-api",
        default_branch="release/2026",
        extra_vars={"TeamLabel": "sec: [core] #1"},
    )
    raw = (
        "Repo={{ .RepoName }} Full={{ .RepoFullName }} Owner={{ .Owner }} "
        "Branch={{ .DefaultBranch }} Team={{ .Vars.TeamLabel }} Short={{ .TeamLabel }} "
        "GHA=${{ secrets.DEPLOY_TOKEN }} Unknown={{ .MissingVar }}"
    )
    rendered, warnings = interpolate_policy_template(raw, ctx)
    assert "Repo=checkout-api" in rendered
    assert "Full=acme/checkout-api" in rendered
    assert "Owner=acme" in rendered
    assert "Branch=release/2026" in rendered
    assert "Team=sec: [core] #1" in rendered
    assert "Short=sec: [core] #1" in rendered
    assert "GHA=${{ secrets.DEPLOY_TOKEN }}" in rendered
    assert "Unknown={{ .MissingVar }}" in rendered
    assert warnings == ("unknown_template_variable:MissingVar",)

    md = (
        "---\n"
        'title: "{{ .RepoName }} — {{ .TeamLabel }}"\n'
        "target_branches:\n"
        '  - "{{ .DefaultBranch }}"\n'
        "---\n"
        "Protect `{{ .DefaultBranch }}` in `{{ .RepoFullName }}`.\n"
    )
    rendered_md, md_warnings = interpolate_markdown_with_frontmatter(md, ctx)
    assert md_warnings == ()
    rule = parse_correctness_markdown(
        rendered_md,
        relative_id="branch.md",
        source_path="acme/policy:.openrabbit/correctness/branch.md",
    )
    # `target_branches` is an unknown correctness key (warned, not injected as extra keys)
    assert rule.title == "checkout-api — sec: [core] #1"
    assert "Protect `release/2026` in `acme/checkout-api`." in rule.instructions

    empty_fm = "---\n\n---\n{{ .Owner }} empty frontmatter guidance.\n"
    rendered_empty_fm, empty_fm_warnings = interpolate_markdown_with_frontmatter(empty_fm, ctx)
    assert empty_fm_warnings == ()
    empty_rule = parse_correctness_markdown(
        rendered_empty_fm,
        relative_id="empty_fm.md",
        source_path="acme/policy:.openrabbit/correctness/empty_fm.md",
    )
    assert empty_rule.instructions == "acme empty frontmatter guidance."


def test_parse_ignore_file_and_review_controls_integration() -> None:
    ignore_text = (
        "# Ignore snapshots and vendor tree, except critical golden snapshot\n"
        "vendor/\n"
        "*.snap\n"
        "!src/critical.snap\n"
        "/docs/internal/**\n"
        + r"\#literal-hash.py"
        + "\n"
        + r"\*"
        + "\n"
        + r"foo\?bar\[1\].py"
        + "\n"
        + r"trailing\ "
        + "\n"
    )
    ignore_set = parse_ignore_file(ignore_text)
    assert ignore_set.is_ignored("vendor/lib/foo.py") is True
    assert ignore_set.is_ignored("sub/vendor/bar.py") is True
    assert ignore_set.is_ignored("vendor") is False
    assert ignore_set.is_ignored("sub/vendor") is False
    assert ignore_set.is_ignored("tests/ui.snap") is True
    assert ignore_set.is_ignored("src/critical.snap") is False
    assert ignore_set.is_ignored("docs/internal/roadmap.md") is True
    assert ignore_set.is_ignored("packages/docs/internal/roadmap.md") is False
    assert ignore_set.is_ignored("#literal-hash.py") is True
    assert ignore_set.is_ignored("*") is True
    assert ignore_set.is_ignored("dir/*") is True
    assert ignore_set.is_ignored("foo?bar[1].py") is True
    assert ignore_set.is_ignored("fooXbar1.py") is False
    assert ignore_set.is_ignored("trailing ") is True
    assert ignore_set.is_ignored("trailing") is False
    assert ignore_set.is_ignored("src/service.py") is False

    review_settings = ReviewSettings(ignore_patterns=ignore_set.raw_lines)
    payload = _StubPRPayload(
        head_sha="abc1234",
        files=[
            _StubDiffFile("vendor/pkg.py"),
            _StubDiffFile("tests/button.snap"),
            _StubDiffFile("src/critical.snap"),
            _StubDiffFile("src/app.py"),
        ],
    )
    result = apply_review_controls(payload, review_settings)
    kept_paths = [f.path for f in result.filtered_payload.files]
    assert kept_paths == ["src/critical.snap", "src/app.py"]
    assert {(s.path, s.reason) for s in result.skipped_paths} == {
        ("vendor/pkg.py", "ignore_file"),
        ("tests/button.snap", "ignore_file"),
    }


def test_empty_local_ignore_replaces_entire_policy_ignore_file(tmp_path: Path) -> None:
    policy_dir = tmp_path / "org-policy"
    (policy_dir / ".openrabbit").mkdir(parents=True)
    (policy_dir / ".openrabbit" / "ignore").write_text(
        "migrations/**\n*.pb.go\nservices/{{ .RepoName }}/generated/**\n",
        encoding="utf-8",
    )

    local_without_ignore = tmp_path / "service-a"
    (local_without_ignore / ".openrabbit").mkdir(parents=True)

    ctx = PolicyTemplateContext.from_repo_full_name("acme/service-a")
    policy_bundle = load_local_policy_bundle(policy_dir, origin="policy")
    cascade_inherited = resolve_policy_cascade(
        load_local_policy_bundle(local_without_ignore, origin="local"),
        policy_bundle,
        template_context=ctx,
    )
    assert cascade_inherited.ignore_source == "policy"
    assert cascade_inherited.ignore_set.is_ignored("migrations/001.sql") is True
    assert cascade_inherited.ignore_set.is_ignored("services/service-a/generated/api.py") is True

    # Now create a 0-byte empty `.openrabbit/ignore` in local repo -> MUST replace whole policy ignore!
    (local_without_ignore / ".openrabbit" / "ignore").write_text("", encoding="utf-8")
    cascade_empty_local = resolve_policy_cascade(
        load_local_policy_bundle(local_without_ignore, origin="local"),
        policy_bundle,
        template_context=ctx,
    )
    assert cascade_empty_local.ignore_source == "local"
    assert cascade_empty_local.effective_ignore_text == ""
    assert cascade_empty_local.ignore_set.raw_lines == []
    assert cascade_empty_local.ignore_set.is_ignored("migrations/001.sql") is False

    applied = cascade_empty_local.apply_to_settings(Settings())
    assert applied.review.ignore_patterns == []


def test_relative_subfolder_cascade_for_cras_correctness_and_safe_config(tmp_path: Path) -> None:
    policy_dir = tmp_path / "central-policy"
    (policy_dir / ".openrabbit" / "check-run-agents" / "backend").mkdir(parents=True)
    (policy_dir / ".openrabbit" / "check-run-agents" / "compliance").mkdir(parents=True)
    (policy_dir / ".openrabbit" / "correctness" / "backend").mkdir(parents=True)

    # Policy config includes safe sections + disallowed sections that must be stripped
    (policy_dir / ".openrabbit" / "config.yml").write_text(
        "review:\n"
        "  detection_mode: precise\n"
        "  profile: assertive\n"
        "approvability:\n"
        "  mode: strict\n"
        "  min_blocking_severity: low\n"
        "quality:\n"
        "  enabled: true\n"
        "  tools: [pytest]\n"
        "storage:\n"
        "  sqlite_path: /tmp/evil.db\n",
        encoding="utf-8",
    )
    (policy_dir / ".openrabbit" / "approvability.md").write_text(
        "---\n"
        "mode: strict\n"
        "target_branches:\n"
        '  - "{{ .DefaultBranch }}"\n'
        "---\n"
        "Central approvability policy for {{ .RepoFullName }}.\n",
        encoding="utf-8",
    )
    (policy_dir / ".openrabbit" / "check-run-agents" / "backend" / "sql.md").write_text(
        "---\nname: Central SQL Check\nconclusion: failure\n---\nFlag raw SQL in {{ .RepoName }}.\n",
        encoding="utf-8",
    )
    (policy_dir / ".openrabbit" / "check-run-agents" / "compliance" / "soc2.md").write_text(
        "---\nname: SOC2 Audit ({{ .Owner }})\n---\nEnsure audit logging on {{ .DefaultBranch }}.\n",
        encoding="utf-8",
    )
    (policy_dir / ".openrabbit" / "correctness" / "backend" / "transactions.md").write_text(
        "---\n"
        "title: DB Transactions\n"
        "include:\n"
        '  - "services/{{ .RepoName }}/**/*.py"\n'
        "exclude:\n"
        '  - "services/{{ .RepoName }}/migrations/**"\n'
        "---\n"
        "Wrap multi-table writes in atomic transactions.\n",
        encoding="utf-8",
    )
    (policy_dir / ".openrabbit" / "correctness" / "backend" / "legacy.md").write_text(
        "---\ntitle: Legacy Rule\n---\nCheck legacy endpoints.\n",
        encoding="utf-8",
    )

    # Local repo overrides `backend/sql.md`, disables `backend/legacy.md`, and tweaks `review.profile`
    local_dir = tmp_path / "billing-repo"
    (local_dir / ".openrabbit" / "check-run-agents" / "backend").mkdir(parents=True)
    (local_dir / ".openrabbit" / "correctness" / "backend").mkdir(parents=True)
    (local_dir / ".openrabbit" / "check-run-agents" / "backend" / "sql.md").write_text(
        "---\nname: Billing SQL Check\nconclusion: neutral\n---\nBilling uses parameterized SQLAlchemy.\n",
        encoding="utf-8",
    )
    (local_dir / ".openrabbit" / "correctness" / "backend" / "legacy.md").write_text(
        "---\nenabled: false\n---\n",
        encoding="utf-8",
    )

    ctx = PolicyTemplateContext.from_repo_full_name("acme/billing", default_branch="trunk")
    cascade = resolve_policy_cascade(
        load_local_policy_bundle(local_dir, origin="local"),
        load_local_policy_bundle(policy_dir, origin="policy"),
        template_context=ctx,
    )

    assert "ignored_disallowed_policy_config_section:quality" in cascade.warnings
    assert "ignored_disallowed_policy_config_section:storage" in cascade.warnings

    # Check Run Agents: backend/sql.md comes from local; compliance/soc2.md inherited & templated
    cra_discovery = cascade.discover_check_run_agents()
    assert cra_discovery.errors == ()
    by_rel = {agent.relative_id: agent for agent in cra_discovery.agents}
    assert set(by_rel) == {"backend/sql.md", "compliance/soc2.md"}
    assert by_rel["backend/sql.md"].title == "Billing SQL Check"
    assert by_rel["backend/sql.md"].conclusion == "neutral"
    assert by_rel["compliance/soc2.md"].title == "SOC2 Audit (acme)"
    assert "trunk" in by_rel["compliance/soc2.md"].instructions

    # Approvability inherited & templated
    app_discovery = cascade.discover_approvability()
    assert app_discovery.error is None
    assert app_discovery.policy is not None
    assert app_discovery.policy.mode == "strict"
    assert app_discovery.policy.target_branches == ("trunk",)
    assert "acme/billing" in app_discovery.policy.instructions

    # Settings cascade: local `profile="chill"` overrides policy `assertive`, inherits `precise` & `strict`,
    # and disallowed `quality`/`storage` from policy are NOT applied!
    local_settings = Settings.model_validate({"review": {"profile": "chill"}})
    effective_settings = cascade.apply_to_settings(local_settings)
    assert effective_settings.review.profile == "chill"
    assert effective_settings.review.detection_mode == "precise"
    assert effective_settings.approvability.mode == "strict"
    assert effective_settings.approvability.min_blocking_severity == "low"
    assert effective_settings.quality.enabled is False
    assert effective_settings.storage.sqlite_path is None

    # Correctness rule `legacy.md` was disabled by local override; `transactions.md` active with exclude
    assert len(effective_settings.review.path_instructions) == 1
    pi = effective_settings.review.path_instructions[0]
    assert pi.path == "services/billing/**/*.py"
    assert pi.exclude == ["services/billing/migrations/**"]

    # Verify exclude works in apply_review_controls
    migr_only = _StubPRPayload("sha1", [_StubDiffFile("services/billing/migrations/001.py")])
    assert (
        apply_review_controls(
            migr_only, effective_settings.review
        ).filtered_payload.openrabbit_path_instructions
        == []
    )

    svc_file = _StubPRPayload("sha1", [_StubDiffFile("services/billing/charge.py")])
    matched = apply_review_controls(
        svc_file, effective_settings.review
    ).filtered_payload.openrabbit_path_instructions
    assert len(matched) == 1
    assert "DB Transactions" in matched[0].instructions


def test_broken_local_override_fails_closed_without_policy_fallback(tmp_path: Path) -> None:
    policy_dir = tmp_path / "policy"
    (policy_dir / ".openrabbit" / "check-run-agents").mkdir(parents=True)
    (policy_dir / ".openrabbit" / "approvability.md").write_text(
        "---\nmode: permissive\n---\nAllow safe changes.\n",
        encoding="utf-8",
    )
    (policy_dir / ".openrabbit" / "check-run-agents" / "auth.md").write_text(
        "---\nname: Policy Auth\n---\nCheck auth tokens.\n",
        encoding="utf-8",
    )

    local_dir = tmp_path / "local"
    (local_dir / ".openrabbit" / "check-run-agents").mkdir(parents=True)
    # Malformed YAML frontmatter in local overrides
    (local_dir / ".openrabbit" / "approvability.md").write_text(
        "---\nmode: [unclosed\n---\nBroken.\n",
        encoding="utf-8",
    )
    (local_dir / ".openrabbit" / "check-run-agents" / "auth.md").write_text(
        "---\nconclusion: invalid_value\n---\nBroken CRA.\n",
        encoding="utf-8",
    )

    cascade = resolve_policy_cascade(
        load_local_policy_bundle(local_dir, origin="local"),
        load_local_policy_bundle(policy_dir, origin="policy"),
        template_context=PolicyTemplateContext.from_repo_full_name("acme/app"),
    )
    app_res = cascade.discover_approvability()
    assert app_res.policy is None
    assert app_res.error is not None

    cra_res = cascade.discover_check_run_agents()
    assert cra_res.agents == ()
    assert len(cra_res.errors) == 1
    assert cra_res.errors[0][0] == ".openrabbit/check-run-agents/auth.md"


class _FakePolicyGitHubClient:
    """Deterministic fake GitHub client recording call counts for cache/cascade tests."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.fail_repo = False
        self.dirs: dict[str, list[RepositoryDirectoryEntry]] = {
            "": [
                RepositoryDirectoryEntry(
                    type="dir",
                    name=".openrabbit",
                    path=".openrabbit",
                ),
            ],
            ".openrabbit": [
                RepositoryDirectoryEntry(
                    type="file",
                    name="ignore",
                    path=".openrabbit/ignore",
                    size=32,
                ),
                RepositoryDirectoryEntry(
                    type="file",
                    name="approvability.md",
                    path=".openrabbit/approvability.md",
                    size=80,
                ),
                RepositoryDirectoryEntry(
                    type="dir",
                    name="check-run-agents",
                    path=".openrabbit/check-run-agents",
                ),
            ],
            ".openrabbit/check-run-agents": [
                RepositoryDirectoryEntry(
                    type="file",
                    name="sec.md",
                    path=".openrabbit/check-run-agents/sec.md",
                    size=90,
                ),
            ],
        }
        self.files: dict[str, str] = {
            ".openrabbit/ignore": "generated/{{ .RepoName }}/**\n",
            ".openrabbit/approvability.md": "---\npreview: true\n---\nPolicy for {{ .RepoFullName }}.\n",
            ".openrabbit/check-run-agents/sec.md": "---\nname: Security ({{ .RepoName }})\n---\nAudit secrets.\n",
        }

    async def get_repository(self, owner: str, repo: str) -> Repository:
        self.calls.append(("get_repository", f"{owner}/{repo}", None))
        if self.fail_repo:
            from github_.client import GitHubAPIError

            raise GitHubAPIError(404, "Not Found")
        return Repository(
            id=1,
            name=repo,
            full_name=f"{owner}/{repo}",
            default_branch="main",
            private=True,
        )

    async def list_directory_contents(
        self,
        owner: str,
        repo: str,
        path: str,
        *,
        ref: str | None = None,
    ) -> list[RepositoryDirectoryEntry]:
        await asyncio.sleep(0.01)
        self.calls.append(("list_dir", path, ref))
        if path not in self.dirs:
            from github_.client import GitHubAPIError

            raise GitHubAPIError(404, "Not Found")
        return self.dirs[path]

    async def get_file_text(
        self,
        owner: str,
        repo: str,
        path: str,
        ref: str,
        *,
        max_bytes: int,
    ) -> str:
        self.calls.append(("get_file", path, ref))
        return self.files[path]


@pytest.mark.asyncio
async def test_remote_github_loader_ttl_cache_stampede_and_explicit_clear(tmp_path: Path) -> None:
    fake_gh = _FakePolicyGitHubClient()
    now = [100.0]
    cache = AsyncPolicyBundleCache(ttl_seconds=60.0, max_entries=4, clock=lambda: now[0])

    # Concurrent requests for the same policy repo share one single load (stampede protection)
    b1, b2, b3 = await asyncio.gather(
        cache.get_or_load(fake_gh, "acme/policy"),
        cache.get_or_load(fake_gh, "ACME/policy"),
        cache.get_or_load(fake_gh, "acme/policy"),
    )
    assert b1 is b2 is b3
    initial_call_count = len(fake_gh.calls)
    assert initial_call_count > 0

    # Advancing clock within TTL hits cache without calling GitHub
    now[0] = 130.0
    b4 = await cache.get_or_load(fake_gh, "acme/policy")
    assert b4 is b1
    assert len(fake_gh.calls) == initial_call_count

    # Advancing past TTL reloads from GitHub
    now[0] = 165.0
    await cache.get_or_load(fake_gh, "acme/policy")
    assert len(fake_gh.calls) > initial_call_count

    # High-level resolver inherits workspace default when repo didn't touch policy_repo
    local_ws = tmp_path / "svc"
    local_ws.mkdir()
    default_settings = Settings.model_validate({"repository": {"target": "acme/orders"}})
    inherited = await resolve_repository_policy_inheritance(
        default_settings,
        workspace_root=local_ws,
        github_client=fake_gh,
        cache=cache,
        workspace_default_policy_repo="acme/policy",
    )
    assert inherited.policy_applied is True
    assert inherited.ignore_set.is_ignored("generated/orders/model.py") is True

    # Explicitly clearing `policy_repo: None` MUST NOT restore `workspace_default_policy_repo`!
    cleared_settings = Settings.model_validate(
        {"repository": {"target": "acme/orders", "policy_repo": None}}
    )
    cleared_cascade = await resolve_repository_policy_inheritance(
        cleared_settings,
        workspace_root=local_ws,
        github_client=fake_gh,
        cache=cache,
        workspace_default_policy_repo="acme/policy",
    )
    assert cleared_cascade.policy_applied is False
    assert cleared_cascade.policy_source is None

    # Missing/inaccessible remote policy repo fails closed with PolicyInheritanceError
    cache.invalidate("acme/policy")
    fake_gh.fail_repo = True
    with pytest.raises(PolicyInheritanceError, match="Unable to load Policy Repo"):
        await load_github_policy_bundle(fake_gh, "acme/policy")


@pytest.mark.asyncio
async def test_github_client_list_directory_contents_and_symlink_fail_closed() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/policy":
            return httpx.Response(
                200,
                json={
                    "id": 99,
                    "name": "policy",
                    "full_name": "acme/policy",
                    "default_branch": "main",
                    "private": True,
                },
            )
        if path == "/repos/acme/policy/contents":
            return httpx.Response(
                200,
                json=[{"type": "dir", "name": ".openrabbit", "path": ".openrabbit", "size": 0}],
            )
        if path == "/repos/acme/policy/contents/.openrabbit":
            return httpx.Response(
                200,
                json=[
                    {
                        "type": "symlink",
                        "name": "approvability.md",
                        "path": ".openrabbit/approvability.md",
                        "size": 12,
                    },
                    {
                        "type": "file",
                        "name": "config.yml",
                        "path": ".openrabbit/config.yml",
                        "size": 30,
                    },
                ],
            )
        if path == "/repos/acme/policy/contents/.openrabbit/config.yml":
            return httpx.Response(200, json=_b64_file_payload("review:\n  style: true\n"))
        return httpx.Response(404, json={"message": "Not Found"})

    transport = httpx.MockTransport(_handler)
    async with GitHubClient(token="ghs_test", transport=transport) as gh:
        bundle = await load_github_policy_bundle(gh, "acme/policy")

    assert bundle.config_file is not None
    assert bundle.approvability_file is None
    assert bundle.approvability_error == (
        "acme/policy@main:.openrabbit/approvability.md",
        "unsupported_git_entry_type:symlink",
    )


def test_invalid_inherited_policy_config_raises_policy_inheritance_error_and_preserves_ignore_order(
    tmp_path: Path,
) -> None:
    bad_policy = tmp_path / "bad-policy"
    (bad_policy / ".openrabbit").mkdir(parents=True)
    (bad_policy / ".openrabbit" / "config.yml").write_text(
        "review:\n  detection_mode: not-a-valid-mode\n",
        encoding="utf-8",
    )
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    bad_cascade = resolve_policy_cascade(
        load_local_policy_bundle(local_dir, origin="local"),
        load_local_policy_bundle(bad_policy, origin="policy"),
        template_context=PolicyTemplateContext.from_repo_full_name("acme/app"),
    )
    assert bad_cascade.has_errors is True
    assert bad_cascade.config_error is not None
    assert "Invalid inherited policy config" in bad_cascade.config_error[1]
    with pytest.raises(PolicyInheritanceError, match="Cannot apply policy config with error"):
        bad_cascade.apply_to_settings(Settings())

    ordered_policy = tmp_path / "ordered-policy"
    (ordered_policy / ".openrabbit").mkdir(parents=True)
    (ordered_policy / ".openrabbit" / "ignore").write_text(
        "*.py\n!important.py\n*.py\n",
        encoding="utf-8",
    )
    cascade = resolve_policy_cascade(
        load_local_policy_bundle(local_dir, origin="local"),
        load_local_policy_bundle(ordered_policy, origin="policy"),
        template_context=PolicyTemplateContext.from_repo_full_name("acme/app"),
    )
    applied = cascade.apply_to_settings(Settings())
    assert applied.review.ignore_patterns == ["*.py", "!important.py", "*.py"]
    result = apply_review_controls(
        _StubPRPayload("sha1", [_StubDiffFile("important.py")]),
        applied.review,
    )
    assert result.filtered_payload.files == []
    assert result.skipped_paths[0].reason == "ignore_file"


@pytest.mark.asyncio
async def test_policy_path_rejects_traversal_outside_workspace_and_broken_correctness_blocks_apply(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside-policy"
    (outside / ".openrabbit").mkdir(parents=True)

    traversal_settings = Settings.model_validate(
        {"repository": {"target": "acme/svc", "policy_path": "../outside-policy"}}
    )
    with pytest.raises(PolicyInheritanceError, match="relative path inside the workspace"):
        await resolve_repository_policy_inheritance(traversal_settings, workspace_root=ws)

    tilde_settings = Settings.model_validate(
        {"repository": {"target": "acme/svc", "policy_path": "~/outside-policy"}}
    )
    with pytest.raises(PolicyInheritanceError, match="home-directory expansion"):
        await resolve_repository_policy_inheritance(tilde_settings, workspace_root=ws)

    # Broken correctness markdown must fail closed in apply_to_settings()
    (ws / ".openrabbit" / "correctness").mkdir(parents=True)
    (ws / ".openrabbit" / "correctness" / "broken.md").write_text(
        "---\nenabled: not-a-bool\n---\nBad rule.\n",
        encoding="utf-8",
    )
    broken_cascade = resolve_policy_cascade(load_local_policy_bundle(ws, origin="local"))
    assert broken_cascade.correctness_errors
    with pytest.raises(PolicyInheritanceError, match="Cannot apply policy correctness rules"):
        broken_cascade.apply_to_settings(Settings())
