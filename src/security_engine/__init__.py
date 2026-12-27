"""OpenRabbit deterministic security, code-health, and compliance engine (v2.3)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from security_engine.diff_utils import (
        extract_added_lines,
        extract_file_path,
        iter_pr_added_files,
    )
    from security_engine.models import SecretDetection, SecurityRuleMetadata
    from security_engine.secrets import (
        ALL_SECRET_RULES,
        LOCKFILE_NAMES,
        SecretScanConfig,
        SecretScanner,
        calculate_shannon_entropy,
        redact_secret,
        redact_secrets_in_text,
        run_secret_scan_gate,
        scan_pr_secrets,
        scan_text_secrets,
    )

_DIFF_UTIL_EXPORTS = frozenset(
    {
        "extract_added_lines",
        "extract_file_path",
        "iter_pr_added_files",
    }
)
_MODEL_EXPORTS = frozenset(
    {
        "SecretDetection",
        "SecurityRuleMetadata",
    }
)
_SECRET_EXPORTS = frozenset(
    {
        "ALL_SECRET_RULES",
        "LOCKFILE_NAMES",
        "SecretScanConfig",
        "SecretScanner",
        "calculate_shannon_entropy",
        "redact_secret",
        "redact_secrets_in_text",
        "run_secret_scan_gate",
        "scan_pr_secrets",
        "scan_text_secrets",
    }
)


def __getattr__(name: str) -> Any:
    if name in _DIFF_UTIL_EXPORTS:
        from security_engine import diff_utils

        return getattr(diff_utils, name)
    if name in _MODEL_EXPORTS:
        from security_engine import models

        return getattr(models, name)
    if name in _SECRET_EXPORTS:
        from security_engine import secrets

        return getattr(secrets, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ALL_SECRET_RULES",
    "LOCKFILE_NAMES",
    "SecretDetection",
    "SecretScanConfig",
    "SecretScanner",
    "SecurityRuleMetadata",
    "calculate_shannon_entropy",
    "extract_added_lines",
    "extract_file_path",
    "iter_pr_added_files",
    "redact_secret",
    "redact_secrets_in_text",
    "run_secret_scan_gate",
    "scan_pr_secrets",
    "scan_text_secrets",
]
