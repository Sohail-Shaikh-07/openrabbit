# OpenRabbit v2.0 Next-Gen Core Engine Plan

OpenRabbit v2.0 begins the Next-Gen Platform track (`v2.0` through `v2.6`), evolving OpenRabbit from a single-repository CLI/webhook reviewer (`v1.10.0`) into a full open-source, self-hosted AI code review, security, and engineering intelligence platform with competitive parity across Macroscope, CodeRabbit, CodeAnt AI, Greptile, Graphite, and Qodo Merge.

## v2.0 Core Engine Goals

- Replace sequential agent chaining in `CoordinatorGraph` with true concurrent LangGraph fan-out (`START -> agent_i -> critic -> merge`) and reducer-backed state accumulation.
- Add a Self-Reflection Critic verifier stage that cross-checks candidate findings against symbol context and computes a Greptile-style `0-5` PR Confidence Score.
- Expand Tree-sitter AST chunking and symbol extraction from 3 languages to 12 languages (`python`, `javascript`, `typescript`, `tsx`, `go`, `rust`, `java`, `c`, `cpp`, `c_sharp`, `ruby`, `php`).
- Build an incremental Codebase Symbol and Call/Import Dependency Graph for cross-file ripple-effect analysis when signatures or contracts change.
- Add a dedicated `bugs` (Correctness) retrieval dimension in `ContextRetriever` backed by call-graph callers, callees, and exception flows.
- Implement Macroscope-style Detection Modes (`budget`, `balanced`, `precise`, `ultra`) plus per-PR token and cost guardrails.
- Add native `anthropic`, `gemini`, `vllm`, and `litellm` provider adapters with live token/latency telemetry while keeping local desktop `ollama` (`qwen2.5-coder:7b`) as the zero-cost default.
- Provide dual async persistence (`SQLite` for zero-config solo local use and `PostgreSQL` + background worker queue for multi-repo organization deployments).

## Planned v2.0 Tasks (OP-166 Through OP-175)

| Task | Focus | Outcome |
| --- | --- | --- |
| OP-166 | v2.0 architecture and roadmap plan | Formal v2.0 Core Engine plan, `.agent/` architecture/roadmap updates, and multi-release parity map |
| OP-167 | True parallel LangGraph coordinator | Concurrent `START -> agent_i` fan-out, deterministic ordering, and concurrency timing regression tests |
| OP-168 | Self-Reflection Critic and Confidence Score | Critic verification node filtering speculative findings plus `0-5` PR merge confidence scoring |
| OP-169 | 12-language Tree-sitter AST chunking | AST symbol extraction across Python, JS, TS, TSX, Go, Rust, Java, C, C++, C#, Ruby, and PHP |
| OP-170 | Codebase symbol and dependency graph | Persistent definition, import, and call-edge graph enabling cross-file ripple-effect lookups |
| OP-171 | Dedicated `bugs` RAG retrieval dimension | Graph-backed caller/callee and error-contract retrieval for `BugDetectionAgent` |
| OP-172 | Detection Modes and cost/token caps | `budget`, `balanced`, `precise`, and `ultra` execution profiles with per-PR budget enforcement |
| OP-173 | Multi-provider LLM adapters and telemetry | Native Anthropic, Gemini, vLLM, and LiteLLM adapters with structured token/latency metrics |
| OP-174 | Dual SQLite/PostgreSQL persistence and queue | Unified storage repository and async job queue supporting solo laptops and org servers |
| OP-175 | OpenRabbit v2.0.0 release | Full test suite, live local desktop Ollama (`qwen2.5-coder:7b`) validation, changelog, and `v2.0.0` release |

## Multi-Release Competitive Parity Roadmap (v2.0 Through v2.6)

| Release | Task Range | Capabilities |
| --- | --- | --- |
| v2.0 | OP-166 - OP-175 | Parallel LangGraph, Self-Reflection Critic, Confidence Score `0-5`, 12-language AST + Call Graph, `bugs` RAG dimension, Detection Modes, multi-provider telemetry, dual DB/worker layer |
| v2.1 | OP-176 - OP-185 | 1-click GitHub App Manifest registration, RS256 JWT + Installation tokens, full webhook suite, GitHub Check Runs publisher, PR description HTML summary markers, Mermaid sequence diagrams, ticket compliance, inline `suggestion` + `"fix it for me"` + `AI Prompt` |
| v2.2 | OP-186 - OP-196 | Markdown Check Run Agents (`.openrabbit/check-run-agents/*.md`), Approvability Engine (`.openrabbit/approvability.md`, Permissive/Strict, Preview Mode, thread-resolve auto-rerun), Central Policy Repo inheritance, hierarchical Workspace/Repo/Personal overrides, magic labels, Auto-assign reviewer, Sandboxed Fix Agent + Auto-Merge Fix PRs, `/test` and `/docstrings` |
| v2.3 | OP-197 - OP-206 | Secret scanner, OSV.dev SCA & SBOM, IaC & GitHub Actions security scanner, AST complexity/dead-code/duplication analyzer, blocking `A-F` Quality Gates + OWASP/CWE/SOC2 mapping, thumbs-up/down reaction learning, Stacked PR slice awareness, Executive `Status` & DORA metrics |
| v2.4 | OP-207 - OP-220 | React 19 + TypeScript + Tailwind v4 Multi-Repo Web Platform (GitHub OAuth, Bulk Repo Settings with `Mixed` states, Personal overrides, Unified PR Inbox, Deep PR Inspector, Approvability Center, Security Scorecards, Executive Status & Analytics) |
| v2.5 | OP-221 - OP-228 | Pre-PR local CLI (`openrabbit review --local --staged --agent`), Inbound OpenRabbit MCP Server (`openrabbit mcp-server` and `/mcp`), Personal Outbound MCP, VS Code / Cursor Extension, Helm & production self-hosting runbook |
| v2.6 | OP-229 - OP-234 | Reviewer v2 dataset curation, QLoRA v2 fine-tuning, REA-verified competitive parity benchmark suite, SWE-PRBench + local Ollama evaluation, and flagship v2.6.0 launch |

## Validation Standard

## Progress Notes

- OP-166 adds the v2.0 Next-Gen Core Engine plan, updates architecture and roadmap specs, and establishes the v2.0 through v2.6 competitive parity schedule.
- OP-167 replaces sequential agent edges in `CoordinatorGraph` with true concurrent `START -> agent_i -> merge` LangGraph fan-out, reducer-backed `ReviewState.agent_results` accumulation, duplicate-safe node naming, and optional `max_concurrency` semaphore control.
- OP-168 adds `SelfReflectionCritic` (speculation/evidence filtering, learning-based suppression, multi-agent corroboration and domain-authority deduplication, plus optional LLM batch self-reflection) and `ConfidenceAssessment` (`0/5` through `5/5` PR merge confidence and `minimal`-to-`critical` merge risk) wired into `CoordinatorGraph`, `ReviewPipelineResult`, and `openrabbit review` output.
- OP-169 expands Tree-sitter AST chunking (`rag.chunker`), source scanning (`rag.scanner`), and AST-scoped review controls (`review_controls.ast`, `configs.schema.AstLanguage`) from 3 languages to 12 languages (`python`, `javascript`, `typescript`, `tsx`, `go`, `rust`, `java`, `c`, `cpp`, `csharp`, `ruby`, `php`).
- OP-170 adds the incremental Codebase Symbol, Call, and Import Dependency Graph (`rag.code_graph`) persisted in `.openrabbit/code_graph.db` with SHA-256 file caching, cross-language import resolution, multi-hop caller/callee/importer ripple-effect queries, and `rag.indexer` chunk metadata enrichment.
- OP-171 adds `AgentDimension.bugs` and `RetrievalResult.bugs` in `rag.retriever` backed by `CodeGraph` callers, callees, error contracts, and module importers (working even when Qdrant is offline), and wires `BugDetectionAgent` (`agents.bugs`) to consume `bugs` first.
- OP-172 adds Macroscope-style `DetectionMode` (`budget`, `balanced`, `precise`, `ultra`) execution profiles (`cli.commands.detection_modes`), per-PR `max_tokens_per_pr` and `max_cost_per_pr_usd` guardrails, and mode-aware `graph_max_hops` and `SelfReflectionCritic` LLM verification.
- OP-173 adds native `AnthropicClient`, `GeminiClient`, `VLLMClient`, and `LiteLLMClient` adapters plus `LLMUsageRecord` token/latency telemetry across all model providers and `ReviewPipelineResult.usage_telemetry`.
- OP-174 adds dual async `SQLiteStorageBackend` and `PostgresStorageBackend` persistence (`storage.repository`), `ReviewJobQueue` (`storage.queue`), and `StorageSettings` (`configs.schema`).
- OP-175 ships OpenRabbit `v2.0.0` with package metadata (`pyproject.toml`), release notes ([docs/release-v2.0.0.md](docs/release-v2.0.0.md)), changelog entries, full test validation, and live local Ollama (`qwen2.5-coder:7b`) verification.
- OP-176 through OP-185 ship OpenRabbit `v2.1.0` ([docs/release-v2.1.0.md](docs/release-v2.1.0.md)): 1-click GitHub App Manifest registration, RS256 JWT + Installation Access Tokens, full GitHub App webhook suite, GitHub Check Runs publisher, PR Description HTML Summary Markers, Walkthrough v2 (Mermaid sequence diagrams, effort 1-5, ticket compliance), inline committable `suggestion` + `AI Prompt` comments, inline `"fix it for me"` / thread command dispatch, and v2.1 security regressions.
- OP-186 through OP-196 ship OpenRabbit `v2.2.0` ([docs/release-v2.2.0.md](docs/release-v2.2.0.md)): Markdown Check Run Agents, Approvability Policy Engine + Preview Mode + thread-resolve auto-rerun, Central Policy Repo inheritance, 5-tier Workspace/Policy/Repo/Personal overrides, PR eligibility filters, Magic Detection-Mode & Always-Review labels, `CODEOWNERS` + commit-history Auto-Assign Reviewer, Sandboxed Fix Agent + green-CI Auto-Merge Fix PRs, and Finishing Touches (`/openrabbit test`, `/openrabbit docstrings`, `/openrabbit fix-ci`).
- OP-197 through OP-206 ship OpenRabbit `v2.3.0` ([docs/release-v2.3.0.md](docs/release-v2.3.0.md)): PR Secret & Credential scanner (`SEC001`-`SEC013`), multi-ecosystem SCA + OSV.dev CVE enrichment + CycloneDX 1.5 / SPDX 2.3 SBOM generator, GitHub Actions / Dockerfile / Kubernetes / Terraform IaC scanner (`IAC001`-`IAC010`), 12-language Tree-sitter AST Code Health analyzer (`HLTH001`-`HLTH004`), configurable Blocking `A`-`F` Quality Gates + OWASP/CWE/SOC2 compliance mapper, emoji reaction & thread-reply adaptive learning, Stacked PR incremental slice awareness, and Executive `Status` + 4-key DORA metrics & scheduled Slack/Discord digests.
- OP-207 through OP-220 ship OpenRabbit `v2.4.0` ([docs/release-v2.4.0.md](docs/release-v2.4.0.md)): React 19 + TypeScript + Tailwind CSS v4 Multi-Repo Web Platform (`web/`), GitHub OAuth 2.0 + PKCE (`S256`) + 4-tier RBAC + scoped `or_live_...` API keys, live SSE event bus, Multi-Repo Bulk Settings with `Mixed` resolution, Personal & Workspace Settings, Unified Stacked PR Inbox, Deep PR Review Inspector, Approvability Center + Preview Mode simulator, Security Scorecards + SBOM + OWASP/CWE/SOC2 Compliance dashboard, Executive Status & DORA Analytics UI, Repository Learnings & `CodeGraph` Ripple Explorer, Playwright Chromium E2E + Vitest V8 coverage gates, and single-port `openrabbit server --ui` + multi-stage Docker `platform` / `postgres` deployment profiles.

Every task in `v2.0` through `v2.6` must pass:

- `poetry run ruff check src tests`
- `poetry run black --check src tests`
- `poetry run mypy src`
- `poetry run pytest`
- Live local desktop Ollama (`qwen2.5-coder:7b`) verification for model-facing changes before merging and updating Notion `OpenRabbit PM`.
