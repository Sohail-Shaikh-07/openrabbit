"""Documentation contract tests."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_readme_links_to_ast_review_controls_guide() -> None:
    readme = (ROOT / "README.md").read_text(encoding="ascii")

    assert "[AST review controls](docs/ast-review-controls.md)" in readme
    assert "ast_instructions:" in readme


def test_readme_links_to_eval_reporting_guide() -> None:
    readme = (ROOT / "README.md").read_text(encoding="ascii")

    assert "[docs/eval-reporting.md](docs/eval-reporting.md)" in readme


def test_readme_links_to_knowledge_connectors_guide() -> None:
    readme = (ROOT / "README.md").read_text(encoding="ascii")

    assert "[docs/knowledge-connectors.md](docs/knowledge-connectors.md)" in readme


def test_readme_links_to_context_precision_guide() -> None:
    readme = (ROOT / "README.md").read_text(encoding="ascii")

    assert "[docs/context-precision.md](docs/context-precision.md)" in readme


def test_ast_review_controls_guide_documents_contract() -> None:
    guide = (ROOT / "docs" / "ast-review-controls.md").read_text(encoding="ascii").lower()

    def assert_documents(*claims: str) -> None:
        for claim in claims:
            assert claim in guide, f"Missing documentation claim: {claim}"

    assert_documents(
        "ast_instructions",
        "shell-style glob matching",
        "*` matches any sequence",
        "?` matches one character",
        "bracket expressions",
        "overlapping rules are additive",
        "addition-only",
        "symbol overlap",
        "deleted-only declarations",
        "context-only symbols",
    )

    for extension, language in (
        (".py", "python"),
        (".js", "javascript"),
        (".jsx", "javascript"),
        (".ts", "typescript"),
        (".tsx", "typescript"),
    ):
        assert extension in guide
        assert language in guide

    for symbol in ("function", "method", "class"):
        assert symbol in guide

    assert_documents(
        "`524288` decoded source bytes",
        "at most four source requests run concurrently",
        "when `ast_instructions` is empty",
        "no ast source requests",
    )

    assert_documents(
        "provenance",
        "file path",
        "line span",
        "symbol kind",
        "symbol name",
        "unavailable",
        "oversized",
        "unparsable",
        "sanitized warning",
        "falls back",
        "path",
        "diff",
        "context",
    )

    assert_documents(
        "untrusted repository text",
        "prompt guidance only",
        "source code is never imported or executed",
        "code",
        "configuration",
        "rules",
        "never executed",
        "shell",
        "commands",
        "plugins",
    )

    for example in (
        "security guidance for changed authorization methods",
        'path: "src/auth/**"',
        "test guidance for changed test functions",
        'path: "tests/**"',
        "architecture guidance for changed service classes",
        'path: "src/services/**"',
    ):
        assert example in guide


def test_knowledge_connectors_guide_documents_contract() -> None:
    guide = (ROOT / "docs" / "knowledge-connectors.md").read_text(encoding="ascii").lower()

    for claim in (
        "mcp",
        "web search",
        "multi-repo",
        "jira",
        "linear",
        "optional",
        "local-first",
        "fail open",
        "read-only",
        "untrusted context",
        "no mandatory external services",
        "no raw tokens",
        "knowledgeconnector",
        "knowledgeconnectorrequest",
        "knowledgeitem",
        "health check",
        "setup checklist",
        "environment variables and permissions",
        "connector-health troubleshooting",
        "review-time troubleshooting",
        "jira_api_token",
        "linear_api_key",
        "poetry install --with connectors",
        "allow_private_code_queries",
        "one openrabbit summary comment",
    ):
        assert claim in guide


def test_context_precision_guide_documents_troubleshooting_contract() -> None:
    guide = (ROOT / "docs" / "context-precision.md").read_text(encoding="ascii").lower()

    for claim in (
        "changed-line evidence",
        "compressed diff evidence",
        "source budgets",
        "retrieval reasons",
        "changed_file",
        "changed_symbol",
        "related_test",
        "nearby_path",
        "scoped_guideline",
        "architecture_doc",
        "connector relevance",
        "weak_connector_relevance",
        "connector_item_limit",
        "large_low_risk_files",
        "context_diagnostics",
        "source_packing",
        "prompt_packing",
        "troubleshooting missing context",
        "troubleshooting noisy context",
        "troubleshooting budget pressure",
        "eval interpretation",
        "default_v1_7_context_precision_corpus",
        "privacy boundaries",
        "fail open",
    ):
        assert claim in guide

    for budget in ("3000", "6000", "4500", "1200", "1600", "2000"):
        assert budget in guide


def test_readme_documents_connector_setup_quickstart() -> None:
    readme = (ROOT / "README.md").read_text(encoding="ascii").lower()

    for claim in (
        "connector setup is intentionally explicit",
        "jira_api_token",
        "linear_api_key",
        "openrabbit connector-health --workspace .",
        "setup templates",
        "required permissions",
        "write-mode boundaries",
        "health-check troubleshooting",
    ):
        assert claim in readme


def test_v1_7_context_precision_plan_documents_release_scope() -> None:
    plan = (ROOT / "docs" / "release-v1.7-plan.md").read_text(encoding="ascii").lower()
    gap = (ROOT / "docs" / "pr-agent-gap-analysis.md").read_text(encoding="ascii")

    for claim in (
        "context precision",
        "changed-line evidence first",
        "source budgets",
        "connector relevance scoring",
        "context precision eval",
        "security and privacy regressions",
        "op-113",
        "op-121",
    ):
        assert claim in plan
    assert "release-v1.7-plan.md" in gap


def test_v1_8_interactive_workflow_plan_documents_release_scope() -> None:
    plan = (ROOT / "docs" / "release-v1.8-plan.md").read_text(encoding="ascii").lower()
    gap = (ROOT / "docs" / "pr-agent-gap-analysis.md").read_text(encoding="ascii")

    for claim in (
        "interactive pr workflow",
        "json output contracts",
        "managed describe publishing",
        "managed ask publishing",
        "line-level ask context",
        "improve quality evaluation",
        "label proposal output",
        "security and regression tests",
        "op-122",
        "op-131",
    ):
        assert claim in plan
    assert "release-v1.8-plan.md" in gap


def test_v1_9_repository_maintenance_plan_documents_release_scope() -> None:
    plan = (ROOT / "docs" / "release-v1.9-plan.md").read_text(encoding="ascii").lower()
    gap = (ROOT / "docs" / "pr-agent-gap-analysis.md").read_text(encoding="ascii")

    for claim in (
        "repository maintenance automation",
        "opt-in label mutation",
        "changelog assistant",
        "documentation suggestions",
        "similar issue lookup",
        "maintenance workflow controls",
        "security and regression tests",
        "dry-run defaults",
        "stable json",
        "openrabbit changelog",
        "openrabbit docs",
        "openrabbit similar-issues",
        "workflow_controls",
        "op-132",
        "op-138",
        "op-140",
        "privacy redaction",
        "permission failures",
    ):
        assert claim in plan
    assert "release-v1.9-plan.md" in gap
    assert "openrabbit changelog" in gap
    assert "openrabbit docs" in gap
    assert "openrabbit similar-issues" in gap


def test_v1_10_webhook_server_plan_documents_release_scope() -> None:
    plan = (ROOT / "docs" / "release-v1.10-plan.md").read_text(encoding="ascii").lower()
    gap = (ROOT / "docs" / "pr-agent-gap-analysis.md").read_text(encoding="ascii").lower()
    readme = (ROOT / "README.md").read_text(encoding="ascii").lower()

    for claim in (
        "webhook and server mode",
        "optional self-hosted github webhook",
        "signature verification",
        "fastapi server entrypoint",
        "shared command dispatch",
        "delivery state and idempotency",
        "workspace-local sqlite delivery ledger",
        "openrabbit server",
        "payload bounds",
        "polling compatibility",
        "op-141",
        "op-148",
    ):
        assert claim in plan

    assert "release-v1.10-plan.md" in gap
    assert "webhook/server mode" in gap
    assert "signature-verified github webhook delivery" in gap
    for claim in (
        "openrabbit server --workspace .",
        "get /health",
        "post /webhooks/github",
        "x-hub-signature-256",
        "dispatched: true",
        "persistent command state",
        ".openrabbit/webhook-deliveries.sqlite3",
        "atomically claimed",
        "failed or stale delivery",
        "configured base repository",
        "fork heads are allowed",
        "never stores webhook bodies",
        "openrabbit start",
    ):
        assert claim in readme


def test_readme_documents_changelog_command() -> None:
    readme = (ROOT / "README.md").read_text(encoding="ascii").lower()

    for claim in (
        "openrabbit changelog",
        "merged pull requests",
        "workflow_controls",
        "mutates_files: false",
        "mutates_github: false",
        "--notes docs/release-v1.9-plan.md",
    ):
        assert claim in readme


def test_readme_documents_docs_command() -> None:
    readme = (ROOT / "README.md").read_text(encoding="ascii").lower()

    for claim in (
        "openrabbit docs",
        "documentation follow-ups",
        "changed_public_surface_count",
        "docs_suggestions",
        "workflow_controls",
        "mutates_files: false",
        "mutates_github: false",
    ):
        assert claim in readme


def test_readme_documents_similar_issues_command() -> None:
    readme = (ROOT / "README.md").read_text(encoding="ascii").lower()

    for claim in (
        "openrabbit similar-issues",
        "github issue search",
        "search_results_loaded",
        "issue_results",
        "source_signals",
        "workflow_controls",
        "mutates_files: false",
        "mutates_github: false",
    ):
        assert claim in readme


def test_readme_links_to_maintenance_automation_guide() -> None:
    readme = (ROOT / "README.md").read_text(encoding="ascii")

    assert "[docs/maintenance-automation.md](docs/maintenance-automation.md)" in readme
    assert "openrabbit-maintenance.yml" in readme


def test_maintenance_automation_guide_documents_boundaries() -> None:
    guide = (ROOT / "docs" / "maintenance-automation.md").read_text(encoding="ascii").lower()

    for claim in (
        "repository maintenance automation",
        "openrabbit labels",
        "openrabbit changelog",
        "openrabbit docs",
        "openrabbit similar-issues",
        "labels --apply",
        "do not call a model",
        "workflow_controls",
        "mutates_github",
        "mutates_files",
        "pull_requests:read",
        "issues:write",
        "permission_failed",
        "not_in_repository",
        "github actions",
        "openrabbit-maintenance.yml",
        "privacy boundaries",
        "troubleshooting",
    ):
        assert claim in guide


def test_interactive_pr_workflow_guide_documents_commands_and_boundaries() -> None:
    guide = (ROOT / "docs" / "interactive-pr-workflows.md").read_text(encoding="ascii").lower()
    readme = (ROOT / "README.md").read_text(encoding="ascii")

    for claim in (
        "interactive pr workflows",
        "openrabbit describe",
        "openrabbit ask",
        "openrabbit improve",
        "openrabbit labels",
        "schema_version",
        "managed_summary",
        "managed_answer",
        "ask_focus",
        "suggestion_quality",
        "workflow_controls",
        "mutates_github",
        "label_application",
        "line-level ask",
        "read-only by default",
        "labels --apply",
        "examples/github-actions/openrabbit-interactive.yml",
        "examples/github-actions/openrabbit-maintenance.yml",
        "/openrabbit review",
        "/openrabbit summary",
    ):
        assert claim in guide

    assert "[docs/interactive-pr-workflows.md](docs/interactive-pr-workflows.md)" in readme


def test_interactive_github_actions_example_documents_manual_commands() -> None:
    workflow = (ROOT / "examples" / "github-actions" / "openrabbit-interactive.yml").read_text(
        encoding="ascii"
    )
    actions_doc = (ROOT / "docs" / "github-actions.md").read_text(encoding="ascii")

    for claim in (
        "workflow_dispatch",
        "command:",
        "- describe",
        "- ask",
        "- improve",
        "- labels",
        "publish:",
        "focus_file:",
        "focus_line:",
        "args=(describe",
        "args=(ask",
        "args=(improve",
        "args=(labels",
        "labels --pr",
        "--apply",
    ):
        assert claim in workflow

    assert "openrabbit-interactive.yml" in actions_doc
    assert "labels --apply" in actions_doc


def test_maintenance_github_actions_example_documents_manual_commands() -> None:
    workflow = (ROOT / "examples" / "github-actions" / "openrabbit-maintenance.yml").read_text(
        encoding="ascii"
    )
    actions_doc = (ROOT / "docs" / "github-actions.md").read_text(encoding="ascii")

    for claim in (
        "workflow_dispatch",
        "command:",
        "- labels",
        "- changelog",
        "- docs",
        "- similar-issues",
        "apply_labels:",
        "issues: write",
        "pull-requests: read",
        "args=(labels",
        "args=(changelog",
        "openrabbit docs",
        "openrabbit similar-issues",
        "--apply",
        "--notes",
        "--scan-limit",
        "require_pr",
    ):
        assert claim in workflow

    assert "openrabbit-maintenance.yml" in actions_doc
    assert "workflow_controls" in actions_doc


def test_v1_9_release_notes_document_release_scope() -> None:
    notes = (ROOT / "docs" / "release-v1.9.0.md").read_text(encoding="ascii").lower()
    archive = (ROOT / "changelog" / "v1.9.0.txt").read_text(encoding="ascii").lower()

    for claim in (
        "openrabbit v1.9.0",
        "repository maintenance automation",
        "openrabbit labels --apply",
        "openrabbit changelog",
        "openrabbit docs",
        "openrabbit similar-issues",
        "workflow_controls",
        "maintenance commands do not call a model",
        "package version is `1.9.0`",
        "`v1.9.0` tag matches the package version",
    ):
        assert claim in notes

    assert "repository maintenance automation" in archive
    assert "package version is `1.9.0`" in archive


def test_webhook_server_mode_guide_documents_deployment_and_boundaries() -> None:
    guide = (ROOT / "docs" / "webhook-server-mode.md").read_text(encoding="ascii").lower()
    readme = (ROOT / "README.md").read_text(encoding="ascii")
    gap = (ROOT / "docs" / "pr-agent-gap-analysis.md").read_text(encoding="ascii")

    for claim in (
        "webhook and server mode",
        "openrabbit server --workspace . --host 127.0.0.1 --port 8000",
        "github_webhook_secret",
        "x-hub-signature-256",
        "x-github-delivery",
        "/webhooks/github",
        "/health",
        ".openrabbit/webhook-deliveries.sqlite3",
        "reverse proxy",
        "pull_request",
        "issue_comment",
        "401 unauthorized",
        "409 conflict",
        "413 content too large",
        "openrabbit start",
        "troubleshooting",
    ):
        assert claim in guide

    assert "[docs/webhook-server-mode.md](docs/webhook-server-mode.md)" in readme
    assert "### `openrabbit server`" in readme
    assert "webhook-server-mode.md" in gap


def test_v1_10_release_notes_document_release_scope() -> None:
    notes = (ROOT / "docs" / "release-v1.10.0.md").read_text(encoding="ascii").lower()
    archive = (ROOT / "changelog" / "v1.10.0.txt").read_text(encoding="ascii").lower()

    for claim in (
        "openrabbit v1.10.0",
        "webhook and server mode",
        "openrabbit server",
        "/webhooks/github",
        "github_webhook_secret",
        ".openrabbit/webhook-deliveries.sqlite3",
        "webhook-server-mode.md",
        "package version is `1.10.0`",
        "`v1.10.0` tag matches the package version",
    ):
        assert claim in notes

    assert "webhook and server mode" in archive
    assert "package version is `1.10.0`" in archive


def test_v2_0_core_engine_plan_documents_release_scope() -> None:
    plan = (ROOT / "docs" / "release-v2.0-plan.md").read_text(encoding="ascii").lower()
    gap = (ROOT / "docs" / "pr-agent-gap-analysis.md").read_text(encoding="ascii")

    for claim in (
        "openrabbit v2.0 next-gen core engine plan",
        "true concurrent langgraph fan-out",
        "self-reflection critic",
        "confidence score",
        "12 languages",
        "dependency graph",
        "detection modes",
        "op-166",
        "op-175",
        "op-234",
        "macroscope",
        "coderabbit",
        "codeant ai",
        "greptile",
        "graphite",
        "qwen2.5-coder:7b",
    ):
        assert claim in plan

    assert "release-v2.0-plan.md" in gap


def test_v2_2_release_notes_document_release_scope() -> None:
    notes = (ROOT / "docs" / "release-v2.2.0.md").read_text(encoding="ascii").lower()
    archive = (ROOT / "changelog" / "v2.2.0.txt").read_text(encoding="ascii").lower()

    for claim in (
        "openrabbit v2.2.0 release notes",
        "op-186",
        "op-195",
        "check-run-agents",
        "approvability.md",
        "policy_repo",
        "resolve_effective_settings",
        "codeowners",
        "agents.fix_agent",
        "/openrabbit test",
        "/openrabbit docstrings",
        "/openrabbit fix-ci",
    ):
        assert claim in notes

    assert "openrabbit v2.2.0" in archive
    assert "sandboxed fix agent" in archive


def test_v2_3_release_notes_document_release_scope() -> None:
    notes = (ROOT / "docs" / "release-v2.3.0.md").read_text(encoding="ascii").lower()
    archive = (ROOT / "changelog" / "v2.3.0.txt").read_text(encoding="ascii").lower()
    plan = (ROOT / "docs" / "release-v2.0-plan.md").read_text(encoding="ascii").lower()

    for claim in (
        "openrabbit v2.3.0 release notes",
        "op-197",
        "op-205",
        "security_engine.secrets",
        "security_engine.sca_osv",
        "cyclonedx 1.5",
        "spdx 2.3",
        "security_engine.iac",
        "security_engine.code_health",
        "security_engine.quality_gates",
        "adaptivefeedbackstore",
        "github_.stacks",
        "analytics.executive_status",
        "analytics.dora_digests",
    ):
        assert claim in notes

    assert "openrabbit v2.3.0" in archive
    assert "dora" in archive
    assert "docs/release-v2.3.0.md" in plan


def test_v2_4_release_notes_document_release_scope() -> None:
    notes = (ROOT / "docs" / "release-v2.4.0.md").read_text(encoding="ascii").lower()
    archive = (ROOT / "changelog" / "v2.4.0.txt").read_text(encoding="ascii").lower()
    plan = (ROOT / "docs" / "release-v2.0-plan.md").read_text(encoding="ascii").lower()
    readme = (ROOT / "README.md").read_text(encoding="ascii").lower()

    for claim in (
        "openrabbit v2.4.0 release notes",
        "op-207",
        "op-219",
        "platformauthstore",
        "platformeventbus",
        "multirepogovernancestore",
        "personalsettingsstore",
        "workspaceconnectionsstore",
        "pullrequestinboxstore",
        "prreviewinspectorstore",
        "approvabilitycenterstore",
        "securitydashboardstore",
        "analyticsdashboardstore",
        "learningsgraphstore",
        "mount_spa_static_ui",
        "playwright",
    ):
        assert claim in notes

    assert "openrabbit v2.4.0" in archive
    assert "openrabbit server --ui" in archive
    assert "docs/release-v2.4.0.md" in plan
    assert "openrabbit server --ui" in readme
    assert "docker compose --profile platform up -d" in readme
