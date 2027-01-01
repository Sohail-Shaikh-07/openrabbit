# Changelog

All notable changes to OpenRabbit are documented in this file.

## Unreleased

- Scaffolded OpenRabbit VS Code / Cursor / Windsurf / Antigravity Extension (`extensions/vscode/`) with Activity Bar `Quality Gate & Findings` tree sidebar (`src/sidebar.ts`), inline `DiagnosticCollection` squiggles with workspace path-containment guards (`src/diagnostics.ts`), live status bar `A`-`F` Quality Gate indicator, `execFile(..., { shell: false })` local CLI runner (`--local`, `--staged`, `--branch`) and remote `/api/v1/inspector` PR fetcher with environment-only API key resolution (`src/runner.ts`, `src/extension.ts`), and Node/TypeScript CI test verification (`OP-225`).
- Added Personal user-scoped and Shared Workspace Outbound MCP runtime bridge (`knowledge.outbound_mcp_bridge.StreamableHttpOutboundMcpConnector`, `ResolvedOutboundMcpServer`, `resolve_outbound_mcp_servers`, `extract_pr_author_login`, optional `McpServerSettings.auth_token_env`, and `knowledge.context.load_connector_context` integration) enforcing strict PR-author isolation (`PersonalSettingsStore` + `PlatformAuthStore`), `skip_authors` governance clamping, connect-time HTTPS/SSRF validation with `follow_redirects=False`, environment-only bearer token injection, `readOnlyHint` tool gating, and automatic secret redaction (`OP-224`).
- Added Inbound OpenRabbit MCP Server (`mcp_server.OpenRabbitMcpDispatcher`, `openrabbit mcp-server` stdio runner supporting newline-delimited and `Content-Length` JSON-RPC 2.0 framing, and authenticated Streamable HTTP `GET/POST/DELETE /mcp` via `api.mcp_routes.build_mcp_router`) exposing `review_local_changes`, `get_pr_findings`, `evaluate_quality_gate`, `query_code_graph`, `get_dora_status`, and `list_repo_learnings` with per-tool `ApiKeyScope` RBAC, `Mcp-Session-Id` ownership binding, 256 KiB payload bounds, and automatic secret redaction (`OP-223`).
- Added CLI `--agent` (`--prompt-only`) coding-agent handoff mode, `--min-severity`, and `--fail-on none|quality-gate|findings` (`exit_codes.FINDINGS_DETECTED = 4`) to `openrabbit review` (`cli.commands.agent_handoff.AgentHandoffReport`, `build_agent_handoff_report`, `render_agent_handoff_prompt`, `render_agent_handoff_json`, `should_fail_agent_gate`) emitting secret-redacted repair tasks, failed Quality Gate conditions, failing local tool diagnostics, and deterministic verification loop commands for automated generate -> review -> fix agent workflows (`OP-222`).
- Added Pre-PR Local CLI review modes (`openrabbit review --local`, `--staged`, `--branch <base>`, `--include-untracked/--no-include-untracked`, and `--format text|json`) powered by `github_.local_diff` (`collect_local_git_payload`, `parse_unified_git_diff`, `LocalSourceLoader`, `validate_local_git_ref`) and `cli.commands.review.run_local_review` with zero GitHub token/network dependency, ref-injection protection, offline AST instruction evaluation, and `A`-`F` Quality Gate scorecard summaries (`OP-221`).

## v2.4.0 - 2026-12-31

OpenRabbit v2.4.0 ships the Multi-Repo Web Platform, Governance UI, Engineering Intelligence Dashboards, and Single-Port Production Docker Profile: a complete React 19 + TypeScript + Tailwind CSS v4 web application (`web/`) and `/api/v1/*` backend covering GitHub OAuth 2.0 + PKCE (`S256`) and 4-tier RBAC (`owner`/`admin`/`reviewer`/`viewer`), scoped `or_live_...` API keys, live Server-Sent Events (`PlatformEventBus`), Multi-Repository Bulk Governance Settings with `Mixed` resolution, Personal Author Overrides, Workspace Connections, Unified Stacked PR Inbox, Deep PR Review Inspector, Approvability Center + Preview Mode simulator, Security & Quality Gate Scorecards + CycloneDX/SPDX SBOM + OWASP/CWE/SOC2 Compliance exports, Executive Status & 4-key DORA Analytics, Repository Learnings & `CodeGraph` Ripple Explorer, Playwright Chromium E2E + Vitest V8 coverage gates, and single-port `openrabbit server --ui` + multi-stage Docker serving.

### Multi-Repo Web Platform, Governance UI And Production Docker Profile

- Bundled single-port FastAPI Web Platform static SPA serving (`api.ui_static.mount_spa_static_ui`, `resolve_ui_dist_dir`, `OPENRABBIT_UI_DIST`, and `openrabbit server --ui [--ui-dist PATH]`), multi-stage Node 22 + Python 3.12 non-root `Dockerfile` embedding `/opt/openrabbit/web-dist`, and `docker-compose.yml` `platform` / `postgres` self-hosting profiles with path-traversal, dotfile, and `/api/*` namespace isolation (`OP-219`).
- Added Playwright Chromium E2E browser test suite (`web/e2e/platform.spec.ts`, `web/playwright.config.ts`) and Vitest V8 frontend coverage enforcement (`npm run test:coverage`, `web/src/test/LoginGateAndApiClient.test.tsx`, vendor code-splitting in `web/vite.config.ts`, and `.github/workflows/ci.yml` browser E2E gate) verifying end-to-end authentication, `Ctrl+K` command palette, theme switching, and interactive workflows across all 8 Web Platform views (`OP-218`).
- Added Repository Learnings, Reaction Feedback Triage, and Codebase Graph Explorer UI (`web/src/components/learnings/LearningsGraphExplorerView.tsx`) and `/api/v1/learnings` API (`api.v1.learnings_routes.LearningsGraphStore`, `GET/POST /api/v1/learnings/repositories/{owner}/{repo}`, `PATCH/DELETE .../items/{learning_id}`, `GET/POST /api/v1/learnings/feedback/{owner}/{repo}`, `GET/PUT /api/v1/learnings/graph/{owner}/{repo}`, and `GET .../graph/{owner}/{repo}/ripple`) backed by `SQLitePullRequestMemory`, `AdaptiveFeedbackStore`, and `CodeGraph` with secret-redacted learnings CRUD, Laplace-smoothed confidence multiplier triage with critical-security non-suppression guardrails, and multi-hop symbol caller/callee/importer ripple exploration (`OP-217`).
- Added Executive Status Feed, Release Summaries, and DORA Engineering Analytics UI (`web/src/components/analytics/StatusDoraAnalyticsView.tsx`) and `/api/v1/analytics` API (`api.v1.analytics_routes.AnalyticsDashboardStore`, `GET/PUT /api/v1/analytics/repositories/{owner}/{repo}`, `GET /api/v1/analytics/dora/{owner}/{repo}`, and `POST /api/v1/analytics/digest-preview`) backed by `analytics.executive_status` and `analytics.dora_digests` with `all` vs `shipped` effort switching, Workstream Area clustering, 7-category Focus Breakdown visualization, `Release Ref` timelines, 4-key DORA and PR velocity scorecards, and injection-safe Slack Block Kit / Discord Embed digest previews (`OP-216`).
- Added Code Security, Quality Gate Scorecards, SBOM, and Compliance Export Dashboard (`web/src/components/security/SecurityQualityDashboardView.tsx`) and `/api/v1/security` API (`api.v1.security_routes.SecurityDashboardStore`, `GET/PUT /api/v1/security/posture/{owner}/{repo}`, `GET /api/v1/security/findings`, `POST /api/v1/security/sbom`, and `GET /api/v1/security/compliance/{owner}/{repo}`) backed by `security_engine.quality_gates`, `security_engine.sca_osv`, and `security_engine.secrets` with `A`-`F` dimension ratings, automatic inline secret redaction, CycloneDX 1.5 and SPDX 2.3 JSON SBOM generation with XXE rejection, and OWASP Top 10 2021 / MITRE CWE Top 25 / AICPA SOC2 compliance reporting (`OP-215`).
- Added Approvability Center UI (`web/src/components/approvability/ApprovabilityCenterView.tsx`) and `/api/v1/approvability` governance API (`api.v1.approvability_routes.ApprovabilityCenterStore`, `GET/PUT /api/v1/approvability/policies/{owner}/{repo}`, `POST /api/v1/approvability/validate`, `POST /api/v1/approvability/simulate`, and `GET/POST /api/v1/approvability/ledger`) backed by `review_controls.approvability` with live `.openrabbit/approvability.md` YAML frontmatter editing and fail-closed validation, Preview Mode pull request scenario simulation (`approve` / `would_approve` / `needs_human_approval` / `skipped`), and a filterable Approvability verdict audit ledger (`OP-214`).
- Added Deep PR Review Inspector UI (`web/src/components/inbox/PrReviewInspectorView.tsx`, opened from the Unified PR Inbox `Inspect` action) and `/api/v1/inspector` API (`api.v1.inspector_routes.PrReviewInspectorStore`, `GET/PUT /api/v1/inspector/prs/{owner}/{repo}/{pr_number}`, `POST .../findings/{finding_id}/feedback`, `POST .../findings/{finding_id}/resolve`, and `POST .../actions`) with Walkthrough v2 summaries and file-change tables, a parsed Mermaid sequence diagram view with copyable source, stack chain and Ticket Compliance cards, inline findings with committable suggestions and server-built AI prompts, `+1`/`-1` feedback mirrored into `AdaptiveFeedbackStore` reaction learning, thread resolution, Check Runs, and a deduplicated Finishing Touches action ledger (`OP-213`).
- Added Unified PR Inbox UI (`web/src/components/inbox/UnifiedPrInboxView.tsx`) and `/api/v1/inbox` Stacked PR queue API (`api.v1.inbox_routes.PullRequestInboxStore`, `classify_triage_bucket`, `GET/POST /api/v1/inbox/prs`, `GET /api/v1/inbox/prs/{owner}/{repo}/{pr_number}`, and `POST /api/v1/inbox/prs/{owner}/{repo}/{pr_number}/trigger-review`) combining live `github_.stacks.build_stack_graph` topological parent-child chain resolution, 5 deterministic triage buckets (`needs_review`, `blocked_or_failing`, `ready_to_merge`, `waiting_on_author_or_stack`, `drafts_and_merged`), `Stacked Trees` vs `Flat Queue` modes, repository/grade/search/stacked filters, and one-click AI review re-queueing (`OP-212`).
- Added Workspace, Connections, Model Providers, and Scoped API Keys Settings UI (`web/src/components/settings/WorkspaceConnectionsView.tsx`) and `/api/v1/workspace` administration API (`api.v1.workspace_routes.WorkspaceConnectionsStore`, `GET /api/v1/workspace/overview`, `PATCH /api/v1/workspace/profile`, `PUT /api/v1/workspace/model-provider`, `PUT /api/v1/workspace/connectors`, `POST/DELETE /api/v1/workspace/mcp-servers`, `PUT /api/v1/workspace/digests`) with GitHub App readiness, environment-only LLM/connector/digest secret references, SSRF-validated Shared Workspace HTTPS MCP servers, one-time `or_live_...` API key minting/revocation, and RBAC member role management (`OP-211`).
- Added Personal Settings UI (`web/src/components/settings/PersonalSettingsView.tsx`) and user-scoped `/api/v1/personal` API (`api.v1.personal_settings_routes.PersonalSettingsStore`, `GET/PATCH /api/v1/personal/settings`, `GET/POST/PATCH/DELETE /api/v1/personal/mcp-servers`, `PUT/DELETE /api/v1/personal/connected-apps/{provider}`) supporting per-author PR review overrides (`PersonalAuthorOverrides`), copyable PR Description HTML Summary Markers, SSRF- and env-only-token-guarded Personal Outbound MCP registrations, Slack/Jira/Linear Connected Apps, and Active Browser/Device Sessions revocation (`OP-210`).
- Added Macroscope-style Multi-Repository Bulk Settings UI (`web/src/components/settings/MultiRepoSettingsView.tsx`) and persisted `/api/v1/repos` governance API (`api.v1.repo_settings_routes.MultiRepoGovernanceStore`, `GET/POST /api/v1/repos`, `POST /api/v1/repos/summarize`, `PATCH /api/v1/repos/bulk-settings`, `GET/PUT /api/v1/repos/defaults`) with purple multi-repo selection pills, live `Mixed` dropdown/tri-state-switch resolution, untouched-`Mixed`-field preservation on bulk apply, Workspace Defaults editor, and explicit clear-policy-inheritance semantics (`OP-209`).
- Added OpenRabbit Web Platform (`web/`) React 19 + TypeScript + Vite + Tailwind CSS v4 dark-first design system (`web/DESIGN.md`, `web/src/styles/theme.css`), collapsible navigation shell across all 8 platform domains, `Ctrl/Cmd+K` command palette, tri-state `Mixed` governance switch, GitHub OAuth / Bootstrap Operator login gate, and live Server-Sent Events (SSE) client/server store (`api.v1.events.PlatformEventBus`, `GET /api/v1/events/stream`, `GET /api/v1/events/recent`) with `Last-Event-ID` replay and bounded subscriber backpressure (`OP-208`).
- Added Web Platform GitHub OAuth 2.0 + PKCE (`S256`) login, local bootstrap operator authentication, 4-tier RBAC (`owner`, `admin`, `reviewer`, `viewer`), scoped `or_live_...` API keys, and Active Sessions management API (`api.auth`, `api.v1.auth_routes`, `PlatformAuthStore`, `PlatformAuthRuntime`, and environment-only `configs.PlatformAuthSettings`) with SHA-256 hashed credential persistence, session-bound HMAC CSRF and `Origin` protection, organization membership gates, dynamic scope clamping on role demotion, and last-owner anti-lockout guards (`OP-207`).

## v2.3.0 - 2026-12-30

OpenRabbit v2.3.0 ships CodeAnt- and SonarQube-grade Security, Blocking Quality Gates, Stacked PR Awareness, Reaction Learning, and Engineering Intelligence: deterministic PR Secret and Credential scanning (`SEC001`-`SEC013`), lockfile/manifest SCA with OSV.dev CVE enrichment and CycloneDX 1.5 / SPDX 2.3 SBOM generation, GitHub Actions / Dockerfile / Kubernetes / Terraform IaC security scanning (`IAC001`-`IAC010`), 12-language Tree-sitter AST Code Health analysis (`HLTH001`-`HLTH004`), configurable Blocking `A`-`F` Quality Gates and OWASP Top 10 2021 / MITRE CWE / AICPA SOC2 compliance mapping, Greptile-style emoji reaction and thread-reply adaptive confidence learning, Graphite-style Stacked PR incremental slice diffing and dependency trees, Macroscope-style Executive `Status` and `Release Ref Patterns` summaries, and 4-key DORA metrics with scheduled Slack Block Kit and Discord Embed digests.

### Security, Quality Gates, Stacked PRs And Engineering Intelligence

- Added DORA metrics (`Deployment Frequency`, `Lead Time for Changes` median/p90, `Change Failure Rate`, and `Mean Time to Restore` with official `elite`/`high`/`medium`/`low` performance tiering), PR turnaround and AI review velocity calculator, and scheduled Slack Block Kit / Discord Embed digest delivery engine (`analytics.dora_digests`, `DoraMetricsReport`, `PullRequestVelocityMetrics`, `DigestReport`, `DigestDeliveryStore`, `DigestDeliveryService`, and environment-only `configs.DigestSettings`) with SQLite period idempotency, mention-injection neutralization, and SSRF/redirect/token-redaction hardening (`OP-205`).
- Added Macroscope-style Executive Status workstream, commit, and Release Ref Pattern summary engine (`analytics.executive_status`, `ExecutiveStatusReport`, `WorkstreamArea`, `FocusBreakdown`, `ContributorStatistics`, `ReleaseWindowSummary`, `CommitSummaryItem`, `build_executive_status_report`, `refine_executive_report_with_llm`, and `render_executive_status_markdown`) with `refs/tags/` vs `refs/heads/` glob provenance enforcement, 7-category engineering focus attribution, `all` vs `shipped` squash-deduplicated person-minute effort modes, period-over-period comparisons, and prompt-injection-safe narrative synthesis (`OP-204`).
- Added Graphite- and CodeRabbit-style Stacked PR detection, incremental slice diffing, and stack dependency tree rendering (`github_.stacks`, `StackGraph`, `StackContext`, `StackedPRSlice`, `compute_incremental_pr_slice`, `render_stack_markdown`, `render_stack_mermaid`, and `WalkthroughV2` integration) with cross-fork branch-spoofing protection, cycle detection, fan-out stack trees, and parent-commit/hunk subtraction (`OP-203`).
- Added Greptile- and CodeRabbit-style emoji reaction (`+1` / `-1`) and thread-reply adaptive learning loop (`memory.reaction_learning.AdaptiveFeedbackStore`, `GitHubClient.list_pull_review_comment_reactions` / `list_issue_comment_reactions`, `CommentReaction`, and `SelfReflectionCritic` integration) with Laplace-smoothed confidence multipliers, idempotent per-author vote reconciliation, bot-vote exclusion, critical security non-suppression guardrails, and automatic promotion of repeated negative feedback into repository learnings (`OP-202`).
- Added configurable Blocking Quality Gates (`A` through `F` letter ratings across `security`, `reliability`, `maintainability`, `duplication`, and `overall`) and OWASP Top 10 2021 / MITRE CWE (including CWE Top 25) / AICPA SOC2 Trust Services Criteria compliance mapper (`security_engine.quality_gates`, `configs.QualityGateSettings`, and `github_.check_runs.build_security_quality_check_spec`, `OP-201`).
- Added deterministic 12-language Tree-sitter AST Code Health analyzer (`security_engine.code_health`) computing McCabe cyclomatic complexity (`HLTH001`), SonarQube-style cognitive complexity with nesting, `else`/`elif` hybrid increments, boolean operator sequences, and labeled jumps (`HLTH002`), `CodeGraph`- and `ReferenceIndex`-backed unused/dead export detection (`HLTH003`), and rolling-hash token-normalized Type-1/Type-2 duplicate code block detection (`HLTH004`) with `ToolRunResult` Check Run gate packaging and `ArchitectureAgent` integration (`OP-200`).
- Added deterministic Infrastructure-as-Code (IaC) and GitHub Actions workflow security scanner (`security_engine.iac`) covering GitHub Actions (`IAC001` `pull_request_target` untrusted PR head checkout, `IAC002` `${{ github.event.* }}` shell injection in `run:`, `IAC003` `permissions: write-all` and mutable action branch refs), Dockerfiles (`IAC004` final-stage root runtime user with multi-stage alias inheritance, `IAC005` `curl|sh` remote shell pipe and `chmod 777`, `IAC006` `:latest`/unpinned base images and `ARG`/`ENV` secret layers), multi-document Kubernetes manifests (`IAC007` `privileged: true`, host namespace sharing, and sensitive `hostPath` mounts; `IAC008` `allowPrivilegeEscalation: true`, `runAsUser: 0`, `runAsNonRoot: false`, and high-risk Linux capabilities), and Terraform HCL/JSON (`IAC009` unrestricted `0.0.0.0/0` / `::/0` ingress on sensitive ports, `publicly_accessible = true`, and public S3 ACL/disabled public-access blocks; `IAC010` disabled storage/transit encryption and skipped TLS verification) with CWE / OWASP Top 10 2021 / SOC2 tags, `ToolRunResult` Check Run gate packaging, and `SecurityAgent` integration (`OP-199`).
- Added SCA lockfile/manifest parser (`poetry.lock`, `uv.lock`, `requirements*.txt` / `constraints*.txt`, `package-lock.json` v1/v2/v3, `pnpm-lock.yaml` v5/v6/v9, `yarn.lock`, `go.sum`, `go.mod`, `Cargo.lock`, and `pom.xml` with XXE `DOCTYPE`/`ENTITY` rejection and `${property}` expansion), offline-safe async batch `OSVScanner` (`/v1/querybatch` + `/v1/vulns/{id}` hydration, FIRST.org CVSS v3.0/v3.1 vector scoring, CWE-1395 / OWASP A06:2021 / SOC2 CC7.1 compliance tags), and deterministic CycloneDX 1.5 and SPDX 2.3 JSON SBOM generators (`security_engine.sca_osv`, `OP-198`).
- Added deterministic PR Secret and Credential Scanner (`security_engine.secrets`, `security_engine.models`, `security_engine.diff_utils`) combining structured token rules (`SEC001` through `SEC013`: GitHub PAT/App tokens, AWS Access/Secret keys, PEM/OpenSSH/PGP private key blocks, OpenAI/Anthropic/Google API keys, live Stripe keys, Slack tokens/webhooks, registry/platform tokens, credentialed connection URIs, signed JWTs, and generic high-entropy secret assignments) with Shannon entropy scoring, CWE-798 / OWASP Top 10 / SOC2 compliance metadata, false-positive filters, secret redaction (`redact_secret`, `redact_secrets_in_text`), `ToolRunResult` Check Run gate packaging, and `SecurityAgent` / `SelfReflectionCritic` integration (`OP-197`).

## v2.2.0 - 2026-12-16

OpenRabbit v2.2.0 ships Macroscope Governance, Approvability, Central Policy Repo Inheritance, Auto-Assign Human Reviewer, Sandboxed Fix PRs with Green-CI Auto-Merge, and Finishing Touches commands: Markdown Check Run Agents (`.openrabbit/check-run-agents/**/*.md`), Approvability Policy Engine (`.openrabbit/approvability.md`, Preview Mode, and thread-resolution auto-rerun), Central Policy Repo cascade with template variables, 5-tier Workspace/Policy/Repo/Personal settings resolution, full PR eligibility and Magic Detection-Mode Labels, `CODEOWNERS` + commit-history Auto-Assign Reviewer, Sandboxed Fix Agent (`"fix it for me"` stacked Fix PRs + Auto-Merge on green CI), and `/openrabbit test`, `/openrabbit docstrings`, and `/openrabbit fix-ci`.

### Macroscope Governance, Approvability, Policy Repo And Fix PRs

- Added Finishing Touches commands (`/openrabbit test`, `/openrabbit docstrings`, `/openrabbit fix-ci`) and Check Run `requested_action` buttons (`agents.finishing_touches`, `github_.pr_commands`, `GitHubClient.list_check_run_annotations`, `github_.check_runs.build_finishing_touch_actions`, `cli.commands.start`, `cli.commands.server`) supporting AST-aware Python docstring discovery and decorator-safe insertion, recognized-test-path-restricted unit test generation, failing Check Run / Commit Status diagnostic repair, sandbox verification, stacked Fix PR publishing, and hierarchical green-CI auto-merge (`OP-195`).
- Added Sandboxed Fix Agent, stacked Fix PR creation, and green-CI Auto-Merge engine (`agents.fix_agent`, `GitHubClient.commit_files_to_branch` / `create_pull_request` / `merge_pull_request` / `get_combined_commit_status` / `get_collaborator_permission` / `delete_branch_ref`, `cli.commands.start`) supporting isolated detached `git worktree` and temporary sandbox verification, `LocalQualityRunner` differential regression gating, deterministic committable-suggestion application with line-shift relocation and surgical LLM JSON fallback, fail-closed cross-repo/collaborator/workflow-path guards, and hierarchical `auto_merge_fix_prs` (including Personal Author Overrides) (`OP-194`).
- Added `CODEOWNERS` and commit-history Auto-Assign Human Reviewer engine (`github_.auto_assign`, `GitHubClient.request_pull_reviewers` / `list_repository_commits`, `PullRequestSummary.requested_reviewers` / `requested_teams`, `cli.commands.start`) supporting `.github/CODEOWNERS` / `CODEOWNERS` / `docs/CODEOWNERS` last-matching pattern resolution, zero-owner reset rules, rename-aware ownership, commit-history and `@users.noreply.github.com` fallback scoring, author/bot exclusion, and zero-existing-reviewer guards (`OP-193`).
- Added Magic PR Detection-Mode Labels (`openrabbit-budget`, `openrabbit-balanced`, `openrabbit-precise`, `openrabbit-ultra`, plus `macroscope-*` compatibility aliases) and `Always Review PR Labels` webhook trigger dispatch (`review_controls.magic_labels`, `PollEvent.pr_action` / `label_name`, `api.dispatch`, `cli.commands.start`) (`OP-192`).
- Added PR eligibility and per-file/severity filters (`review_controls.eligibility`, `PullRequestRef` transient repo provenance, `SeenPullRequest.automatic_reviews_count`, `prepare_review_controls` / `apply_review_controls` `max_file_size_kb`, and `GitHubPublisher.publish` `min_comment_severity`) enforcing Draft PRs, Dependabot, Cross-Repo/deleted-fork PRs, `skip_authors` (overriding personal settings and `Always Review` labels), `skip_labels`, `skip_target_branches`, `max_automatic_reviews_per_pr` (exempting manual `@openrabbit`, check re-requests, and `ready_for_review`), and Check Run Agent filter inheritance (`OP-191`).
- Added deterministic 5-tier hierarchical settings resolver (`configs.hierarchy.resolve_effective_settings`, `load_and_resolve_effective_settings`, `summarize_multi_repo_governance`, `WorkspaceDefaultsSettings`, and `PersonalAuthorOverrides`) cascading `Built-in Defaults -> Workspace Defaults -> Inherited Policy Repo -> Local Repo .openrabbit/ -> Approvability Frontmatter & Personal Author Overrides` with per-field provenance, `skip_authors` governance clamping, and multi-repo `Mixed` badge summarization (`OP-190`).
- Added Central Policy Repo inheritance and safe Go-style template variable cascade (`configs.policy_inheritance`, `RepositorySettings.policy_repo` / `policy_ref` / `policy_path` / `policy_vars`, `GitHubClient.list_directory_contents`, and `review_controls.glob_paths.parse_ignore_file`) supporting `{{ .RepoName }}`, `{{ .RepoFullName }}`, `{{ .Owner }}`, `{{ .DefaultBranch }}`, and custom variables, bounded TTL caching, whole-file `.openrabbit/ignore` replacement (even when empty), `check-run-agents/**/*.md` and `correctness/**/*.md` relative subfolder overrides, and strict safe-section `config.yml` boundaries (`OP-189`).
- Added Approvability Preview Mode publishing, TOCTOU-safe idempotent GitHub `APPROVE` review submission, paginated GraphQL review-thread querying (`GitHubClient.list_pull_review_threads`), persistent snapshot/audit ledger storage, and automatic Approvability rerun on final `pull_request_review_thread` resolution (`review_controls.approvability_runner`, `cli.commands.start`, `cli.commands.server`) (`OP-188`).
- Added Approvability Policy Engine and `.openrabbit/approvability.md` / `.macroscope/approvability.md` parser (`review_controls.approvability` and `configs.ApprovabilitySettings`) with frontmatter override precedence, rename-safe `never_approve` / `only_approve` / `always_approve` path rules, `permissive` vs `strict` mode thresholds, `min_blocking_severity` (`low`..`critical` and `off`), `eligible_once_threads_resolved` tracking, fail-closed parse/LLM verification, and Macroscope-compatible Check Run conclusions (`OP-187`).
- Added Markdown Check Run Agents parser, scope filter, and concurrent executor (`review_controls.check_run_agents` and `review_controls.glob_paths`) supporting `.openrabbit/check-run-agents/**/*.md` and `.macroscope/check-run-agents/**/*.md` compatibility with relative-path override precedence, glob/author/label/branch filtering, per-run budget caps, required-status-check skipped reporting, and `GitHubCheckRunPublisher` integration (`OP-186`).

## v2.1.0 - 2026-12-09

OpenRabbit v2.1.0 ships GitHub App Architecture, Native Check Runs, and Next-Gen PR UX: 1-click GitHub App Manifest registration, RS256 JWT signing and cached Installation Access Tokens, full GitHub App webhook intake (`installation`, `pull_request_review_comment`, `pull_request_review_thread`, `check_run`, `push`, and `pull_request` `labeled`/`edited`), GitHub Check Runs publishing with 50-annotation batching, PR Description HTML Summary Markers, Walkthrough v2 with Mermaid sequence diagrams, Review Effort `1-5`, and Ticket Compliance verification, Macroscope/CodeRabbit-style inline review comments with verified committable `suggestion` blocks and copyable `AI Prompt` footers, and inline thread reply handling for `"fix it for me"` and `@openrabbit` / `/openrabbit` thread commands.

### GitHub App, Check Runs And Next-Gen PR UX

- Added v2.1 GitHub App, Check Runs, and PR UX security and regression suite (`tests/api/test_v2_1_security_regressions.py`) and hardened nested HTML summary-marker escape stripping (`github_.pr_summary`), Check Run annotation path-traversal filtering (`github_.check_runs`), and Walkthrough v2 Mermaid/table/URL sanitization (`github_.walkthrough`) (`OP-184`).
- Added inline review thread reply trigger handling (`github_.inline_replies`, `api.dispatch`, `cli.commands.start`, `cli.commands.server`), `GitHubClient.get_pull_review_comment` / `create_pull_review_comment_reply`, sanitized `"fix it for me"` and `@openrabbit` / `/openrabbit` thread command parsing, parent `openrabbit-meta` resolution, anti-hijack thread ownership guards, and structured `InlineFixRequest` dispatch (`OP-183`).
- Upgraded inline PR review comments (`github_.inline_comments` and `github_.publisher`) with Macroscope- and CodeRabbit-style severity pills, `file:line` chips, indentation-preserving committable `suggestion` blocks, collapsible `Reply "fix it for me" / AI Prompt` agent footers, and lossless `<!-- openrabbit-meta: ... -->` tags (`OP-182`).
- Upgraded PR Walkthroughs to Walkthrough v2 (`github_.walkthrough`, `cli.commands.describe`, `cli.commands.pr_summary`) with auto-generated Mermaid sequence diagrams, `1-5` Review Effort scoring, collapsible file-change tables, and Linked Issue / Ticket Compliance verification (`OP-181`).
- Added Macroscope- and CodeRabbit-style PR Description HTML Summary Markers (`<!-- OpenRabbit's pull request summary starts here -->` ... `<!-- OpenRabbit's pull request summary ends here -->` and shorthand `<!-- openrabbit:summary:start -->` ... `<!-- openrabbit:summary:end -->`), `GitHubClient.update_pull_request`, `ReviewSettings.auto_summarize_prs` / `post_summary_in_pr_description`, and smart description-vs-sticky-comment summary sync (`github_.pr_summary`, `OP-180`).
- Added GitHub Check Runs publisher (`github_.check_runs`) and `GitHubClient` Check Runs API methods (`create_check_run`, `update_check_run`, `list_check_runs_for_ref`) for `Correctness`, `Security & Quality Gate`, `Approvability` (including Preview Mode), and custom Check Run Agents with automatic 50-annotation batching (`OP-179`).
- Expanded GitHub webhook intake and event routing (`api.dispatch`, `api.server`, `configs.GITHUB_APP_WEBHOOK_EVENTS`) for `installation`, `installation_repositories`, `pull_request_review`, `pull_request_review_comment`, `pull_request_review_thread`, `check_run`, `check_suite`, `push`, and `pull_request` `labeled`/`edited` actions with bot self-trigger guards (`OP-178`).
- Added GitHub App RS256 JWT signing, cached installation access token minting (`github_.app_auth`), and `GitHubClient.from_app_installation` / `resolve_from_settings` support alongside PAT mode (`OP-177`).
- Added 1-click GitHub App Manifest registration (`github_.manifest` and FastAPI `/github-app/setup`, `/github-app/manifest`, `/github-app/callback`, `/github-app/status`) with single-use CSRF state validation and secret-safe `.openrabbit/github_app.json` persistence.

## v2.0.0 - 2026-12-06

OpenRabbit v2.0.0 ships the Next-Gen Core Engine: true parallel LangGraph multi-agent fan-out, a Self-Reflection Critic verifier with 0-5 PR Confidence Scoring, 12-language Tree-sitter AST chunking and symbol extraction, an incremental Codebase Symbol/Call/Import Dependency Graph, a dedicated `bugs` RAG retrieval dimension, Macroscope-style Detection Modes (`budget`, `balanced`, `precise`, `ultra`) with per-PR budget caps, native Anthropic/Gemini/vLLM/LiteLLM adapters with usage telemetry, and dual async SQLite/PostgreSQL persistence with a background worker queue.

### Core Engine v2

- Added the v2.0 Next-Gen Core Engine plan ([docs/release-v2.0-plan.md](docs/release-v2.0-plan.md)) and updated architecture and roadmap specifications for `OP-166` through `OP-234`.
- Fixed `CoordinatorGraph` to execute review agents concurrently via true LangGraph `START` fan-out with reducer-backed `ReviewState.agent_results` accumulation and optional `max_concurrency` throttling.
- Added `SelfReflectionCritic` and `0-5` PR `ConfidenceAssessment` scoring to verify multi-agent findings, boost corroborated cross-agent detections, suppress noise, and report merge risk in `openrabbit review`.
- Expanded Tree-sitter AST chunking and AST-scoped review symbol extraction to 12 languages (`python`, `javascript`, `typescript`, `tsx`, `go`, `rust`, `java`, `c`, `cpp`, `csharp`, `ruby`, `php`).
- Added incremental Codebase Symbol, Call, and Import Dependency Graph (`rag.code_graph`) persisted in `.openrabbit/code_graph.db` with SHA-256 file caching, cross-language import resolution, multi-hop caller/callee/importer ripple-effect queries, and `rag.indexer` chunk metadata enrichment.
- Added dedicated `AgentDimension.bugs` (`RetrievalResult.bugs`) backed by `CodeGraph` cross-file callers, callees, and error contracts, and wired `BugDetectionAgent` to consume `bugs` first.
- Added Macroscope-style Detection Modes (`budget`, `balanced`, `precise`, `ultra`) and per-PR `max_tokens_per_pr` / `max_cost_per_pr_usd` budget guardrails in `ReviewSettings`, `review_pipeline`, and `openrabbit review`.
- Added native `AnthropicClient`, `GeminiClient`, `VLLMClient`, and `LiteLLMClient` adapters with structured token and latency usage telemetry (`LLMUsageRecord` and `ReviewPipelineResult.usage_telemetry`).
- Added dual async `SQLiteStorageBackend` and `PostgresStorageBackend` persistence plus `ReviewJobQueue` (`src/storage/`) and `StorageSettings`.

## v1.10.0 - 2026-12-05

OpenRabbit v1.10.0 ships Webhook and Server Mode: optional self-hosted FastAPI GitHub webhook delivery, fail-closed HMAC-SHA256 signature verification, shared PR and command dispatch, an idempotent workspace-local SQLite delivery ledger, release-blocking security regressions, deployment documentation, and daemon/command reliability fixes.

### Webhook And Server Mode

- Added the v1.10 Webhook and Server Mode plan for optional self-hosted GitHub webhook delivery, signature verification, FastAPI server entrypoint work, shared command dispatch, delivery idempotency, security regressions, deployment docs, and release work.
- Added disabled-by-default webhook security configuration with environment-only secrets, event allowlists, payload bounds, and fail-closed GitHub HMAC-SHA256 signature verification.
- Added an optional localhost-default FastAPI webhook server with health checks, bounded signature-protected GitHub intake, and an `openrabbit server` command while preserving polling mode.
- Routed actionable pull request and `/openrabbit` comment webhooks through the existing polling review handler, persistent command state, review controls, and bounded command retries.
- Added a bounded workspace-local webhook delivery ledger with atomic idempotency claims, duplicate suppression, failed and stale delivery retries, conflict detection, and secret-free processing metadata.

### Reliability And Daemon Fixes

- Fixed Windows daemon liveness detection so `openrabbit stop` terminates a live foreground process instead of removing its metadata as stale.
- Fixed PR comment cursor advancement so failed commands retry without replaying newer successful commands, with a three-attempt bound for unrecoverable failures.

### Documentation

- Added [docs/webhook-server-mode.md](docs/webhook-server-mode.md) and CLI documentation for self-hosted GitHub webhook setup, TLS reverse-proxy exposure, secret and permission boundaries, delivery idempotency, troubleshooting, and polling fallback.

### Security And Regression Coverage

- Added release-blocking webhook security regressions for fail-closed request ordering, configured base-repository validation, fork-head privacy, canonical comment dispatch, replay safety, and polling isolation.

### Release Notes

- Package version is `1.10.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- Existing `.openrabbit/config.yml` files continue to work.
- Webhook mode remains disabled by default until `webhook.enabled: true`, `repository.target`, and the configured secret environment variable are explicitly provided.
- `openrabbit start` polling and GitHub Actions workflows remain fully supported alongside `openrabbit server`.

## v1.9.0 - 2026-08-01

OpenRabbit v1.9.0 ships Repository Maintenance Automation: opt-in label application, deterministic changelog drafts, documentation update suggestions, similar issue lookup, shared workflow controls, release-blocking safety regressions, and user-facing maintenance docs.

### Repository Maintenance Automation

- Added the v1.9 Repository Maintenance Automation plan for opt-in label mutation, changelog draft output, documentation update suggestions, similar issue lookup, shared workflow controls, regressions, docs, and release work.
- Added `openrabbit labels --apply` for opt-in PR label application. The default remains read-only, repository labels are never created, and JSON output reports applied, skipped, and failed labels.
- Added `openrabbit changelog` for read-only release changelog drafts from merged PRs, labels, and bounded local release-note context.
- Added `openrabbit docs` for read-only documentation update suggestions from changed public surfaces, source paths, and added symbols.
- Added `openrabbit similar-issues` for read-only related issue lookup from linked issues, GitHub issue search, PR metadata, changed paths, labels, and local review memory signals.
- Added shared `workflow_controls` metadata for repository maintenance commands so dry-run, write intent, required permissions, file writes, and managed-comment support are auditable.

### Documentation And Automation

- Added repository maintenance automation documentation and a manual GitHub Actions workflow for labels, changelog, docs, and similar issue commands.

### Security And Regression Coverage

- Added maintenance automation security and regression coverage for label mutation safety, changelog and documentation bounds, similar issue privacy, permission failures, and shared workflow controls.

### Release Notes

- Package version is `1.9.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- Existing `.openrabbit/config.yml` files continue to work.
- Maintenance commands remain read-only unless `openrabbit labels --apply` is explicitly used.
- `openrabbit labels --apply` only applies labels that already exist in the repository and never creates repository labels.
- Changelog, docs, and similar issue commands do not mutate files or GitHub in this release.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.

## v1.8.0 - 2026-07-27

OpenRabbit v1.8.0 ships Interactive PR Workflows: stable scriptable command outputs, explicitly managed PR summary and answer publishing, focused line-level ask context, improvement suggestion quality metadata, read-only label proposals, and release-blocking regressions for command safety.

### Interactive PR Workflows

- Added the v1.8 Interactive PR Workflow plan for command JSON outputs, managed PR publishing, line-level ask, improve quality evaluation, label proposals, workflow docs, regressions, and release work.
- Added stable JSON contract markers for `describe`, `ask`, and `improve`, and added `openrabbit improve --format json`.
- Added explicit `managed_summary` metadata to `openrabbit describe` output so `--publish` runs report the managed marker, created/updated status, comment ID, and comment URL.
- Added opt-in managed answer publishing for `openrabbit ask --publish` with stable `managed_answer` metadata and idempotent marker comment updates.
- Added line-focused `openrabbit ask --file ... --line ...` context with changed-line validation and `ask_focus` metadata.
- Added `suggestion_quality` metadata to `openrabbit improve` output with raw, grounded, kept, dropped, and drop-reason counts for noisy or unsafe suggestions.
- Added read-only `openrabbit labels` output for PR label proposals with reasons, confidence, repository-label availability, and stable JSON.

### Documentation And Automation

- Added interactive PR workflow documentation and a manual GitHub Actions example for `describe`, `ask`, `improve`, and `labels`.

### Security And Regression Coverage

- Added v1.8 regression coverage for interactive JSON contracts, managed comment markers, read-only label boundaries, and privacy-safe label proposal summaries.

### Release Notes

- Package version is `1.8.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- Existing `.openrabbit/config.yml` files continue to work.
- Interactive `describe`, `ask`, and `labels` commands remain read-only unless an explicit supported publish flag is used.
- Managed PR comments use stable OpenRabbit markers and update in place.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.

## v1.7.0 - 2026-07-26

OpenRabbit v1.7.0 ships Context Precision: more focused repository RAG, explicit source budgets, connector relevance scoring, bounded large-file summaries, richer eval metrics, and troubleshooting guidance for missing or noisy context.

### Context Precision

- Added structured context precision diagnostics for model-facing commands, including candidate counts, selected sources, selected reasons, dropped reasons, score summaries, connector availability, source budgets, and prompt-packing estimates.
- Improved repository RAG planning so changed files, changed symbols, related tests, nearby paths, scoped guideline files, and architecture docs are preferred before broad semantic context.
- Added shared prompt source budgets for changed-line evidence, compressed diff evidence, repository RAG, connector snippets, PR memory, linked GitHub issues, and local quality diagnostics.
- Added deterministic connector relevance scoring for linked issue keys, changed paths, changed symbols, repository handles, source kind, provider score, and PR text overlap.
- Added visible summaries for oversized low-risk files so generated docs, lock-style files, and manifests can stay bounded while risky code diffs remain visible.

### Evaluation And Documentation

- Expanded `openrabbit eval` with context precision fields and dashboard summaries for selected sources, selected reasons, RAG and connector contribution, relevance scores, source-budget usage, budget overages, prompt tokens, and large low-risk summaries.
- Added a packaged v1.7 context precision benchmark corpus for changed-symbol context, linked connector evidence, and large low-risk summary scenarios.
- Added `docs/context-precision.md` for retrieval reasons, source budgets, connector relevance, eval interpretation, missing context, noisy context, budget pressure, and privacy boundaries.
- Updated README, RAG, connector, eval, benchmark, GitHub Actions, PR-Agent gap analysis, and release planning docs for v1.7.0.

### Security And Privacy

- Added regressions for connector request metadata redaction, fail-open error redaction, source-budget isolation, skipped-path context behavior, prompt bounds, and privacy-safe context packing diagnostics.
- Sanitized connector request metadata before optional connectors receive PR title, body, or linked issue text.
- Preserved local-first defaults: Qdrant remains optional, connectors remain disabled by default, and connector snippets stay bounded, redacted, source-labeled, untrusted, and fail open.

### Release Notes

- Package version is `1.7.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- Existing `.openrabbit/config.yml` files continue to work.
- Eval reports remain local artifacts and do not include raw prompt text, raw tool output, API keys, credentials, or unbounded connector bodies.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.

## v1.6.0 - 2026-07-22

OpenRabbit v1.6.0 ships Connector Intelligence: disabled-by-default MCP, MCP-backed web search, Jira, Linear, and multi-repo context that can enrich review, describe, ask, improve, and eval workflows while preserving local-first defaults.

### Connector Intelligence

- Added disabled-by-default connector configuration, a connector registry, and `openrabbit connector-health` for read-only MCP, web search, multi-repo, Jira, and Linear readiness checks.
- Added an optional MCP client runtime for configured stdio and Streamable HTTP servers, with approved tool/resource allowlists, bounded timeouts, fail-open behavior, sanitized MCP snippets, and optional `poetry install --with connectors` SDK installation.
- Added an MCP-backed web search connector flow that routes through configured MCP servers, blocks code-like private queries by default, normalizes source-labeled results, and keeps direct vendor SDK clients out of the core package.
- Added Jira and Linear connector runtimes for linked issue reads plus opt-in managed issue-tracker summary comments.
- Added explicit multi-repo local context loading for configured sibling repositories without auto-cloning or arbitrary organization scans.
- Wired enabled connector snippets into `review`, `describe`, `ask`, and `improve` prompt context, with untrusted-source labeling, deduplication, provenance, and eval connector totals.
- Added connector security, privacy, and regression tests for redaction, fail-open reads, auth/rate-limit failures, malformed responses, sanitized write failures, and duplicate managed-comment prevention.
- Expanded connector setup documentation, generated config comments, permission boundaries, and `connector-health` troubleshooting for MCP, web search, multi-repo, Jira, and Linear.

### Review Stability And Automation

- Stabilized real-world review memory and ranking by ignoring agent category drift in finding fingerprints, merging repeated audit-trail and pagination findings, and loading repository guideline files directly when Qdrant/RAG context is unavailable.
- Hardened `openrabbit improve --publish` so placeholder fixes and snippets that introduce unavailable `require_*` security dependencies are dropped instead of being posted to GitHub.
- Added daemon lifecycle support with `openrabbit start --once`, local daemon PID metadata, stale-state cleanup, and a working `openrabbit stop --workspace ...` command.
- Switched user-facing PR comment command examples and managed summary follow-ups to `/openrabbit ...`, while retaining legacy mention-trigger compatibility.

### Release Notes

- Package version is `1.6.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- Existing `.openrabbit/config.yml` files continue to work.
- Optional connectors remain disabled by default and must be enabled explicitly.
- Connector secrets must live in environment variables named by config, not inline YAML values.
- Qdrant remains optional for RAG context and reviews still fall back to diff-only mode when unavailable.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.

## v1.5.0 - 2026-07-17

OpenRabbit v1.5.0 closes the CodeRabbit-parity planning phase with stronger PR memory, command-driven summaries, local quality evidence, AST-scoped review controls, dashboard-ready eval reports, and optional knowledge connector boundaries.

### PR Memory And Conversation Context

- Added sanitized GitHub PR conversation history for `review`, `describe`, `ask`, and `improve`, including reviews, inline review comments, issue comments, and commits.
- Added stale finding transitions so repeated reviews can distinguish new, still-present, possibly-fixed, and stale findings more clearly.
- Added clearer review summary output for previous review SHA, memory context, and status counts.

### PR Commands And Managed Summaries

- Expanded polling-mode PR comment commands with `/openrabbit ignore`, `/openrabbit summary`, and `/openrabbit configuration`.
- Added persisted ignore state and secret-safe configuration replies for polling mode.
- Added managed PR walkthrough summaries through `openrabbit describe --publish` and `/openrabbit summary`, updating one stable OpenRabbit summary comment instead of posting duplicates.

### Local Quality Gates

- Added optional local execution for Ruff, mypy, pytest, Bandit, Semgrep, ESLint, and npm test.
- Added safe auto-detection, known command definitions, per-tool timeouts, bounded process output, and structured diagnostics without arbitrary shell configuration.
- Added quality gate evidence to review agent prompts, CLI summaries, and JSON/Markdown eval reports.
- Added setup, detection, safety, and provider privacy-boundary documentation.

### Review Controls

- Added AST-scoped review instructions for Python, JavaScript, and TypeScript symbols.
- Added prompt controls that combine path guidance, diff evidence, and AST matches without starving changed-line evidence.
- Added CLI summary fields for matched AST rules, unsupported AST files, and sanitized review-control warnings.
- Added docs for path and symbol matching, source loading limits, provenance, and untrusted repository text handling.

### Evaluation And Dashboards

- Added repeatable eval scenario groups.
- Added dashboard-ready JSON sections for cards, charts, command outcomes, context sources, tool findings, trend data, and scenario groups.
- Added Markdown dashboard sections for local evaluation reports.
- Added documentation for using eval reports as local quality evidence without sending code to a hosted analytics service.

### Knowledge Connector Design

- Added dependency-free optional knowledge connector contracts for future MCP, web search, multi-repo, Jira, Linear, and document context sources.
- Added prompt-safe connector item sanitization, finite score normalization, bounded output, deterministic ordering, and coverage gates.
- Documented privacy rules, fail-open behavior, read-only health checks, future configuration shape, and adapter acceptance rules.

### Documentation

- Updated README coverage for local quality gates, AST review controls, eval dashboard reports, managed PR summaries, and optional knowledge connector contracts.
- Added local quality gate, AST review control, eval reporting, and optional knowledge connector documentation.
- Updated GitHub Actions release pinning guidance and PR-Agent gap analysis for v1.5.
- Added v1.5 release notes and plain-text changelog archive entry.

### Release Notes

- Package version is `1.5.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- SQLite remains the only required memory backend.
- Qdrant remains optional for RAG context and reviews still fall back to diff-only mode when unavailable.
- Optional knowledge connectors are design-time extension points only in this release and add no mandatory external services.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.

## v1.4.0 - 2026-07-08

OpenRabbit v1.4.0 strengthens repository context, automation safety, provider diagnostics, PR exploration output, and release-quality evaluation evidence.

### Context Intelligence

- Improved RAG retrieval planning with changed-file, changed-symbol, directory, guideline, and semantic retrieval reasons.
- Added deterministic context packing so review prompts prefer directly relevant changed files, scoped guidelines, and nearby code context.
- Added context-source reasons to verbose review output so users can see why indexed files were included.

### Automation

- Added polling controls for bounded concurrent reviews, review cooldowns, and changed-file skip thresholds.
- Added structured daemon logs for review started, skipped, completed, and failed events.
- Hardened the GitHub Actions self-hosted runner recipe with dry-run defaults, Qdrant health checks, pinned release refs, and troubleshooting notes.

### Model Providers

- Added `openrabbit model-health` to verify Ollama, official OpenAI, and OpenAI-compatible providers before running a full PR review.
- Added provider setup documentation for health checks, missing API keys, invalid base URLs, stopped local servers, and empty model responses.
- Clarified that future local serving adapters belong behind extension points, while current runtime providers use the shared LLM client factory.

### PR Exploration

- Added `--format text|markdown|json` to `openrabbit describe`.
- Added `--format text|markdown|json` to `openrabbit ask`.
- Added deterministic JSON output for scripts and Markdown output for reports or future safe publish flows.

### Evaluation

- Added `openrabbit eval --compare` to compare current PR regression logs against a previous JSON report.
- Added `openrabbit eval --expectations` for expected min/max finding counts and category assertions.
- Added JSON and Markdown report sections for trend deltas and assertion results.

### Documentation

- Updated README coverage for provider health checks, structured describe/ask output, GitHub Actions, and eval comparison/assertions.
- Added v1.4 release notes and plain-text changelog archive entry.
- Updated PR-Agent gap analysis and GitHub Actions examples for the v1.4 release.

### Release Notes

- Package version is `1.4.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- SQLite remains the only required memory backend.
- Qdrant remains optional for RAG context and reviews still fall back to diff-only mode when unavailable.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.

## v1.3.0 - 2026-07-08

OpenRabbit v1.3.0 adds local memory maintenance and the first CodeRabbit-style knowledge sources while keeping the platform local-first and service-light.

### Memory Maintenance

- Added memory export for deterministic, secret-safe repository memory snapshots.
- Added memory pruning by date for local SQLite review runs and findings.
- Added `openrabbit memory --learnings` to inspect active local repository learnings.
- Added explicit `/openrabbit learn ...` support in polling mode so maintainers can store durable review instructions.

### Memory Backend Design

- Added memory backend extension documentation for future graph and vector memory plugins.
- Kept SQLite as the only required runtime memory backend.
- Documented adapter boundaries so graph/vector stores can enrich memory later without becoming mandatory services.

### Repository Knowledge

- Added automatic guideline detection for `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.cursorrules`, `.github/copilot-instructions.md`, `.github/instructions/*.instructions.md`, `.windsurfrules`, and `.rules/**`.
- Added path-local guideline scope metadata so prompt context can show where repository rules apply.
- Preserved `.openrabbit/*` rules and legacy `.codereviewer/*` rule indexing.
- Added prompt labels and provenance metadata for repository guideline context.

### Linked Issue Context

- Added GitHub linked issue parsing from PR title, PR body, commit messages, and head branch metadata.
- Added compact linked issue context with title, state, labels, URL, and body preview.
- Included linked issue context in review, describe, ask, and improve prompts.
- Continued reviews when linked issue lookup fails, logging a warning instead of failing PR parsing.

### Evaluation

- Extended `openrabbit eval` JSON and Markdown reports with v1.3 context fields: memory context, active learning count, guideline sources, and linked issue count.
- Added totals for learnings, linked issues, and unique guideline sources.
- Added regression coverage for memory maintenance, learnings, guideline detection, linked issue context, and eval context fields.

### Documentation

- Added repository guideline documentation.
- Added memory backend design documentation.
- Updated README coverage for local learnings, guideline detection, linked issue context, and v1.3 eval fields.
- Added v1.3 release notes and plain-text changelog archive entry.

### Release Notes

- Package version is `1.3.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- SQLite remains the only required memory backend.
- Graph/vector memory, MCP, web search, Jira/Linear, SAST, dashboards, and autofix remain planned for later phases.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.

## v1.2.0 - 2026-07-07

OpenRabbit v1.2.0 adds PR memory, incremental re-review, command-driven automation, stronger repository context controls, and repeatable PR-based quality logs.

### Review Memory And Re-Review

- Added local PR conversation memory for prior review findings, review comments, issue comments, commits, and prompt-ready PR history.
- Added finding fingerprints so review runs can classify findings as new, still present, or possibly fixed.
- Added incremental review mode so repeated reviews avoid reposting unchanged findings.
- Added full review mode for intentionally republishing all grounded findings.

### Improve Publishing And PR Commands

- Added explicit `openrabbit improve --publish` support for grounded suggestions.
- Added GitHub suggestion blocks for concrete replacement snippets and grouped broader suggestions in review bodies.
- Added PR comment command handling in polling mode for `/openrabbit review`, `full review`, `improve`, `ask`, `pause`, and `resume`.
- Added local paused-state and command cursor persistence under `.openrabbit/`.

### Repository Context And Controls

- Added `openrabbit index --health` for Qdrant connectivity and collection checks.
- Added changed-symbol retrieval hints and all-changed-file source filtering for RAG.
- Added context provenance in review summaries so users can see which indexed files influenced a run.
- Added CodeRabbit-style review controls for `chill` and `assertive` profiles, path include/exclude filters, path-specific instructions, max-file and max-line limits, generated-file defaults, and skipped-path reporting.

### Evaluation

- Added `openrabbit eval` to run selected PRs as dry-run regression scenarios.
- Added JSON and Markdown quality logs that capture command, PR, provider, model, context mode, findings, categories, dropped findings, skipped paths, runtime, and failures.

### Documentation

- Updated README coverage for PR memory, incremental review, improve publishing, PR commands, RAG health checks, review controls, and eval logs.
- Updated GitHub Actions and PR-Agent gap documentation for the new review automation and quality evidence loop.

### Release Notes

- Package version is `1.2.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- The fine-tuning dependency group remains optional and is intended for GPU environments.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.

## v1.1.0 - 2026-07-06

OpenRabbit v1.1.0 expands the local-first reviewer with PR exploration commands, API-provider support, stronger config ergonomics, and benchmark corpus support.

### Review Workflow

- Added `openrabbit describe` for read-only PR summaries, changed-file walkthroughs, risk areas, and testing focus.
- Added `openrabbit ask` for evidence-based questions about a pull request using diff, metadata, changed-line evidence, and retrieved repository context.
- Added `openrabbit improve` for grounded, read-only improvement suggestions on changed lines.
- Added changed-line evidence and grounding so model output is filtered to changed files and changed new-side lines.
- Added token-aware PR diff compression for larger pull requests.

### Model Providers

- Added a shared model-provider contract across the review and PR exploration commands.
- Added support for the official OpenAI API provider.
- Added support for OpenAI-compatible base URLs for local gateways, self-hosted runtimes, and compatible hosted endpoints.
- Added provider API-key handling through environment-variable names instead of inline config secrets.

### Configuration

- Added layered config loading with built-in defaults, optional `~/.openrabbit/config.yml`, repository config, and `OPENRABBIT_...` environment overrides.
- Preserved legacy `.codereviewer/config.yml` compatibility while keeping `.openrabbit/config.yml` as the preferred repo config.
- Added Windows persistent environment fallback for GitHub tokens and model API keys.

### Automation And Evaluation

- Added a copyable GitHub Action recipe for self-hosted or configured-runner review workflows.
- Added a packaged v1.1 benchmark corpus covering security, authorization, performance, correctness, test-coverage, and large-diff review cases.
- Added loader validation and tests for the packaged benchmark corpus.

### Documentation

- Updated README coverage for current CLI commands, API providers, config layering, GitHub Actions, and benchmark usage.
- Added model provider documentation for Ollama, OpenAI, and OpenAI-compatible endpoints.
- Added benchmark corpus documentation and v1.1 release notes.
- Updated the PR-Agent gap analysis to reflect completed v1.1 capabilities and remaining roadmap items.

### Release Notes

- Package version is `1.1.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- The fine-tuning dependency group remains optional and is intended for GPU environments.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.

## v1.0.0 - 2026-07-01

OpenRabbit v1.0.0 is the first complete release of the self-hosted AI pull request reviewer. It ships the full local-first review loop: GitHub polling, repository-aware retrieval, multi-agent analysis, comment ranking, fine-tuning utilities, benchmark tooling, and release-ready documentation.

### Foundation

- Added the Python package layout, Typer CLI, configuration loader, Dockerfile, Docker Compose setup, and test infrastructure.
- Added Ruff, Black, mypy, pytest, coverage, and CI validation.
- Added repository initialization templates for `.codereviewer/` configuration files.

### GitHub Integration

- Added GitHub REST client models, pull request parsing, diff extraction, repository discovery, polling state, and comment publishing support.
- Added manual review command support for targeted PR review and dry-run workflows.
- Added polling state persistence so updated PRs and commits can be detected across runs.

### Repository-Aware RAG

- Added repository scanning, language-aware chunking, embedding generation, Qdrant indexing, and retrieval.
- Added support for indexing source files, tests, docs, architecture notes, coding rules, security rules, and review examples.
- Added focused tests for scanner, chunker, embeddings, vector store, indexer, and retriever behavior.

### Multi-Agent Review

- Added security, performance, bug detection, architecture, and test coverage agents with typed finding contracts.
- Added a coordinator for parallel agent execution and result aggregation.
- Added ranking logic for deduplication, severity weighting, and low-signal filtering.

### Fine-Tuning Pipeline

- Added dataset loading, cleaning, instruction formatting, evaluation, QLoRA trainer configuration, training entry point, and adapter packaging.
- Added optional fine-tuning dependencies so normal installs stay lightweight.
- Added `openrabbit install-model` for installing the OpenRabbit reviewer adapter.

### Evaluation And Release

- Added benchmark schemas, runners, scorers, precision and recall reporting, and per-agent timing instrumentation.
- Added cross-platform smoke tests for Linux, macOS, and Windows.
- Updated README and CONTRIBUTING for the v1.0.0 workflow, commands, configuration, benchmarks, and contributor checks.
- Added CI validation for linting, formatting, type checking, tests, coverage, Docker build, Docker Compose config, and install smoke checks.

### Release Notes

- Package version is `1.0.0`.
- Python support is `>=3.12,<3.14`.
- The fine-tuning dependency group remains optional and is intended for GPU environments.
- PyPI publishing requires a `PYPI_TOKEN` repository secret.
