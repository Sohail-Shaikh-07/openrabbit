---
title: OpenRabbit Security & Secrets Check
input: full_diff
conclusion: failure
requiredStatusCheck: false
include:
  - "src/**"
  - ".github/workflows/**"
  - "Dockerfile*"
  - "docker-compose*.yml"
exclude:
  - "tests/**"
  - "docs/**"
tools:
  - browse_code
  - git_tools
maxBudgetPerRun: 1.5
---
Review the pull request diff for security vulnerabilities specific to OpenRabbit:

1. **Secrets & Token Handling**: Ensure GitHub tokens, webhook secrets, LLM API keys, and OAuth credentials are never logged, persisted to SQLite/JSON unmasked, or hardcoded in source or workflow files.
2. **Webhook & HTTP Boundaries**: Verify HMAC-SHA256 signature validation remains fail-closed, payload size limits are enforced before parsing, and FastAPI routes validate inputs with Pydantic.
3. **Command & Path Safety**: Check that git/subprocess calls avoid shell injection (`shell=False` / argument lists), path traversal (`..`) is normalized or rejected, and untrusted PR/diff content is never interpolated into executable commands.
4. **SQLite & Storage**: Confirm all SQLite queries use parameterized placeholders (`?`) rather than f-string interpolation of user/PR data.

Only report concrete, verified issues with exact file and line references. If all checks are clean, report success.
