---
mode: strict
preview: true
conclusion: neutral
alwaysApprove:
  - "docs/**"
  - "changelog/**"
  - "CHANGELOG.md"
  - "README.md"
neverApprove:
  - ".github/workflows/**"
  - ".macroscope/**"
  - "src/webhook/**"
  - "src/github_/**"
  - "src/configs/**"
  - "Dockerfile*"
  - "docker-compose*.yml"
  - "pyproject.toml"
  - "poetry.lock"
---
# OpenRabbit Approvability Policy

Evaluate every pull request against the following repository-specific rules:

1. **Require human approval** for any PR that changes authentication, webhook signature verification, GitHub App/token handling, subprocess or sandbox boundaries, CI/CD workflows, Dockerfiles, or dependency lockfiles.
2. **Require human approval** when a PR introduces new public CLI commands, FastAPI endpoints, or breaking changes to `.openrabbit/config.yml` schemas.
3. **Require human approval** when `src/` behavior changes without corresponding unit or integration test updates in `tests/`.
4. **Eligible for approval (or preview "Would Approve")** only when changes are narrowly scoped, backwards-compatible, backed by passing tests, and have zero unresolved Medium, High, or Critical correctness findings.
