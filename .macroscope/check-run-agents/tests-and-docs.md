---
title: OpenRabbit Tests & ASCII Docs Check
input: full_diff
conclusion: neutral
requiredStatusCheck: false
include:
  - "src/**"
  - "docs/**"
  - "README.md"
  - "CHANGELOG.md"
tools:
  - browse_code
maxBudgetPerRun: 1.0
---
Verify OpenRabbit repository hygiene for tests and documentation:

1. **Test Coverage for Source Changes**: When a PR adds or modifies production behavior in `src/`, verify that corresponding unit or regression tests are added or updated in `tests/`.
2. **Strict ASCII Docs Rule**: `tests/test_docs.py` reads `README.md`, `CHANGELOG.md`, and `docs/*.md` using `encoding="ascii"`. Flag any non-ASCII character (such as em dashes, en dashes, smart quotes, or Unicode arrows) introduced in those files so CI does not fail.
3. **No Placeholders**: Flag any newly added `TODO`, `FIXME`, `pass  # placeholder`, or `NotImplementedError` stubs in production `src/` modules.

Keep feedback concise and actionable. Report success when all three checks pass.
