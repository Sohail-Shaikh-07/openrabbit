# OpenRabbit

OpenRabbit is a local-first AI pull request reviewer for GitHub repositories. You run it on your own machine, point it at a repo, and use a local model to inspect pull request diffs with repository context.

The core trade-off is privacy and ownership: source code is reviewed on your laptop or server, with Ollama as the default model runtime and Qdrant as the repository context store.

## What Works Today

| Area | Current capability |
| --- | --- |
| CLI | `init`, `index`, `model-health`, `connector-health`, `review`, `describe`, `ask`, `improve`, `labels`, `changelog`, `docs`, `similar-issues`, `eval`, `start`, `stop`, `server`, `install-model`, `--quiet`, `--verbose`, `--version` |
| Configuration | Built-in defaults, Workspace defaults, Central Policy Repo inheritance (`policy_repo`, template variables, `.openrabbit/ignore`), `~/.openrabbit/config.yml`, repo `.openrabbit/config.yml`, Personal Author Overrides, `OPENRABBIT_...` environment overrides, Windows persistent env fallback |
| GitHub | 1-click GitHub App Manifest registration, RS256 App JWT and Installation Access Tokens, PAT auth, native GitHub Check Runs (`Correctness`, `Security & Quality Gate`, `Approvability`, and Markdown `.openrabbit/check-run-agents/*.md`), Approvability Engine (`.openrabbit/approvability.md`, Preview Mode, thread-resolve auto-rerun), Stacked PR detection and incremental slice diffing, `CODEOWNERS` + commit-history Auto-Assign Reviewer, Magic Detection-Mode & Always-Review PR labels, PR Description HTML Summary Markers, Walkthrough v2, committable inline `suggestion` blocks, Sandboxed Fix Agent (`"fix it for me"` stacked Fix PRs + green-CI Auto-Merge), and Finishing Touches (`/openrabbit test`, `/openrabbit docstrings`, `/openrabbit fix-ci`) |
| Model layer | Shared provider contract for Ollama, Anthropic, Google Gemini, vLLM, LiteLLM, official OpenAI, and OpenAI-compatible endpoints with per-PR token/cost caps and usage telemetry |
| Agents | True parallel LangGraph Security, Performance, Architecture, Bug, and Test Coverage agents with Self-Reflection Critic verification, `0-5` Merge Confidence scoring, and `budget`/`balanced`/`precise`/`ultra` Detection Modes |
| Prompting | Changed-line evidence first, token-aware PR diff compression, low-risk large-file summaries, shared source budgets for RAG, connectors, memory, linked issues, and quality gates, strict JSON contract, no speculative findings |
| Ranking | Severity/confidence scoring, duplicate removal, changed-line grounding |
| Quality gates | Blocking `A`-`F` Quality Gates (`security`, `reliability`, `maintainability`, `duplication`, `overall`), OWASP Top 10 2021 / MITRE CWE / AICPA SOC2 compliance mapping, 12-language AST Code Health (`HLTH001`-`HLTH004`), PR Secret scanner (`SEC001`-`SEC013`), OSV.dev SCA + CycloneDX 1.5 / SPDX 2.3 SBOMs, GitHub Actions / Docker / K8s / Terraform IaC scanner (`IAC001`-`IAC010`), plus optional local Ruff, mypy, pytest, Bandit, Semgrep, ESLint, and npm test execution |
| PR memory | Local SQLite review memory, emoji reaction (`+1`/`-1`) and thread-reply adaptive confidence learning (`AdaptiveFeedbackStore`), finding fingerprints, re-review status labels, sanitized GitHub PR conversation context |
| Engineering analytics | Executive `Status` workstream areas, 7-category focus breakdown, `Release Ref Patterns` window summaries, 4-key DORA metrics (`elite`/`high`/`medium`/`low`), PR turnaround/review velocity, and scheduled Slack Block Kit / Discord Embed digests |
| Web platform | React 19 + TypeScript + Tailwind CSS v4 control plane (`openrabbit server --ui`) with GitHub OAuth 2.0 + PKCE (`S256`) / local bootstrap operator auth, 4-tier RBAC, scoped `or_live_...` API keys, live SSE updates, Multi-Repo Bulk Governance Settings (`Mixed` state resolution), Personal & Workspace Settings, Unified Stacked PR Inbox, Deep PR Review Inspector, Approvability Center + Preview Mode simulator, Security Scorecards + SBOM + OWASP/CWE/SOC2 Compliance exports, Executive Status & DORA Analytics UI, and Repository Learnings + `CodeGraph` Ripple Explorer |
| RAG | Repository scanner, chunker, embeddings, Qdrant vector store, indexing CLI, automatic review context loading, repository guideline detection, optional knowledge connector contracts, disabled-by-default connector health checks, connector context for model-facing commands, context precision diagnostics |
| Fine-tuning | QLoRA training, dataset cleaning/formatting, evaluation, adapter packaging |
| Benchmarks | Benchmark runner, scorer, profiler, and packaged v1.1 regression corpus |

## Requirements

- Python 3.12 or 3.13
- Poetry, or `pip` for a local package install
- GitHub personal access token with access to the target repository
- Ollama for local review inference
- Qdrant for repository indexing
- Docker, optional, for running Qdrant locally
- OpenAI or OpenAI-compatible API key, optional, only when using hosted or gateway providers

## Install

From the OpenRabbit repository:

```bash
poetry install
poetry run openrabbit --help
```

Or install into your user Python environment:

```bash
python -m pip install --user .
openrabbit --help
```

If the `openrabbit` command is not found after `pip install --user`, make sure your Python user scripts directory is on `PATH`.

## Model Setup

See [docs/model-providers.md](docs/model-providers.md) for the full provider setup guide, secret handling rules, environment overrides, and troubleshooting.

OpenRabbit uses Ollama by default. For a base-model test before fine-tuning:

```bash
ollama pull qwen2.5-coder:7b
ollama run qwen2.5-coder:7b
openrabbit model-health --workspace .
```

Then set `.openrabbit/config.yml` to:

```yaml
model:
  provider: ollama
  model_name: qwen2.5-coder:7b
  base_model: qwen2.5-coder:7b
```

When you have packaged a fine-tuned adapter as an Ollama model, switch `model_name` to that local model name:

```yaml
model:
  provider: ollama
  model_name: openrabbit-reviewer-v1
  base_model: qwen2.5-coder:7b
```

See [docs/model-finetuning.md](docs/model-finetuning.md) for the Colab training flow, Hugging Face adapter packaging, Ollama import, and local configuration.

### OpenAI Provider

If you want to use the official OpenAI API instead of local Ollama, set the API key in your shell and switch the provider:

PowerShell:

```powershell
setx OPENAI_API_KEY "sk_your_key_here"
```

macOS/Linux:

```bash
export OPENAI_API_KEY="sk_your_key_here"
```

`.openrabbit/config.yml`:

```yaml
model:
  provider: openai
  model_name: gpt-4.1-mini
  api_key_env: OPENAI_API_KEY
```

Do not put the API key value in `.openrabbit/config.yml`. OpenRabbit rejects inline model secrets such as `model.api_key`; it reads the variable named by `model.api_key_env` and sends it only in the provider request header. For custom endpoint roots, use the OpenAI-compatible provider below. More detail is in [docs/model-providers.md](docs/model-providers.md).

### OpenAI-Compatible Provider

Use `openai-compatible` for gateways that expose a `/v1/chat/completions` API, such as vLLM OpenAI server, LiteLLM, OpenRouter-style endpoints, local gateways, or enterprise model gateways.

PowerShell:

```powershell
setx OPENAI_COMPATIBLE_API_KEY "your_gateway_key_here"
```

macOS/Linux:

```bash
export OPENAI_COMPATIBLE_API_KEY="your_gateway_key_here"
```

`.openrabbit/config.yml`:

```yaml
model:
  provider: openai-compatible
  model_name: openai/gpt-oss-20b
  base_url: http://localhost:8000/v1
  api_key_env: OPENAI_COMPATIBLE_API_KEY
```

`base_url` should be the endpoint root, without `/chat/completions`. For local servers that do not enforce authentication, set the configured environment variable to a harmless placeholder such as `local-key`; OpenRabbit still sends it only in the request header. See [docs/model-providers.md](docs/model-providers.md) for examples and troubleshooting.

## GitHub Token Setup

OpenRabbit reads the token in this order:

1. `OPENRABBIT_GITHUB__TOKEN`
2. The environment variable named by `github.token_env` in `.openrabbit/config.yml`, default `GITHUB_TOKEN`
3. On Windows, persistent User or Machine environment variables when the current shell has stale env state

PowerShell:

```powershell
setx GITHUB_TOKEN "github_pat_your_token_here"
```

Open a new terminal after `setx`. OpenRabbit also checks persistent Windows User and Machine environment variables, so the token can still be found even when the current shell has stale environment state.

macOS/Linux:

```bash
export GITHUB_TOKEN="github_pat_your_token_here"
```

## Repository Setup

Inside the repository you want OpenRabbit to review:

```bash
openrabbit init
```

This creates:

```text
.openrabbit/
  config.yml
  architecture.md
  coding_rules.md
  security_rules.md
  review_examples.md
  ignore.txt
  .gitignore
```

A minimal config:

```yaml
review:
  security: true
  performance: true
  architecture: true
  bug: true
  test_coverage: true
  style: false
  profile: assertive
  path_include: []
  path_exclude: []
  path_instructions: []
  ast_instructions: []
  max_files: 80
  max_changed_lines: 4000
  include_generated: false

model:
  provider: ollama
  model_name: qwen2.5-coder:7b
  base_model: qwen2.5-coder:7b

polling:
  interval_seconds: 60
  max_concurrent_reviews: 1
  review_cooldown_seconds: 0
  # Optional daemon-side size guard. Leave empty to let review.max_files and
  # review.max_changed_lines handle size inside the review pipeline.
  # max_changed_files: 250

github:
  token_env: GITHUB_TOKEN

webhook:
  enabled: false
  secret_env: GITHUB_WEBHOOK_SECRET
  allowed_events: [ping, pull_request, issue_comment]
  max_payload_bytes: 1048576

repository:
  target: owner/repo

memory:
  enabled: true
  # Local SQLite memory is stored under .openrabbit/state by default.
  # path: state/openrabbit.db
  learnings_enabled: true

quality:
  enabled: false
  auto_detect: true
  tools: []
  timeout_seconds: 120
  max_output_chars: 20000
  max_diagnostics: 100

knowledge:
  connectors:
    mcp:
      enabled: false
      servers: []
      max_items: 8
      timeout_seconds: 10
    web_search:
      enabled: false
      # mcp_server: docs
      allow_private_code_queries: false
      max_items: 5
    multi_repo:
      enabled: false
      repositories: []
      max_items: 8
    jira:
      enabled: false
      # base_url: https://example.atlassian.net
      token_env: JIRA_API_TOKEN
      write_enabled: false
      managed_comments: true
      max_items: 8
    linear:
      enabled: false
      token_env: LINEAR_API_KEY
      write_enabled: false
      managed_comments: true
      max_items: 8
```

Webhook configuration is disabled by default. It provides the fail-closed security contract for the optional v1.10 server mode: secrets are read only from the environment variable named by `webhook.secret_env`, accepted event names are limited to `ping`, `pull_request`, and `issue_comment`, and payloads are bounded between 1 KiB and 10 MiB. Inline values such as `webhook.secret` and `OPENRABBIT_WEBHOOK__SECRET` are rejected without printing the value. Custom secret variable names cannot use the reserved `OPENRABBIT_` prefix because that namespace is used for configuration overrides.

After setting `webhook.enabled: true`, configuring `repository.target`, and exporting the configured webhook secret and GitHub token, start the optional localhost server with `openrabbit server --workspace . --host 127.0.0.1 --port 8000`. `GET /health` reports readiness and `POST /webhooks/github` validates payload size, the `X-Hub-Signature-256` HMAC, the `X-GitHub-Event` allowlist, delivery metadata, JSON shape, and repository identity. Actionable pull request events and `/openrabbit` pull request comments return `202` with `dispatched: true` and run through the same background review handler and persistent command state used by polling. Ping, unrelated comments, and non-actionable actions return `dispatched: false` with a reason. Existing `openrabbit start` polling remains available and unchanged.

Server mode stores a bounded delivery ledger at `.openrabbit/webhook-deliveries.sqlite3`. The first actionable delivery is atomically claimed, concurrent or completed duplicates return `202` with `dispatched: false`, and a failed or stale delivery can be redelivered with an incremented attempt count. Actionable events require `X-GitHub-Delivery`; reusing an ID with conflicting event metadata is rejected. Pull requests remain bound to the configured base repository when GitHub includes nested base metadata, while fork heads are allowed and their repository metadata is not persisted. The ledger keeps statuses, timestamps, repository and PR identifiers, operation names, attempt counts, and safe error types only. It never stores webhook bodies, secrets, prompts, tokens, or exception messages. See [docs/webhook-server-mode.md](docs/webhook-server-mode.md) for reverse-proxy TLS setup, GitHub webhook configuration, troubleshooting, and polling fallback guidance.

For the official OpenAI API, use `provider: openai` and put the API model in `model_name`. You do not need `base_model` for API providers:

```yaml
model:
  provider: openai
  model_name: gpt-4.1-mini
  api_key_env: OPENAI_API_KEY
```

For a custom OpenAI-compatible endpoint, set `provider` to the provider name you want OpenRabbit to show, set the served model in `model_name`, and set the endpoint root in `base_url`. For example, OpenRouter:

```yaml
model:
  provider: openrouter
  model_name: openai/gpt-oss-20b
  base_url: https://openrouter.ai/api/v1
  api_key_env: OPENROUTER_API_KEY
```

The generic name `openai-compatible` still works, but a concrete name such as `openrouter`, `vllm`, or `litellm` is clearer in logs and diagnostics. Any provider other than `ollama` or official `openai` is treated as OpenAI-compatible when `base_url` is set.

`base_model` is mainly useful as local-model/fine-tuning metadata for Ollama and adapter workflows. It is not sent to OpenAI or OpenAI-compatible API providers during review.

Check the configured provider before a full PR review:

```bash
openrabbit model-health --workspace .
```

The command prints the configured provider and model, then exits non-zero with an actionable message if Ollama is unreachable, an API key is missing, `base_url` is invalid, or the provider returns an empty response.

Check optional connector configuration:

```bash
openrabbit connector-health --workspace .
```

The command lists MCP, web search, multi-repo, Jira, and Linear connector state. Disabled connectors report `disabled` and exit successfully. Enabled connectors must have the required local configuration and token environment variables present, otherwise the command exits non-zero without printing secret values. Enabled MCP servers also require the optional MCP SDK and at least one approved tool or resource allowlist:

```bash
poetry install --with connectors
```

When MCP or MCP-backed web search is enabled, connector health may initialize the configured MCP server and read its tool/resource catalog. It does not run unapproved MCP operations or execute a live web search. Web search uses a selected MCP server and an approved tool allowlist instead of direct Tavily, Firecrawl, or other vendor SDK clients.

Connector setup is intentionally explicit:

1. Keep connectors disabled until the source owner approves them for review context.
2. Put tokens in environment variables such as `JIRA_API_TOKEN` or `LINEAR_API_KEY`.
3. Enable only the connector block the repository needs.
4. Run `openrabbit connector-health --workspace .` before using connectors in `review`, `describe`, `ask`, `improve`, or `eval`.

For setup templates, required permissions, write-mode boundaries, and health-check troubleshooting, use [docs/knowledge-connectors.md](docs/knowledge-connectors.md).

The Jira connector can read linked issue keys such as `SEC-42` when explicitly enabled with `base_url` and `token_env`. The token env can hold a raw bearer/PAT token or a full `Bearer ...` or `Basic ...` authorization value. Jira write mode stays off by default; when enabled, it is limited to one managed OpenRabbit summary comment on the linked issue. It does not create issues, transition status, assign users, change labels, or publish arbitrary Jira comments.

The Linear connector can read linked issue identifiers such as `ENG-42` when explicitly enabled with `token_env`. It uses Linear's GraphQL API by default and keeps write mode off unless `write_enabled: true` is set. When enabled, writes are limited to one managed OpenRabbit summary comment on the linked issue. It does not create issues, change status, assign users, change labels, or publish arbitrary Linear comments.

The multi-repo connector can read small snippets from explicitly configured local repository paths such as `../shared-core`. Repository handles can be listed as allowed identifiers, but OpenRabbit does not auto-clone repositories or scan arbitrary organizations. Returned snippets are bounded and labeled with source repo and path provenance.

When enabled, MCP, web search, multi-repo, Jira, and Linear connectors can add bounded, source-labeled context to `review`, `describe`, `ask`, and `improve`. Connector snippets are treated as untrusted evidence, scored against PR metadata, changed paths, changed symbols, linked issue keys, repository handles, and source kind, deduplicated across agent dimensions, packed under a connector-specific source budget, and surfaced in command summaries through connector counts, context provenance, and `context_diagnostics`. Weak connector matches are dropped with `weak_connector_relevance`, and over-budget connector candidates are dropped with `connector_item_limit`. `openrabbit eval` includes connector item totals, context candidate and selected counts, dropped reasons, prompt-packing estimates, and source counts in JSON, dashboard, and Markdown reports.

Review controls let each repository tune how OpenRabbit behaves. Use `profile: chill` for quieter high-confidence reviews, or `profile: assertive` for broader concrete risk coverage. `path_include` and `path_exclude` accept glob patterns, `path_instructions` adds targeted guidance for matching paths, and the max-file/max-line/generated controls prevent large or generated changes from overwhelming prompts. When paths are skipped, `openrabbit review` reports them in the CLI summary.

Local quality gates are disabled by default. Enable `quality.enabled` to run known tools already installed and configured in the current checkout. Keep `tools: []` with `auto_detect: true` to detect repository configuration, or set an explicit list from `ruff`, `mypy`, `pytest`, `bandit`, `semgrep`, `eslint`, and `npm-test`. OpenRabbit does not accept arbitrary shell commands. See [docs/local-quality-gates.md](docs/local-quality-gates.md).

Example path-specific guidance:

```yaml
review:
  path_instructions:
    - path: "app/api/**"
      instructions: "Require explicit authorization checks before mutations."
```

Compact AST-scoped guidance example:

```yaml
review:
  ast_instructions:
    - path: "src/api/**"
      languages: [python]
      symbols: [function, method]
      name_pattern: "*_task"
      instructions: "Require authorization before mutations."
```

See [AST review controls](docs/ast-review-controls.md) for symbol matching,
source limits, fallback behavior, and security boundaries.

OpenRabbit loads configuration in layers:

1. Built-in defaults
2. User defaults from `~/.openrabbit/config.yml`, when present
3. Repository config from `.openrabbit/config.yml` or legacy `.codereviewer/config.yml`
4. `OPENRABBIT_...` environment overrides

Use the user config for repeated local defaults such as model provider, model name, polling interval, or `github.token_env`. Keep repository-specific review rules in the repo config. Do not store token values or model API keys in either config file; store secrets in environment variables and reference their names.

OpenRabbit stores local PR memory in `.openrabbit/state/openrabbit.db` by default. This memory helps identify whether findings are new, still present, or possibly fixed across re-runs. Model-facing commands also fetch current GitHub PR reviews, inline review comments, and issue comments as sanitized conversation context when memory is enabled. `openrabbit init` writes `.openrabbit/.gitignore` so local state, cache, memory folders, and SQLite databases are not committed. See [docs/pr-memory.md](docs/pr-memory.md). Future graph and vector memory plugins are planned as optional local-first adapters, documented in [docs/memory-backends.md](docs/memory-backends.md).

Optional MCP, web search, multi-repo, Jira, and Linear knowledge connector boundaries are documented in [docs/knowledge-connectors.md](docs/knowledge-connectors.md). OpenRabbit can validate their disabled-by-default configuration with `openrabbit connector-health`; when explicitly enabled and available, their bounded snippets are included in model-facing review context.

Any config value can be overridden with an `OPENRABBIT_` environment variable using `__` between nested fields:

```bash
OPENRABBIT_POLLING__INTERVAL_SECONDS=30
OPENRABBIT_REVIEW__STYLE=true
OPENRABBIT_GITHUB__TOKEN=github_pat_your_token_here
```

## CLI Commands

### `openrabbit init`

Creates the `.openrabbit/` scaffold.

```bash
openrabbit init
openrabbit init --path /path/to/repo
openrabbit init --force
```

### `openrabbit index`

Scans a repository, chunks docs/source/rules, embeds them, and stores them in Qdrant.

```bash
docker compose up -d qdrant
openrabbit index --workspace . --health
openrabbit index --workspace . --qdrant-host localhost --qdrant-port 6333
```

Run this after `openrabbit init`, after major documentation or architecture changes, and after large source changes when you want reviews to use fresh repository context. If Qdrant is unavailable or no index exists, reviews continue in diff-only mode and report `Context: diff only`.

The index includes source symbols, tests, documentation, README-style files, prior review examples, `.openrabbit/*` rules, and common repository guideline files. Detected guideline files include `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.cursorrules`, `.github/copilot-instructions.md`, `.github/instructions/*.instructions.md`, `.windsurfrules`, and `.rules/**`. Path-local guideline files are tagged with their directory scope so prompt context can show where each rule applies. See [docs/repository-guidelines.md](docs/repository-guidelines.md).

During review, OpenRabbit uses the changed file paths and changed symbols from the PR diff to prefer context from the files being edited, related test paths, nearby files, scoped guideline files, and architecture docs before broader semantic matches. Retrieved context is packed deterministically so direct evidence stays ahead of general repository context.

Use `openrabbit index --health` to confirm Qdrant is reachable and list the available collections before reviewing. When repository context is loaded, `openrabbit review` prints compact context provenance under `Context sources:` so you can see which indexed files influenced the run and why each source was selected, such as `changed_file`, `changed_symbol`, `related_test`, `nearby_path`, `scoped_guideline`, `architecture_doc`, or `semantic`.

JSON output from model-facing commands includes `context_diagnostics` with local-only candidate counts, selected source counts, dropped reasons, score summaries, connector availability counts, source budgets, and estimated prompt-packing size. The shared packing defaults keep changed-line evidence and compressed diff evidence first, then bound repository RAG, connector snippets, PR memory, linked GitHub issues, and local quality diagnostics under separate budgets so one noisy source cannot crowd out the others. Oversized low-risk files such as generated docs or lock-style artifacts are represented as visibly marked summaries in compressed diffs, and diagnostics count `large_low_risk_files`, `large_low_risk_changes`, and `large_low_risk_diff_lines`. These diagnostics are intended for troubleshooting and eval dashboards; they do not include raw tokens, credentials, or unbounded connector output. See [docs/context-precision.md](docs/context-precision.md) for retrieval reasons, source budgets, connector relevance, eval interpretation, and missing or noisy context troubleshooting.

The embedding model is downloaded once by FastEmbed when indexing or real RAG retrieval first needs it. OpenRabbit checks Qdrant for an existing RAG index before loading embeddings during review, so a machine without Qdrant or without an index should not trigger an embedding download just to fall back to diff-only mode.

### `openrabbit review`

Fetches one PR, loads indexed repository context when available, runs the enabled local agents, grounds findings to the diff, prints a ranked summary, and publishes a GitHub review when findings exist.

```bash
openrabbit review --pr 42 --repo owner/repo --dry-run
openrabbit review --pr 42 --repo owner/repo
openrabbit review --pr 42 --repo owner/repo --mode full
openrabbit review --pr 42 --repo owner/repo --mode incremental
openrabbit --quiet review --pr 42 --repo owner/repo --dry-run
openrabbit --verbose review --pr 42 --repo owner/repo --dry-run
```

Use `--dry-run` to print the result locally without posting comments. Empty findings are not posted, so clean PRs do not receive noisy review comments.

When local quality gates are enabled, run the command from the checkout that matches `owner/repo`. OpenRabbit runs the configured tools from that repository root before model analysis, prints status and diagnostic counts, and gives normalized diagnostics to the review agents as additional evidence. Tool failures do not stop the review. Timeouts, unavailable tools, and execution errors are reported as structured gate statuses.

Each review records local structured memory when `memory.enabled` is true. The summary includes memory state, and each finding can be tagged as `new` or `still_present` based on prior OpenRabbit runs for the same PR.

`--mode incremental` is the default. It publishes only new findings and suppresses repeat comments for findings that are still present from an earlier OpenRabbit run. `--mode full` reruns and republishes all grounded findings, which is useful when you intentionally want a fresh full review.

Review agents receive changed-line evidence before the full diff. For larger pull requests, OpenRabbit rebuilds a compact diff from parsed GitHub hunks, prioritizes risky and code-heavy files, keeps prompts within a deterministic token budget, and includes an omission note when content is left out.

When the PR title, body, head branch, or commit messages reference GitHub issues with closing syntax such as `Fixes #12`, `Closes #12`, or `Resolves owner/repo#12`, OpenRabbit fetches compact issue context and includes it in review prompts. If an issue lookup fails, the review continues without that issue context.

Today, `model.provider: ollama`, `model.provider: openai`, and `model.provider: openai-compatible` are implemented. The model layer uses a shared provider contract so more runtimes can plug into the same review-agent pipeline.

### `openrabbit memory`

Inspects the local SQLite PR memory for a repository pull request. This command is read-only: it does not fetch GitHub data, call a model, create a database, or post anything to the pull request.

```bash
openrabbit memory --pr 42 --repo owner/repo
openrabbit memory --pr 42 --repo owner/repo --format json
openrabbit memory --workspace /path/to/repo --pr 42 --repo owner/repo
openrabbit memory --learnings --repo owner/repo
openrabbit memory --repo owner/repo --export .openrabbit/reports/memory.json
openrabbit memory --repo owner/repo --prune-before 2026-01-01
```

Use this after one or more reviews to see the configured memory path, last reviewed SHA, finding status counts, stored finding fingerprints, and active repository learnings. Export writes deterministic secret-safe JSON for local debugging or migration. Prune deletes local memory rows older than the given date.

When `openrabbit start` is running, maintainers can add explicit local learnings from PR comments:

```text
/openrabbit learn Prefer SQLAlchemy bind parameters for any raw SQL in repositories.
```

Only explicit `/openrabbit learn ...` commands create learnings. Normal comments are kept as prompt-only conversation context, not permanent instructions.

### `openrabbit describe`

Fetches one PR, loads indexed repository context, local PR memory, and sanitized GitHub PR conversation when available, then prints a summary, changed-file walkthrough, risk areas, and testing focus. It uses the same configured model provider as `openrabbit review`. By default it is read-only; add `--publish` to create or update one OpenRabbit-managed PR summary comment with walkthrough, risk areas, context sources, review status, and follow-up commands. JSON output includes a `managed_summary` object with the marker, status, comment ID, and comment URL so automation can distinguish read-only, created, and updated runs.

```bash
openrabbit describe --pr 42 --repo owner/repo
openrabbit describe --pr 42 --repo owner/repo --publish
openrabbit describe --pr 42 --repo owner/repo --format markdown
openrabbit describe --pr 42 --repo owner/repo --format json
openrabbit --quiet describe --pr 42 --repo owner/repo
```

### `openrabbit ask`

Fetches one PR, loads indexed repository context, local PR memory, and sanitized GitHub PR conversation when available, and answers a focused question about the pull request. The answer is separated into direct answer, evidence, uncertainty, and follow-up checks. The command uses the same configured model provider as `openrabbit review`. By default it is read-only; add `--publish` to create or update one OpenRabbit-managed PR answer comment. Use `--file` with `--line` to focus the answer on one changed new-side line. JSON output includes `ask_focus` and `managed_answer` objects so automation can distinguish whole-PR versus line-focused runs and read-only, created, or updated publishing.

```bash
openrabbit ask --pr 42 --repo owner/repo "Does this change add enough test coverage?"
openrabbit ask --pr 42 --repo owner/repo --file src/search.py --line 42 "Is this changed line safe?"
openrabbit ask --pr 42 --repo owner/repo --format markdown "What files should I inspect first?"
openrabbit ask --pr 42 --repo owner/repo --format json "What files should I inspect first?"
openrabbit ask --pr 42 --repo owner/repo --publish "What files should I inspect first?"
openrabbit --quiet ask --pr 42 --repo owner/repo "What files should I inspect first?"
```

### `openrabbit improve`

Fetches one PR, loads indexed repository context, local PR memory, and sanitized GitHub PR conversation when available, and prints improvement suggestions for changed lines. Suggestions are grounded to changed files and changed new-side lines before they are shown. The command uses the same configured model provider as `openrabbit review`, but it never applies patches or pushes commits.

By default, `improve` is read-only. Add `--publish` only when you want OpenRabbit to post grounded, actionable suggestions to the pull request. Suggestions with concrete replacement snippets become GitHub suggestion blocks on changed lines. Broader actionable suggestions are grouped into the review body, and non-actionable TODO/comment-only advice is dropped. Command summaries include `suggestion_quality` counts for raw, grounded, kept, and dropped suggestions, with drop reasons for ungrounded, vague, comment-only, TODO/FIXME, broad refactor, placeholder, and unavailable security dependency suggestions.

```bash
openrabbit improve --pr 42 --repo owner/repo
openrabbit improve --pr 42 --repo owner/repo --dry-run
openrabbit improve --pr 42 --repo owner/repo --publish
openrabbit improve --pr 42 --repo owner/repo --format json
openrabbit --quiet improve --pr 42 --repo owner/repo
```

JSON output from `describe`, `ask`, and `improve` includes a top-level `schema_version` and `command` field so scripts can validate the payload before reading command-specific fields such as `description`, `answer`, `suggestions`, or `suggestion_quality`. See [docs/interactive-pr-workflows.md](docs/interactive-pr-workflows.md) for the full interactive workflow guide, stable JSON fields, publishing controls, line-level ask examples, improve quality output, and label proposal guidance.

### `openrabbit labels`

Fetches one PR and proposes useful labels without mutating GitHub by default. Proposals are based on PR title/body text, commit messages, changed paths, current PR labels, linked GitHub issue labels, repository label names when available, and local OpenRabbit review memory. Existing PR labels are skipped, and proposals that do not already exist in the repository label list are marked with `exists_in_repository: false` instead of being created.

```bash
openrabbit labels --pr 42 --repo owner/repo
openrabbit labels --pr 42 --repo owner/repo --limit 5
openrabbit labels --pr 42 --repo owner/repo --format json
openrabbit labels --pr 42 --repo owner/repo --apply
openrabbit --quiet labels --pr 42 --repo owner/repo
```

Use `--apply` only when you want OpenRabbit to add proposed labels that already exist in the repository. The command never creates repository labels, skips unavailable labels, and reports the result in `label_application`.

JSON output includes `schema_version`, `command`, `current_labels`, `repository_labels_loaded`, `proposal_count`, `label_proposals`, `label_application`, `workflow_controls`, and `mutates_github` so automation can distinguish dry runs, applied labels, skipped labels, requested permissions, and permission failures.

### `openrabbit changelog`

Drafts release changelog notes from merged pull requests without mutating files or GitHub. Entries are grouped into stable sections from PR labels such as `feature`, `bug`, `docs`, `tests`, `refactor`, and `release`. Optional local release-note files can be included as bounded, redacted context.

```bash
openrabbit changelog --repo owner/repo
openrabbit changelog --repo owner/repo --since 2026-07-01 --until 2026-07-31
openrabbit changelog --repo owner/repo --limit 20 --scan-limit 100
openrabbit changelog --repo owner/repo --notes docs/release-v1.9-plan.md
openrabbit changelog --repo owner/repo --format json
```

JSON output includes `schema_version`, `command`, `sections`, `notes`, `merged_pr_count`, `source_pr_count`, `workflow_controls`, `mutates_files: false`, and `mutates_github: false` so release automation can review the draft before any manual changelog edit.

### `openrabbit docs`

Suggests documentation follow-ups for a pull request without editing files or posting comments. The command inspects changed paths and added public symbols, then maps public surfaces such as CLI commands, configuration, examples, connectors, memory, eval, RAG, and release notes to likely README or docs targets.

```bash
openrabbit docs --pr 42 --repo owner/repo
openrabbit docs --pr 42 --repo owner/repo --limit 5
openrabbit docs --pr 42 --repo owner/repo --format json
```

JSON output includes `schema_version`, `command`, `changed_public_surface_count`, `suggestion_count`, `docs_suggestions`, `workflow_controls`, `mutates_files: false`, and `mutates_github: false`. Each suggestion includes a target path, category, source paths, public symbols, confidence, and reason.

### `openrabbit similar-issues`

Finds related GitHub issues for a pull request without posting comments, editing files, or mutating GitHub. The command combines linked issue context, bounded PR metadata, changed paths, labels, GitHub issue search results, and local review memory categories into source-labeled results.

```bash
openrabbit similar-issues --pr 42 --repo owner/repo
openrabbit similar-issues --pr 42 --repo owner/repo --limit 5
openrabbit similar-issues --pr 42 --repo owner/repo --search-limit 20
openrabbit similar-issues --pr 42 --repo owner/repo --format json
```

Search is best effort. If GitHub issue search is unavailable, OpenRabbit still returns explicitly linked issues when they were loaded from the PR. JSON output includes `schema_version`, `command`, `search_query`, `search_results_loaded`, `result_count`, `issue_results`, `source_signals`, `workflow_controls`, `mutates_files: false`, and `mutates_github: false`.

### `openrabbit eval`

Runs repeatable dry-run reviews over selected pull requests and writes a structured JSON test log plus a Markdown dashboard. By default it evaluates PRs `1,2,3,4,5`, which is the first OpenRabbit regression scenario set used for `testing-openrabbit`.

```bash
openrabbit eval --repo owner/repo
openrabbit eval --repo owner/repo --prs 1,2,3,4,5
openrabbit eval --repo owner/repo --output .openrabbit/reports/review-eval.json
openrabbit eval --repo owner/repo --compare .openrabbit/reports/previous-eval.json
openrabbit eval --repo owner/repo --expectations .openrabbit/eval-expectations.json
openrabbit eval --repo owner/repo --scenario-group security=1,4 --scenario-group quality=2,3
```

Each run captures the command, PR number, provider, model, context mode, context precision diagnostics, selected source and retrieval reason counts, RAG and connector contribution, source-budget usage, large low-risk summary counts, memory context, active learning count, guideline sources, linked issue count, local quality gate statuses and diagnostics, finding count, finding categories, dropped findings, skipped paths, runtime, and failure text when a PR run fails. `--compare` adds trend deltas against a previous JSON report. `--expectations` checks minimum or maximum finding counts and category counts for curated regression PRs.

The JSON report also includes dashboard-ready `dashboard`, `command_outcomes`, `context_sources`, `tool_findings`, and `scenario_groups` sections. These are derived from the same local run records and can be used to build charts without sending code or results to a hosted service. The packaged benchmark corpora include a v1.7 context precision scenario set for changed symbols, linked connector evidence, and large low-risk file summaries. See [docs/eval-reporting.md](docs/eval-reporting.md), [docs/benchmark-corpus.md](docs/benchmark-corpus.md), and [docs/context-precision.md](docs/context-precision.md).

Example expectations file:

```json
{
  "expectations": [
    {
      "pr": 1,
      "min_findings": 1,
      "categories": {
        "security": 1
      }
    },
    {
      "pr": 2,
      "max_findings": 0
    }
  ]
}
```

### `openrabbit start`

Runs the polling service in the foreground, records PR polling state under `.openrabbit/state.json`, writes daemon metadata under `.openrabbit/daemon.json`, and reviews new PRs or new head commits automatically.

```bash
openrabbit start --workspace . --repo owner/repo
```

For a safe one-cycle check that seeds or updates polling state and exits without writing daemon metadata:

```bash
openrabbit start --workspace . --repo owner/repo --once
```

Stop a foreground daemon from another terminal:

```bash
openrabbit stop --workspace .
```

`openrabbit stop` is safe to run when no daemon is active. It also removes stale daemon metadata left behind by a crashed process. On Windows, daemon liveness is checked through the native process API so a live foreground daemon is not mistaken for stale metadata.

The first poll seeds state without reviewing every already-open PR. After that, new PRs and changed head SHAs trigger the same review-and-publish path as `openrabbit review`. Same-SHA updates, such as label or description changes, are logged and skipped.

Polling controls keep the daemon predictable on busy repositories:

- `polling.max_concurrent_reviews` limits how many PR events can run through the handler at once. The default is `1`.
- `polling.review_cooldown_seconds` optionally suppresses repeated automatic reviews for the same PR inside one daemon session. The default is `0`, which disables the cooldown.
- `polling.max_changed_files` optionally skips automatic daemon reviews for PRs above a changed-file threshold. Leave it empty to rely on `review.max_files` and `review.max_changed_lines` inside the review pipeline instead.

Daemon logs include `start.review_started`, `start.review_skipped`, `start.review_complete`, and `start.review_failed` events with concrete fields such as PR number, skip reason, publish status, posted finding count, context state, and skipped path count.

While `openrabbit start` is running, OpenRabbit also listens for new PR comments addressed to it:

```text
/openrabbit review
/openrabbit full review
/openrabbit improve
/openrabbit ask what changed in the search path?
/openrabbit summary
/openrabbit configuration
/openrabbit pause
/openrabbit resume
/openrabbit ignore
```

Comment commands are only handled by the polling service or optional webhook server. They are not active during one-off CLI commands. `summary` creates or updates the single OpenRabbit-managed PR summary comment, `configuration` posts a secret-safe runtime configuration snapshot, `pause` temporarily suppresses review activity, and `ignore` suppresses the PR until `/openrabbit resume` is received. Pause, ignore, the last contiguous comment cursor, successful out-of-order command IDs, and bounded failure attempts are stored locally under `.openrabbit/commands.json`. A failed command is retried on later PR updates without replaying newer commands that already succeeded. After three failed attempts, OpenRabbit logs and skips that command so later comments can continue.

### `openrabbit server`

Runs the optional FastAPI GitHub webhook server in the foreground when `webhook.enabled: true`, `repository.target`, `GITHUB_TOKEN`, and `GITHUB_WEBHOOK_SECRET` are configured, and optionally serves the bundled Multi-Repo Web Platform SPA on the same port when `--ui` (or `OPENRABBIT_UI_DIST`) is passed.

```bash
openrabbit server --workspace . --host 127.0.0.1 --port 8000 --ui
```

To run the bundled multi-container production stack (OpenRabbit Web Platform + API + Qdrant, or with optional PostgreSQL):

```bash
docker compose --profile platform up -d
docker compose --profile platform --profile postgres up -d
```

See [docs/webhook-server-mode.md](docs/webhook-server-mode.md) for deployment architecture, reverse-proxy TLS configuration, delivery idempotency, troubleshooting, and when `openrabbit start` polling remains the better fit.

### `openrabbit install-model`

Downloads a PEFT/LoRA adapter package from Hugging Face into `~/.openrabbit/models/`.

```bash
openrabbit install-model
openrabbit install-model --model-id myorg/my-adapter --token hf_your_token_here
```

This installs the adapter files. To use the adapter with Ollama, create an Ollama model from the adapter as described in [docs/model-finetuning.md](docs/model-finetuning.md).

## Docker Notes

`docker-compose.yml` is useful for starting Qdrant during local development:

```bash
docker compose up -d qdrant
```

If Docker is not installed, `openrabbit review`, `openrabbit describe`, `openrabbit ask`, and `openrabbit improve` still work from the PR diff. Install/start Qdrant and run `openrabbit index` when you want repository-aware RAG context.

Copy `.env.example` to `.env` if you want compose to pass a GitHub token or a custom workspace path into the containerized CLI. The `openrabbit` image packages the CLI, but local source install is still the most direct workflow for reviewing a working repository because `openrabbit init` needs write access to create `.openrabbit/`.

## GitHub Actions

Use [docs/github-actions.md](docs/github-actions.md) for self-hosted or configured-runner workflow recipes. Copyable examples live at [examples/github-actions/openrabbit-review.yml](examples/github-actions/openrabbit-review.yml) for automatic review, [examples/github-actions/openrabbit-interactive.yml](examples/github-actions/openrabbit-interactive.yml) for manual describe, ask, improve, and labels runs, and [examples/github-actions/openrabbit-maintenance.yml](examples/github-actions/openrabbit-maintenance.yml) for manual labels, changelog, docs, and similar issue maintenance runs.

For command recipes, permissions, dry-run behavior, privacy boundaries, and troubleshooting, see [docs/maintenance-automation.md](docs/maintenance-automation.md).

## Repository Layout

```text
src/
  cli/           Typer entry point and subcommands
  configs/       YAML and environment configuration
  github_/       GitHub REST client, PR parser, polling, publisher
  memory/        Local PR memory, fingerprints, history formatting
  rag/           Repository scanner, chunker, embeddings, Qdrant store
  agents/        Local multi-agent review pipeline
  ranking/       Changed-line grounding, deduplication, scoring
  finetuning/    QLoRA training, evaluation, adapter packaging
  benchmarks/    Review quality benchmark runner, scorer, profiler
  api/           FastAPI webhook server, /api/v1 Web Platform REST/SSE routes, and static SPA mount
web/             React 19 + TypeScript + Vite + Tailwind CSS v4 Multi-Repo Web Platform
tests/
scripts/
  train.py        Run a QLoRA fine-tuning job
  smoke_test.py   Cross-platform install verification
```

## Benchmarks

```python
from benchmarks import BenchmarkCase, BenchmarkRunner, BenchmarkScorer, load_benchmark_cases

cases = [
    BenchmarkCase(
        case_id="example-001",
        diff="...",
        known_issues=["SQL injection in login handler"],
    )
]

# Or use the packaged v1.1 regression corpus:
cases = load_benchmark_cases()

runner = BenchmarkRunner(agents=[...])
report = await runner.run(cases)

scorer = BenchmarkScorer()
scored = scorer.score(report, cases)
print(f"macro F1: {scored.macro_f1:.3f}")
```

See [docs/benchmark-corpus.md](docs/benchmark-corpus.md) for the packaged corpus format and regression coverage.

## Development

```bash
poetry install
poetry run pytest
poetry run ruff check .
poetry run black --check .
poetry run mypy
poetry run python scripts/smoke_test.py
```

## License

Apache 2.0.
