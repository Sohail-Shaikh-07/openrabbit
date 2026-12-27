"""OpenRabbit deterministic security, code-health, and compliance engine (v2.3)."""

from __future__ import annotations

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
