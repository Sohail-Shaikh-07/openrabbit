---
title: OpenRabbit Architecture & Typing Check
input: full_diff
conclusion: neutral
requiredStatusCheck: false
include:
  - "src/**/*.py"
exclude:
  - "tests/**"
tools:
  - browse_code
maxBudgetPerRun: 1.0
---
Audit changed Python modules in `src/` against OpenRabbit engineering standards:

1. **Strict Type Hints**: Confirm new functions, methods, and dataclass/Pydantic fields have complete type annotations compatible with strict `mypy src`.
2. **Error & Resource Handling**: Verify async clients, SQLite connections, and external LLM/HTTP calls close resources cleanly and fail gracefully without silently swallowing unexpected exceptions.
3. **No Duplicate Logic**: Flag duplicated helper logic that should reuse existing modules in `src/agents/`, `src/rag/`, `src/configs/`, or `src/github_/`.

Only flag actionable maintainability or correctness concerns. Report success if clean.
