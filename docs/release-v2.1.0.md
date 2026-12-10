# OpenRabbit v2.1.0 Release Notes

OpenRabbit `v2.1.0` delivers the GitHub App, Check Runs, and Next-Gen PR UX milestone (`OP-176` through `OP-185`), bringing commercial-grade GitHub integration and developer ergonomics to 100% self-hosted deployments.

## Included In v2.1.0

- **1-Click GitHub App Manifest Registration (`OP-176`)**: Self-hosted operators can register a dedicated GitHub App via `/github-app/setup` with single-use CSRF state tokens, optional `OPENRABBIT_SETUP_TOKEN` re-registration authorization, and `0o600` atomic `.openrabbit/github_app.json` credential persistence.
- **RS256 App JWT & Installation Access Tokens (`OP-177`)**: `GitHubAppInstallationAuth` signs short-lived RS256 App JWTs, caches installation tokens with per-installation async locks, and automatically refreshes on `401` in `GitHubClient` while keeping PAT mode fully supported.
- **Full GitHub App Webhook Suite (`OP-178`)**: `api.dispatch` and `api.server` handle `installation`, `installation_repositories`, `pull_request` (`labeled`, `edited`), `pull_request_review`, `pull_request_review_comment`, `pull_request_review_thread`, `check_run`, `check_suite`, and `push` events with bot self-trigger loop guards and foreign `app_id` filtering.
- **GitHub Check Runs Publisher (`OP-179`)**: `GitHubCheckRunPublisher` reports `OpenRabbit - Correctness`, `OpenRabbit - Security & Quality Gate`, `OpenRabbit - Approvability` (including Preview Mode), and custom Check Run Agents with automatic 50-annotation batching and `403` PAT fallback.
- **PR Description HTML Summary Markers (`OP-180`)**: `sync_pr_summary` and `inject_pr_description_summary` inject and update summaries between `<!-- OpenRabbit's pull request summary starts here -->` and `<!-- OpenRabbit's pull request summary ends here -->` (or shorthand markers), falling back cleanly to a single sticky PR comment when human descriptions omit markers.
- **Walkthrough v2 (`OP-181`)**: Adds `1-5` `ReviewEffortEstimate` scoring, `evaluate_ticket_compliance` verification against linked GitHub issues, collapsible file-change tables, and sanitized Mermaid `sequenceDiagram` rendering.
- **Inline Committable Suggestions & Agent Prompts (`OP-182`)**: `format_inline_review_comment` renders severity pills, `file:line` location chips, verified indentation-preserving GitHub `suggestion` blocks, collapsible `Reply "fix it for me" or copy this AI Prompt` footers, and lossless `<!-- openrabbit-meta: ... -->` metadata.
- **Inline Reply Trigger Handling (`OP-183`)**: `InlineReplyProcessor` resolves parent thread metadata, enforces bot-authorship anti-hijack guards, strips quoted footers and code fences, preserves multiline instructions, rejects negated/first-person phrases, and dispatches `"fix it for me"` (`InlineFixRequest`), thread-scoped Q&A, learnings, and PR commands.
- **v2.1 Security & Regression Suite (`OP-184`)**: Release-blocking end-to-end tests across manifest CSRF/XSS/auth, private-key redaction, webhook loop guards, nested summary-marker escape stripping, Check Run path-traversal filtering, and Walkthrough v2 Markdown/Mermaid sanitization.

## Next Releases

- `v2.2.0`: Markdown Check Run Agents (`.openrabbit/check-run-agents/*.md`), Approvability Policy Engine (`.openrabbit/approvability.md`, Preview Mode, thread-resolve auto-rerun), Central Policy Repo inheritance, Workspace/Repo/Personal overrides, magic PR labels, Auto-assign reviewer, and Sandboxed Fix Agent (`"fix it for me"` Fix PRs + Auto-Merge).
- `v2.3.0`: Deterministic Secret/SCA/SBOM/IaC scanners, AST Code Health & blocking `A-F` Quality Gates, emoji reaction adaptive learning, Stacked PR awareness, and Executive `Status` + DORA analytics.
