"""Tests for Markdown Check Run Agents parser, scope filter, and executor (OP-186)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from agents.llm import LLMClient
from agents.models import Severity
from configs import ModelSettings, Settings
from github_ import (
    GitHubCheckRunPublisher,
    GitHubClient,
    Label,
    PullRequest,
    PullRequestFile,
    PullRequestPayload,
    parse_patch,
)
from github_.pr import ParsedFile
from review_controls.check_run_agents import (
    MAX_CHECK_RUN_AGENT_BYTES,
    CheckRunAgentExecutor,
    CheckRunAgentParseError,
    MarkdownCheckRunAgent,
    discover_check_run_agents,
    evaluate_check_run_agent_scope,
    load_check_run_agents_from_mappings,
    parse_check_run_agent_markdown,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class _StubLLMClient(LLMClient):
    def __init__(self, response: str | Exception) -> None:
        self._response = response
        self.prompts: list[str] = []

    async def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def _make_pr_payload(
    files: list[tuple[str, str]],
    *,
    author: str = "alice",
    draft: bool = False,
    base_ref: str = "main",
    labels: list[str] | None = None,
) -> PullRequestPayload:
    pr = PullRequest.model_validate(
        {
            "number": 77,
            "title": "Add migration and API endpoint",
            "state": "open",
            "draft": draft,
            "user": {"login": author, "id": 1},
            "head": {"ref": "feat/mig", "sha": "c" * 40, "label": f"{author}:feat/mig"},
            "base": {"ref": base_ref, "sha": "d" * 40, "label": f"o:{base_ref}"},
            "created_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
            "labels": [Label(name=name).model_dump() for name in (labels or [])],
        }
    )
    parsed_files: list[ParsedFile] = []
    for filename, patch in files:
        raw_file = PullRequestFile(
            filename=filename,
            status="modified",
            additions=3,
            deletions=0,
            changes=3,
            patch=patch or None,
        )
        parsed_files.append(
            ParsedFile(
                file=raw_file,
                hunks=parse_patch(patch) if patch else [],
            )
        )
    return PullRequestPayload(
        pull_request=pr,
        files=parsed_files,
        commits=[],
        linked_issues=[],
    )


def test_discovers_openrabbit_repository_own_macroscope_check_run_agents() -> None:
    discovered = discover_check_run_agents(REPO_ROOT)
    assert discovered.errors == ()
    assert len(discovered.agents) >= 3
    by_rel = {agent.relative_id: agent for agent in discovered.agents}
    assert "architecture-and-typing.md" in by_rel
    assert "security-and-secrets.md" in by_rel
    assert "tests-and-docs.md" in by_rel

    sec = by_rel["security-and-secrets.md"]
    assert sec.title == "OpenRabbit Security & Secrets Check"
    assert sec.conclusion == "failure"
    assert sec.source_namespace == "macroscope"
    assert "src/**" in sec.include
    assert "tests/**" in sec.exclude
    assert sec.max_budget_per_run == 1.5
    assert "browse_code" in sec.tools


def test_openrabbit_overrides_macroscope_relative_paths_and_disambiguates_titles(
    tmp_path: Path,
) -> None:
    or_dir = tmp_path / ".openrabbit" / "check-run-agents"
    ms_dir = tmp_path / ".macroscope" / "check-run-agents"
    (or_dir / "db").mkdir(parents=True)
    (ms_dir / "db").mkdir(parents=True)
    (or_dir / "api").mkdir(parents=True)

    (or_dir / "db" / "migrations.md").write_text(
        "---\nname: Migration Safety\nconclusion: failure\n---\nRequire concurrent indexes.\n",
        encoding="utf-8",
    )
    (ms_dir / "db" / "migrations.md").write_text(
        "---\ntitle: Legacy Migration Check\nconclusion: neutral\n---\nOld rule.\n",
        encoding="utf-8",
    )
    (ms_dir / "legacy-only.md").write_text(
        "---\nconclusion: neutral\n---\nCheck legacy module boundaries.\n",
        encoding="utf-8",
    )
    # Duplicate title in another subfolder gets disambiguated cleanly.
    (or_dir / "api" / "migrations.md").write_text(
        "---\nname: Migration Safety\n---\nVerify API schema version compatibility.\n",
        encoding="utf-8",
    )
    # Malformed `.openrabbit/` override must NOT silently fall back to `.macroscope/`.
    (or_dir / "broken.md").write_text("---\nconclusion: invalid_value\n---\nBody", encoding="utf-8")
    (ms_dir / "broken.md").write_text("---\nconclusion: neutral\n---\nFallback", encoding="utf-8")

    res = discover_check_run_agents(tmp_path)
    assert len(res.errors) == 1
    assert res.errors[0][0] == ".openrabbit/check-run-agents/broken.md"

    by_rel = {a.relative_id: a for a in res.agents}
    assert set(by_rel) == {"api/migrations.md", "db/migrations.md", "legacy-only.md"}
    assert by_rel["db/migrations.md"].source_namespace == "openrabbit"
    assert by_rel["db/migrations.md"].conclusion == "failure"
    assert by_rel["db/migrations.md"].title == "Migration Safety (db/migrations)"
    assert by_rel["api/migrations.md"].title == "Migration Safety (api/migrations)"
    assert by_rel["legacy-only.md"].title == "Legacy Only"


def test_parse_validation_errors_unknown_warnings_and_mapping_loader() -> None:
    parsed = parse_check_run_agent_markdown(
        "---\n"
        "name: API Contract\n"
        "detection_mode: precise\n"
        "input: changed_lines\n"
        "min_severity: medium\n"
        "futureVendorFlag: true\n"
        "---\n"
        "Ensure all FastAPI routes declare response_model.\n",
        relative_id="api/contract.md",
    )
    assert parsed.detection_mode == "precise"
    assert parsed.input_mode == "changed_lines"
    assert parsed.min_severity == Severity.medium
    assert parsed.warnings == ("unknown_frontmatter_key:futureVendorFlag",)

    with pytest.raises(CheckRunAgentParseError, match="exceeds"):
        parse_check_run_agent_markdown(
            "a" * (MAX_CHECK_RUN_AGENT_BYTES + 10),
            relative_id="huge.md",
        )

    with pytest.raises(CheckRunAgentParseError, match="not both"):
        parse_check_run_agent_markdown(
            "---\nname: A\ntitle: B\n---\nBody",
            relative_id="dup.md",
        )

    with pytest.raises(CheckRunAgentParseError, match="no Markdown instructions"):
        parse_check_run_agent_markdown("---\nname: Empty\n---\n   \n", relative_id="empty.md")

    with pytest.raises(CheckRunAgentParseError, match="Invalid Check Run Agent relative path"):
        parse_check_run_agent_markdown("Rule body", relative_id="../escape.md")

    mapped = load_check_run_agents_from_mappings(
        {"../bad.md": "Rule", "good.md": "Check error handling."},
        {"good.md": "Overridden", "extra.md": "Check logging."},
    )
    assert [a.relative_id for a in mapped.agents] == ["extra.md", "good.md"]
    assert len(mapped.errors) == 1
    assert mapped.errors[0][1] == "invalid_relative_path"


def test_scope_evaluation_globs_authors_labels_drafts_and_branches() -> None:
    defn = parse_check_run_agent_markdown(
        "---\n"
        "name: Migration Check\n"
        "include: ['migrations/**', 'docs/']\n"
        "exclude: ['**/*.bak']\n"
        "skipAuthors: ['dependabot[bot]']\n"
        "skipLabels: ['skip-checks']\n"
        "alwaysReviewLabels: ['always-review']\n"
        "targetBranches: ['main', 'release/*']\n"
        "skipTargetBranches: ['release/legacy']\n"
        "reviewDrafts: false\n"
        "---\n"
        "Verify safe schema migrations.\n",
        relative_id="migrations.md",
    )
    patch = "@@ -1,1 +1,2 @@\n SELECT 1;\n+ALTER TABLE users DROP COLUMN legacy;\n"

    # 1. Matching file on `release/2.2` succeeds, excluding `.bak` and unmatched `src/app.py`.
    payload = _make_pr_payload(
        [
            ("migrations/001_drop.sql", patch),
            ("migrations/001_drop.sql.bak", patch),
            ("docs/guide.md", patch),
            ("src/app.py", patch),
        ],
        base_ref="release/2.2",
    )
    decision = evaluate_check_run_agent_scope(defn, payload)
    assert decision.eligible is True
    assert [f.path for f in decision.matched_files] == [
        "migrations/001_drop.sql",
        "docs/guide.md",
    ]

    # 2. Draft PR is skipped unless `always-review` label is present.
    draft_payload = _make_pr_payload([("migrations/001.sql", patch)], draft=True)
    assert evaluate_check_run_agent_scope(defn, draft_payload).reason == "draft_pr_skipped"

    forced_draft = _make_pr_payload(
        [("migrations/001.sql", patch)],
        draft=True,
        labels=["always-review", "skip-checks"],
    )
    assert evaluate_check_run_agent_scope(defn, forced_draft).eligible is True

    # 3. `skipAuthors` overrides `always-review` label (Macroscope parity).
    bot_pr = _make_pr_payload(
        [("migrations/001.sql", patch)],
        author="Dependabot[bot]",
        labels=["always-review"],
    )
    assert evaluate_check_run_agent_scope(defn, bot_pr).reason == "skipped_by_author"

    # 4. Target branch filters.
    legacy_branch = _make_pr_payload(
        [("migrations/001.sql", patch)],
        base_ref="release/legacy",
    )
    assert evaluate_check_run_agent_scope(defn, legacy_branch).reason == "skipped_by_target_branch"

    feature_base = _make_pr_payload([("migrations/001.sql", patch)], base_ref="develop")
    assert evaluate_check_run_agent_scope(defn, feature_base).reason == "target_branch_not_matched"


@pytest.mark.asyncio
async def test_executor_runs_concurrently_grounds_findings_handles_required_skips_budgets_and_errors() -> (
    None
):
    mig_agent = parse_check_run_agent_markdown(
        "---\n"
        "name: Migration Safety\n"
        "include: ['migrations/**']\n"
        "conclusion: failure\n"
        "min_severity: medium\n"
        "input: changed_lines\n"
        "---\n"
        "Disallow dropping columns in rolling deploys.\n",
        relative_id="migrations.md",
    )
    required_unmatched = parse_check_run_agent_markdown(
        "---\n"
        "name: Terraform Policy\n"
        "include: ['infra/**/*.tf']\n"
        "conclusion: failure\n"
        "requiredStatusCheck: true\n"
        "---\n"
        "No public S3 buckets.\n",
        relative_id="terraform.md",
    )
    budget_capped = parse_check_run_agent_markdown(
        "---\n"
        "name: Expensive Audit\n"
        "include: ['src/**']\n"
        "maxBudgetPerRun: 0.000001\n"
        "---\n"
        "Deep audit.\n",
        relative_id="expensive.md",
    )
    failing_required = parse_check_run_agent_markdown(
        "---\n"
        "name: Auth Guard Check\n"
        "include: ['src/**']\n"
        "conclusion: failure\n"
        "requiredStatusCheck: true\n"
        "---\n"
        "Verify RBAC decorators.\n",
        relative_id="auth-guard.md",
    )

    sql_patch = (
        "@@ -1,1 +1,2 @@\n CREATE TABLE t (id INT);\n+ALTER TABLE users DROP COLUMN email;\n"
    )
    py_patch = "@@ -1,1 +1,2 @@\n def endpoint():\n+    return {'ok': True}\n"
    payload = _make_pr_payload(
        [
            ("migrations/002_users.sql", sql_patch),
            ("src/api/routes.py", py_patch),
        ]
    )

    llm_findings_json = json.dumps(
        {
            "findings": [
                {
                    "severity": "high",
                    "file": "migrations/002_users.sql",
                    "line": 2,
                    "confidence": 0.94,
                    "title": "Unsafe DROP COLUMN during rolling deploy",
                    "reason": "Dropping `email` breaks old app instances still reading it.",
                    "suggestion": "Deprecate reads in release N and drop in release N+1.",
                },
                # Duplicate finding -> deduplicated
                {
                    "severity": "high",
                    "file": "migrations/002_users.sql",
                    "line": 2,
                    "confidence": 0.91,
                    "title": "Unsafe DROP COLUMN during rolling deploy",
                    "reason": "Duplicate.",
                    "suggestion": "Duplicate.",
                },
                # Below min_severity=medium -> dropped
                {
                    "severity": "low",
                    "file": "migrations/002_users.sql",
                    "line": 2,
                    "confidence": 0.85,
                    "title": "Minor style note",
                    "reason": "Low severity.",
                    "suggestion": "Ignore.",
                },
                # Out-of-scope file (`src/api/routes.py` not in `migrations/**`) -> dropped
                {
                    "severity": "high",
                    "file": "src/api/routes.py",
                    "line": 2,
                    "confidence": 0.90,
                    "title": "Out of scope file",
                    "reason": "Should be filtered.",
                    "suggestion": "Ignore.",
                },
            ]
        }
    )

    mig_client = _StubLLMClient(llm_findings_json)
    err_client = _StubLLMClient(RuntimeError("upstream timeout"))

    def _client_factory(defn: object) -> LLMClient:
        title = getattr(defn, "title", "")
        if title == "Migration Safety":
            return mig_client
        return err_client

    # Configure hosted provider in settings so `estimate_pr_review_budget` computes non-zero USD cost.
    hosted_settings = Settings(model=ModelSettings(provider="openai", model_name="gpt-4o"))

    published_payloads: list[dict[str, object]] = []

    def _github_checks_api(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        published_payloads.append(body)
        return httpx.Response(
            201,
            json={
                "id": 900 + len(published_payloads),
                "name": body["name"],
                "head_sha": body["head_sha"],
                "status": "completed",
                "conclusion": body["conclusion"],
            },
        )

    executor = CheckRunAgentExecutor(
        [mig_agent, required_unmatched, budget_capped, failing_required],
        settings=hosted_settings,
        client_factory=_client_factory,
    )

    async with GitHubClient("tok", transport=httpx.MockTransport(_github_checks_api)) as gh:
        publisher = GitHubCheckRunPublisher(gh, "o", "r")
        suite = await executor.execute_all(payload, publisher=publisher)

    assert suite.has_blocking_failure is True
    assert len(suite.items) == 4
    assert len(suite.published_check_runs) == 4

    item_mig, item_tf, item_budget, item_err = suite.items

    # 1. Migration Safety executed with `input: changed_lines` (no full `Diff:` block) and 1 kept finding.
    assert item_mig.status == "executed"
    assert len(item_mig.findings) == 1
    assert item_mig.findings[0].title == "Unsafe DROP COLUMN during rolling deploy"
    assert item_mig.check_spec is not None
    assert item_mig.check_spec.name == "OpenRabbit - Migration Safety"
    assert item_mig.check_spec.conclusion == "failure"
    assert "\nDiff:\n" not in mig_client.prompts[0]

    # 2. Required unmatched Terraform Policy still emits `conclusion="skipped"` Check Run!
    assert item_tf.status == "skipped"
    assert item_tf.reason == "no_matching_files"
    assert item_tf.check_spec is not None
    assert item_tf.check_spec.conclusion == "skipped"

    # 3. Budget-capped check skipped with `neutral` conclusion without calling LLM.
    assert item_budget.status == "budget_exceeded"
    assert item_budget.check_spec is not None
    assert item_budget.check_spec.conclusion == "neutral"

    # 4. Required blocking check fails closed (`conclusion="failure"`) on LLM outage.
    assert item_err.status == "error"
    assert item_err.check_spec is not None
    assert item_err.check_spec.conclusion == "failure"

    # BaseReviewAgent.run() contract never raises even when underlying LLM raises.
    safe_wrapper = MarkdownCheckRunAgent(failing_required, client=err_client)
    safe_result = await safe_wrapper.run({"pr_payload": payload})
    assert safe_result.findings == []
