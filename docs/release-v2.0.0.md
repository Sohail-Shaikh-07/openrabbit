# OpenRabbit v2.0.0 Release Notes

OpenRabbit `v2.0.0` introduces the Next-Gen Core Engine (`OP-166` through `OP-175`), upgrading the core review runtime, codebase intelligence, provider layer, and persistence architecture.

## Included In v2.0.0

- **Parallel LangGraph Coordinator (`OP-167`)**: `CoordinatorGraph` executes enabled review agents concurrently via `START -> agent_i -> critic -> merge` with deterministic registration ordering and optional `max_concurrency` throttling.
- **Self-Reflection Critic & Confidence Score (`OP-168`)**: `SelfReflectionCritic` filters speculative findings, boosts corroborated multi-agent detections, and emits a `0/5` through `5/5` `ConfidenceAssessment` with merge-risk classification.
- **12-Language Tree-sitter AST Engine (`OP-169`)**: Expands `rag.chunker`, `rag.scanner`, and `review_controls.ast` across Python, JavaScript, TypeScript, TSX, Go, Rust, Java, C, C++, C#, Ruby, and PHP.
- **Codebase Symbol & Dependency Graph (`OP-170`)**: Incremental `.openrabbit/code_graph.db` SQLite index with SHA-256 caching, intra-repo import resolution, and multi-hop caller/callee/importer impact queries.
- **Correctness/Bugs RAG Dimension (`OP-171`)**: `AgentDimension.bugs` feeds `BugDetectionAgent` with upstream callers, downstream callees, error contracts, and dependent importers even when Qdrant is offline.
- **Detection Modes & Budget Guardrails (`OP-172`)**: `budget`, `balanced`, `precise`, and `ultra` execution profiles plus `max_tokens_per_pr` and `max_cost_per_pr_usd` enforcement.
- **Multi-Provider LLM Adapters & Telemetry (`OP-173`)**: Native `AnthropicClient`, `GeminiClient`, `VLLMClient`, and `LiteLLMClient` adapters with structured token/latency telemetry alongside local desktop `ollama` (`qwen2.5-coder:7b`).
- **Dual SQLite/PostgreSQL Persistence & Queue (`OP-174`)**: Async `SQLiteStorageBackend`, `PostgresStorageBackend`, and `ReviewJobQueue` under `src/storage/`.

## Next Releases

- `v2.1.0`: 1-click GitHub App Manifest registration, RS256 JWT + Installation Access Tokens, Check Runs publisher, PR summary markers, Walkthrough v2, and inline suggestions.
- `v2.2.0`: Markdown Check Run Agents, Approvability Policy Engine, Central Policy Repo inheritance, hierarchical overrides, and Sandboxed Fix Agent.
