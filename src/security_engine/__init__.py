"""OpenRabbit deterministic security, code-health, and compliance engine (v2.3)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from security_engine.diff_utils import (
        extract_added_lines,
        extract_file_path,
        iter_pr_added_files,
        normalize_repo_rel_path,
    )
    from security_engine.iac import (
        ALL_IAC_RULES,
        MAX_IAC_FILE_BYTES,
        RULE_ACTIONS_EXPRESSION_INJECTION,
        RULE_ACTIONS_PERMISSIONS_OR_UNPINNED,
        RULE_ACTIONS_PR_TARGET_CHECKOUT,
        RULE_DOCKERFILE_LATEST_OR_SECRET_ARG,
        RULE_DOCKERFILE_ROOT_USER,
        RULE_DOCKERFILE_UNSAFE_RUN,
        RULE_K8S_INSECURE_SECURITY_CONTEXT,
        RULE_K8S_PRIVILEGED_OR_HOST_NS,
        RULE_TERRAFORM_DISABLED_ENCRYPTION,
        RULE_TERRAFORM_PUBLIC_EXPOSURE,
        IaCDetection,
        IaCTargetKind,
        classify_iac_path,
        run_iac_scan_gate,
        scan_iac_text,
        scan_pr_iac,
        scan_workspace_iac,
    )
    from security_engine.models import SecretDetection, SecurityRuleMetadata
    from security_engine.sca_osv import (
        DEFAULT_OSV_BASE_URL,
        MAX_LOCKFILE_BYTES,
        RULE_SCA_HIGH_CRITICAL,
        RULE_SCA_MEDIUM_LOW,
        DependencyVulnerability,
        LockedDependency,
        ManifestFormat,
        OfflineAdvisoryRule,
        OSVAdvisory,
        OSVEcosystem,
        OSVScanner,
        OSVScanReport,
        UnsafeManifestError,
        build_purl,
        compute_cvss_v3_base_score,
        detect_manifest_format,
        extract_pr_dependencies,
        generate_cyclonedx_sbom,
        generate_spdx_sbom,
        normalize_go_osv_version,
        normalize_pypi_name,
        parse_dependency_manifest,
        parse_osv_advisory,
        run_sca_osv_gate,
        scan_pr_dependencies,
        scan_workspace_manifests,
    )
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
        "normalize_repo_rel_path",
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
_SCA_OSV_EXPORTS = frozenset(
    {
        "DEFAULT_OSV_BASE_URL",
        "MAX_LOCKFILE_BYTES",
        "RULE_SCA_HIGH_CRITICAL",
        "RULE_SCA_MEDIUM_LOW",
        "DependencyVulnerability",
        "LockedDependency",
        "ManifestFormat",
        "OfflineAdvisoryRule",
        "OSVAdvisory",
        "OSVEcosystem",
        "OSVScanner",
        "OSVScanReport",
        "UnsafeManifestError",
        "build_purl",
        "compute_cvss_v3_base_score",
        "detect_manifest_format",
        "extract_pr_dependencies",
        "generate_cyclonedx_sbom",
        "generate_spdx_sbom",
        "normalize_go_osv_version",
        "normalize_pypi_name",
        "parse_dependency_manifest",
        "parse_osv_advisory",
        "run_sca_osv_gate",
        "scan_pr_dependencies",
        "scan_workspace_manifests",
    }
)


_IAC_EXPORTS = frozenset(
    {
        "ALL_IAC_RULES",
        "MAX_IAC_FILE_BYTES",
        "RULE_ACTIONS_EXPRESSION_INJECTION",
        "RULE_ACTIONS_PERMISSIONS_OR_UNPINNED",
        "RULE_ACTIONS_PR_TARGET_CHECKOUT",
        "RULE_DOCKERFILE_LATEST_OR_SECRET_ARG",
        "RULE_DOCKERFILE_ROOT_USER",
        "RULE_DOCKERFILE_UNSAFE_RUN",
        "RULE_K8S_INSECURE_SECURITY_CONTEXT",
        "RULE_K8S_PRIVILEGED_OR_HOST_NS",
        "RULE_TERRAFORM_DISABLED_ENCRYPTION",
        "RULE_TERRAFORM_PUBLIC_EXPOSURE",
        "IaCDetection",
        "IaCTargetKind",
        "classify_iac_path",
        "run_iac_scan_gate",
        "scan_iac_text",
        "scan_pr_iac",
        "scan_workspace_iac",
    }
)


def __getattr__(name: str) -> Any:
    if name in _DIFF_UTIL_EXPORTS:
        from security_engine import diff_utils

        return getattr(diff_utils, name)
    if name in _IAC_EXPORTS:
        from security_engine import iac

        return getattr(iac, name)
    if name in _MODEL_EXPORTS:
        from security_engine import models

        return getattr(models, name)
    if name in _SECRET_EXPORTS:
        from security_engine import secrets

        return getattr(secrets, name)
    if name in _SCA_OSV_EXPORTS:
        from security_engine import sca_osv

        return getattr(sca_osv, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ALL_IAC_RULES",
    "ALL_SECRET_RULES",
    "DEFAULT_OSV_BASE_URL",
    "LOCKFILE_NAMES",
    "MAX_IAC_FILE_BYTES",
    "MAX_LOCKFILE_BYTES",
    "RULE_ACTIONS_EXPRESSION_INJECTION",
    "RULE_ACTIONS_PERMISSIONS_OR_UNPINNED",
    "RULE_ACTIONS_PR_TARGET_CHECKOUT",
    "RULE_DOCKERFILE_LATEST_OR_SECRET_ARG",
    "RULE_DOCKERFILE_ROOT_USER",
    "RULE_DOCKERFILE_UNSAFE_RUN",
    "RULE_K8S_INSECURE_SECURITY_CONTEXT",
    "RULE_K8S_PRIVILEGED_OR_HOST_NS",
    "RULE_SCA_HIGH_CRITICAL",
    "RULE_SCA_MEDIUM_LOW",
    "RULE_TERRAFORM_DISABLED_ENCRYPTION",
    "RULE_TERRAFORM_PUBLIC_EXPOSURE",
    "DependencyVulnerability",
    "IaCDetection",
    "IaCTargetKind",
    "LockedDependency",
    "ManifestFormat",
    "OSVAdvisory",
    "OSVEcosystem",
    "OSVScanReport",
    "OSVScanner",
    "OfflineAdvisoryRule",
    "SecretDetection",
    "SecretScanConfig",
    "SecretScanner",
    "SecurityRuleMetadata",
    "UnsafeManifestError",
    "build_purl",
    "calculate_shannon_entropy",
    "classify_iac_path",
    "compute_cvss_v3_base_score",
    "detect_manifest_format",
    "extract_added_lines",
    "extract_file_path",
    "extract_pr_dependencies",
    "generate_cyclonedx_sbom",
    "generate_spdx_sbom",
    "iter_pr_added_files",
    "normalize_go_osv_version",
    "normalize_pypi_name",
    "normalize_repo_rel_path",
    "parse_dependency_manifest",
    "parse_osv_advisory",
    "redact_secret",
    "redact_secrets_in_text",
    "run_iac_scan_gate",
    "run_sca_osv_gate",
    "run_secret_scan_gate",
    "scan_iac_text",
    "scan_pr_dependencies",
    "scan_pr_iac",
    "scan_pr_secrets",
    "scan_text_secrets",
    "scan_workspace_iac",
    "scan_workspace_manifests",
]
