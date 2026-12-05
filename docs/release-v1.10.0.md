# OpenRabbit v1.10.0 Release Notes

OpenRabbit v1.10.0 ships optional self-hosted Webhook and Server Mode while preserving local-first defaults, outbound-only polling, and GitHub Actions workflows. Teams operating an HTTPS reverse proxy can now receive push-based GitHub pull request and `/openrabbit` comment webhooks directly on their own infrastructure.

## Highlights

- Added `openrabbit server` and a localhost-default FastAPI webhook receiver (`GET /health`, `POST /webhooks/github`) with disabled OpenAPI docs and bounded streaming payload guards.
- Added fail-closed `webhook` configuration with environment-only secret resolution (`GITHUB_WEBHOOK_SECRET`), inline-secret rejection, event allowlists (`ping`, `pull_request`, `issue_comment`), and constant-time HMAC-SHA256 verification.
- Routed actionable pull request and `/openrabbit` issue-comment webhooks into the shared workspace review handler, PR memory, and command-cursor retry state used by `openrabbit start`.
- Added `.openrabbit/webhook-deliveries.sqlite3` for atomic `X-GitHub-Delivery` claims, duplicate suppression, failed/stale retry handling, conflict rejection, and secret-free metadata retention.
- Added release-blocking webhook security regressions covering validation ordering, configured base-repository enforcement, fork-head metadata stripping, canonical PR fetches, and polling isolation.
- Fixed Windows foreground daemon PID liveness detection in `openrabbit stop` and bounded failed PR command retries before advancing the comment cursor.
- Added [docs/webhook-server-mode.md](webhook-server-mode.md) covering TLS reverse-proxy setup, GitHub webhook configuration, troubleshooting, and polling fallback guidance.

## Upgrade Notes

- Package version is `1.10.0`.
- Python support remains `>=3.12,<3.14`.
- The default model provider remains Ollama.
- Existing `.openrabbit/config.yml` files continue to work without changes.
- Webhook mode is disabled by default (`webhook.enabled: false`).
- `openrabbit start` polling and GitHub Actions recipes remain supported and unchanged.
- Qdrant remains optional; reviews fall back cleanly to diff-only context when Qdrant is not running.

## Validation

The release branch passes:

- `python -m pytest`
- `python -m mypy src`
- `python -m ruff check src tests`
- `python -m black --check src tests`
- `python scripts/smoke_test.py`
- `poetry build`

The release workflow also checks that a `v1.10.0` tag matches the package version before publishing artifacts.

## Next Phase Preview (v2.0+)

Planned next-generation platform milestones include:

- True parallel LangGraph fan-out, Self-Reflection Critic verification, and 12-language AST dependency graph ripple-effect analysis (`v2.0`).
- GitHub App 1-click Manifest installation, native GitHub Check Runs, PR description HTML summary markers, Mermaid sequence diagrams, and `"fix it for me"` / `AI Prompt` inline blocks (`v2.1`).
- Markdown Check Run Agents, Approvability policy engine, Central Policy Repo inheritance, and auto-merging Fix PRs (`v2.2`).
- Deterministic Secrets/SCA/IaC/Code Health Quality Gates, Stacked PR awareness, Multi-Repo Web Platform UI, Inbound MCP Server, and VS Code Extension (`v2.3` through `v2.5`).
