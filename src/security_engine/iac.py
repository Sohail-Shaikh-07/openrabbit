"""Infrastructure-as-Code (IaC) and GitHub Actions Workflow Security Scanner (OP-199).

Provides deterministic, offline security checks across four IaC and CI/CD targets:
* GitHub Actions workflows (``.github/workflows/*.yml|*.yaml``):
  - ``IAC001``: ``pull_request_target`` combined with untrusted PR head checkout
  - ``IAC002``: Untrusted ``${{ github.event.* }}`` / ``${{ github.head_ref }}``
    expression interpolation inside ``run:`` shell scripts
  - ``IAC003``: ``permissions: write-all`` or mutable branch references
    (``@main``, ``@master``, ``@HEAD``, ``@develop``) on external actions
* Dockerfiles (``Dockerfile*``, ``*.dockerfile``, ``Containerfile*``):
  - ``IAC004``: Final runtime stage running explicitly as ``USER root`` / ``USER 0``
  - ``IAC005``: Remote ``curl|sh`` / ``wget|bash`` pipe execution or ``chmod 777``
  - ``IAC006``: Mutable ``:latest`` base image tags or sensitive ``ARG`` / ``ENV`` secrets
* Kubernetes manifests (multi-document YAML with ``apiVersion`` + workload ``kind``):
  - ``IAC007``: ``privileged: true``, ``hostNetwork``/``hostPID``/``hostIPC: true``,
    or sensitive ``hostPath`` mounts
  - ``IAC008``: ``allowPrivilegeEscalation: true``, ``runAsUser: 0``,
    ``runAsNonRoot: false``, or dangerous Linux ``capabilities.add``
* Terraform HCL & JSON (``*.tf``, ``*.tf.json``):
  - ``IAC009``: World-open ``0.0.0.0/0`` / ``::/0`` ingress on sensitive/wildcard
    ports, ``publicly_accessible = true``, or public S3 bucket ACL / disabled blocks
  - ``IAC010``: Explicitly disabled encryption at rest/in transit or skipped TLS verification
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml

from agents.models import Finding, Severity
from quality.models import ToolDiagnostic, ToolRunResult, ToolStatus
from security_engine.diff_utils import (
    extract_added_lines,
    extract_file_path,
    normalize_repo_rel_path,
)
from security_engine.models import SecurityRuleMetadata

logger = logging.getLogger(__name__)

IaCTargetKind = Literal["github_actions", "dockerfile", "kubernetes", "terraform"]

MAX_IAC_FILE_BYTES = 2 * 1024 * 1024

_INLINE_IAC_ALLOWLIST_MARKERS: tuple[str, ...] = (
    "openrabbit: allowlist iac",
    "openrabbit: ignore-iac",
    "checkov:skip",
    "tfsec:ignore",
    "trivy:ignore",
    "hadolint ignore",
    "kics-scan ignore",
    "nosec",
)

# ---------------------------------------------------------------------------
# Rule catalog & CWE / OWASP Top 10 2021 / SOC2 mappings
# ---------------------------------------------------------------------------

RULE_ACTIONS_PR_TARGET_CHECKOUT = SecurityRuleMetadata(
    rule_id="IAC001",
    slug="actions-pull-request-target-checkout",
    title="Untrusted PR Head Checkout in pull_request_target Workflow",
    severity=Severity.critical,
    cwe_ids=("CWE-94", "CWE-829"),
    owasp_categories=("A08:2021-Software and Data Integrity Failures",),
    soc2_controls=("CC7.1", "CC6.1"),
    remediation=(
        "Do not check out untrusted PR head refs inside `pull_request_target` workflows "
        "that carry repository write tokens or secrets; split build/test execution into an "
        "unprivileged `pull_request` workflow."
    ),
)

RULE_ACTIONS_EXPRESSION_INJECTION = SecurityRuleMetadata(
    rule_id="IAC002",
    slug="actions-shell-expression-injection",
    title="Untrusted GitHub Event Expression Interpolated in Shell Script",
    severity=Severity.critical,
    cwe_ids=("CWE-78", "CWE-94"),
    owasp_categories=("A03:2021-Injection",),
    soc2_controls=("CC6.1", "CC7.1"),
    remediation=(
        "Bind the untrusted `${{ github.event.* }}` value to a step `env:` variable and "
        'reference it as a quoted shell environment variable (`"$VAR"`) inside `run:`.'
    ),
)

RULE_ACTIONS_PERMISSIONS_OR_UNPINNED = SecurityRuleMetadata(
    rule_id="IAC003",
    slug="actions-excessive-permissions-or-mutable-ref",
    title="Excessive Workflow Token Permissions or Mutable Action Branch Reference",
    severity=Severity.high,
    cwe_ids=("CWE-250", "CWE-829"),
    owasp_categories=("A08:2021-Software and Data Integrity Failures",),
    soc2_controls=("CC6.1", "CC6.3"),
    remediation=(
        "Declare least-privilege `permissions:` scopes instead of `write-all`, and pin "
        "third-party `uses:` actions to an immutable 40-character commit SHA or release tag."
    ),
)

RULE_DOCKERFILE_ROOT_USER = SecurityRuleMetadata(
    rule_id="IAC004",
    slug="dockerfile-root-runtime-user",
    title="Container Final Stage Runs as Root User",
    severity=Severity.high,
    cwe_ids=("CWE-250",),
    owasp_categories=("A05:2021-Security Misconfiguration",),
    soc2_controls=("CC6.1", "CC6.3"),
    remediation=(
        "Create a dedicated unprivileged user/group and switch to `USER <non-root>` in the "
        "final runtime stage of the Dockerfile."
    ),
)

RULE_DOCKERFILE_UNSAFE_RUN = SecurityRuleMetadata(
    rule_id="IAC005",
    slug="dockerfile-unsafe-pipe-or-world-writable",
    title="Unverified Remote Shell Pipe or World-Writable Permissions in Dockerfile",
    severity=Severity.high,
    cwe_ids=("CWE-494", "CWE-732"),
    owasp_categories=("A08:2021-Software and Data Integrity Failures",),
    soc2_controls=("CC7.1", "CC6.1"),
    remediation=(
        "Download installers separately and verify SHA-256 checksums or PGP signatures before "
        "execution, and use least-privilege file modes (such as `0755` or `0644`) instead of `777`."
    ),
)

RULE_DOCKERFILE_LATEST_OR_SECRET_ARG = SecurityRuleMetadata(
    rule_id="IAC006",
    slug="dockerfile-latest-tag-or-secret-layer",
    title="Mutable :latest Base Image or Secret Declared in Dockerfile ARG/ENV",
    severity=Severity.medium,
    cwe_ids=("CWE-829", "CWE-522"),
    owasp_categories=("A05:2021-Security Misconfiguration",),
    soc2_controls=("CC6.1", "CC8.1"),
    remediation=(
        "Pin `FROM` base images to an explicit version tag or `@sha256:` digest, and mount "
        "build-time credentials via `RUN --mount=type=secret` rather than `ARG` or `ENV`."
    ),
)

RULE_K8S_PRIVILEGED_OR_HOST_NS = SecurityRuleMetadata(
    rule_id="IAC007",
    slug="kubernetes-privileged-or-host-namespace",
    title="Privileged Container, Host Namespace Sharing, or Sensitive hostPath Mount",
    severity=Severity.critical,
    cwe_ids=("CWE-250", "CWE-284"),
    owasp_categories=("A05:2021-Security Misconfiguration",),
    soc2_controls=("CC6.1", "CC6.6"),
    remediation=(
        "Disable `privileged`, `hostNetwork`, `hostPID`, and `hostIPC`, and replace sensitive "
        "`hostPath` mounts with scoped `PersistentVolumeClaim`, `emptyDir`, or `secret` volumes."
    ),
)

RULE_K8S_INSECURE_SECURITY_CONTEXT = SecurityRuleMetadata(
    rule_id="IAC008",
    slug="kubernetes-insecure-security-context",
    title="Insecure Kubernetes Container SecurityContext or Dangerous Capability",
    severity=Severity.high,
    cwe_ids=("CWE-250", "CWE-732"),
    owasp_categories=("A05:2021-Security Misconfiguration",),
    soc2_controls=("CC6.1", "CC6.3"),
    remediation=(
        "Set `allowPrivilegeEscalation: false`, `runAsNonRoot: true`, a non-zero `runAsUser`, "
        "and drop `ALL` Linux capabilities without adding `SYS_ADMIN`/`NET_ADMIN`/`ALL`."
    ),
)

RULE_TERRAFORM_PUBLIC_EXPOSURE = SecurityRuleMetadata(
    rule_id="IAC009",
    slug="terraform-public-network-or-storage-exposure",
    title="Publicly Exposed Network Ingress, Database, or Storage Bucket in Terraform",
    severity=Severity.critical,
    cwe_ids=("CWE-284", "CWE-732"),
    owasp_categories=("A01:2021-Broken Access Control",),
    soc2_controls=("CC6.6", "CC6.1"),
    remediation=(
        "Restrict security-group/firewall ingress CIDRs to trusted private subnets or VPN/bastion "
        "ranges, set `publicly_accessible = false` on databases, and enforce S3 public access blocks."
    ),
)

RULE_TERRAFORM_DISABLED_ENCRYPTION = SecurityRuleMetadata(
    rule_id="IAC010",
    slug="terraform-disabled-encryption-or-tls",
    title="Disabled Storage/Transit Encryption or Skipped TLS Verification in Terraform",
    severity=Severity.high,
    cwe_ids=("CWE-311", "CWE-295"),
    owasp_categories=("A02:2021-Cryptographic Failures",),
    soc2_controls=("CC6.7", "CC6.1"),
    remediation=(
        "Enable encryption at rest (`encrypted = true` / `storage_encrypted = true` with KMS) "
        "and enforce TLS certificate validation in provider and resource configurations."
    ),
)

ALL_IAC_RULES: tuple[SecurityRuleMetadata, ...] = (
    RULE_ACTIONS_PR_TARGET_CHECKOUT,
    RULE_ACTIONS_EXPRESSION_INJECTION,
    RULE_ACTIONS_PERMISSIONS_OR_UNPINNED,
    RULE_DOCKERFILE_ROOT_USER,
    RULE_DOCKERFILE_UNSAFE_RUN,
    RULE_DOCKERFILE_LATEST_OR_SECRET_ARG,
    RULE_K8S_PRIVILEGED_OR_HOST_NS,
    RULE_K8S_INSECURE_SECURITY_CONTEXT,
    RULE_TERRAFORM_PUBLIC_EXPOSURE,
    RULE_TERRAFORM_DISABLED_ENCRYPTION,
)


@dataclass(frozen=True)
class IaCDetection:
    """One deterministic IaC or CI/CD workflow misconfiguration detection."""

    rule: SecurityRuleMetadata
    target_kind: IaCTargetKind
    file: str
    line: int
    detail: str
    resource: str = ""
    related_lines: tuple[int, ...] = ()

    def matching_diff_line(self, added_lines: set[int]) -> int | None:
        """Return the earliest touched diff line overlapping this detection, if any."""
        if self.line in added_lines:
            return self.line
        overlaps = [ln for ln in self.related_lines if ln in added_lines]
        return min(overlaps) if overlaps else None

    def to_finding(self) -> Finding:
        """Convert this IaC detection into an OpenRabbit :class:`~agents.models.Finding`."""
        compliance = self.rule.format_compliance_tags()
        resource_prefix = f"In `{self.resource}`: " if self.resource else ""
        reason_parts = [f"{resource_prefix}{self.detail.strip().rstrip('.')}."]
        if compliance:
            reason_parts.append(f"Compliance: {compliance}.")
        return Finding(
            severity=self.rule.severity,
            category="security",
            file=self.file,
            line=self.line,
            confidence=0.96,
            title=f"{self.rule.title} [{self.rule.rule_id}]",
            reason=" ".join(reason_parts),
            suggestion=self.rule.remediation,
            fix="",
        )

    def to_tool_diagnostic(self) -> ToolDiagnostic:
        """Convert this IaC detection into a Check Run :class:`~quality.models.ToolDiagnostic`."""
        compliance = self.rule.format_compliance_tags()
        suffix = f" ({compliance})" if compliance else ""
        resource_prefix = f"[{self.resource}] " if self.resource else ""
        return ToolDiagnostic(
            severity=self.rule.severity.name,
            message=f"{resource_prefix}{self.detail}{suffix}",
            file=self.file,
            line=self.line,
            column=1,
            code=self.rule.rule_id,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule.rule_id,
            "slug": self.rule.slug,
            "title": self.rule.title,
            "severity": self.rule.severity.name,
            "target_kind": self.target_kind,
            "file": self.file,
            "line": self.line,
            "resource": self.resource,
            "detail": self.detail,
            "cwe_ids": list(self.rule.cwe_ids),
            "owasp_categories": list(self.rule.owasp_categories),
            "soc2_controls": list(self.rule.soc2_controls),
            "remediation": self.rule.remediation,
        }


# ---------------------------------------------------------------------------
# Target classification & inline allowlist helpers
# ---------------------------------------------------------------------------

_WORKFLOW_DIR_RE = re.compile(r"(?:^|/)\.github/workflows/[^/]+\.ya?ml$", re.IGNORECASE)
_K8S_WORKLOAD_KINDS: frozenset[str] = frozenset(
    {
        "Pod",
        "Deployment",
        "StatefulSet",
        "DaemonSet",
        "ReplicaSet",
        "ReplicationController",
        "Job",
        "CronJob",
        "List",
    }
)


def classify_iac_path(file_path: str, content: str | None = None) -> IaCTargetKind | None:
    """Classify ``file_path`` (and optional YAML ``content``) into an :data:`IaCTargetKind`."""
    normalized = normalize_repo_rel_path(file_path)
    if not normalized:
        return None
    if _WORKFLOW_DIR_RE.search(normalized) is not None:
        return "github_actions"

    posix = PurePosixPath(normalized)
    lower_name = posix.name.lower()
    if (
        lower_name in {"dockerfile", "containerfile"}
        or lower_name.startswith(("dockerfile.", "containerfile."))
        or lower_name.endswith((".dockerfile", ".containerfile"))
    ):
        return "dockerfile"

    if lower_name.endswith((".tf", ".tf.json")):
        return "terraform"

    if lower_name.endswith((".yml", ".yaml")):
        if content is not None:
            if _looks_like_k8s_yaml(content):
                return "kubernetes"
            return None
        # When content is unavailable (diff-only check), inspect path hints
        lower_parts = {p.lower() for p in posix.parts}
        if lower_parts & {"k8s", "kubernetes", "manifests", "deploy", "deployments", "helm"}:
            return "kubernetes"
    return None


def _looks_like_k8s_yaml(content: str) -> bool:
    return (
        re.search(r"(?m)^\s*apiVersion\s*:\s*\S+", content) is not None
        and re.search(r"(?m)^\s*kind\s*:\s*\S+", content) is not None
    )


def _is_allowlisted_line(lines: Sequence[str], line_num: int) -> bool:
    if line_num < 1 or line_num > len(lines):
        return False
    candidates = [lines[line_num - 1].lower()]
    if line_num >= 2:
        prev = lines[line_num - 2].strip().lower()
        if prev.startswith(("#", "//", "/*")):
            candidates.append(prev)
    return any(marker in text for text in candidates for marker in _INLINE_IAC_ALLOWLIST_MARKERS)


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def scan_iac_text(file_path: str, content: str) -> list[IaCDetection]:
    """Scan a complete IaC / workflow file ``content`` and return deterministic detections."""
    detections, _ = _scan_iac_text_with_status(file_path, content)
    return detections


def _scan_iac_text_with_status(
    file_path: str,
    content: str,
) -> tuple[list[IaCDetection], bool]:
    """Scan ``content`` and return ``(detections, parse_succeeded)``."""
    normalized_path = normalize_repo_rel_path(file_path)
    if not normalized_path:
        return [], True
    encoded_len = len(content.encode("utf-8", errors="replace"))
    if encoded_len > MAX_IAC_FILE_BYTES:
        logger.warning("Skipping oversized IaC file %s (%d bytes)", normalized_path, encoded_len)
        return [], True

    target_kind = classify_iac_path(normalized_path, content) or classify_iac_path(
        normalized_path, None
    )
    if target_kind is None:
        return [], True

    lines = content.splitlines()
    parse_ok = True
    if target_kind == "github_actions":
        raw_detections, parse_ok = _scan_github_actions_workflow(normalized_path, content, lines)
    elif target_kind == "dockerfile":
        raw_detections = _scan_dockerfile(normalized_path, content, lines)
    elif target_kind == "kubernetes":
        raw_detections, parse_ok = _scan_kubernetes_yaml(normalized_path, content, lines)
    elif target_kind == "terraform":
        raw_detections, parse_ok = _scan_terraform(normalized_path, content, lines)
    else:
        raw_detections = []

    filtered = [det for det in raw_detections if not _is_allowlisted_line(lines, det.line)]
    return _deduplicate_iac_detections(filtered), parse_ok


def scan_pr_iac(pr_payload: object) -> list[IaCDetection]:
    """Scan added/modified IaC and workflow files in a :class:`~github_.pr.PullRequestPayload`."""
    files = getattr(pr_payload, "files", None)
    if not isinstance(files, list):
        return []

    detections: list[IaCDetection] = []
    for file_obj in files:
        if bool(getattr(file_obj, "is_binary", False)):
            continue
        status = str(getattr(file_obj, "status", "") or "").lower()
        if status == "removed":
            continue
        file_path = normalize_repo_rel_path(extract_file_path(file_obj))
        if not file_path:
            continue
        added_lines = extract_added_lines(file_obj)
        if not added_lines:
            continue
        added_line_numbers = {ln for ln, _ in added_lines}

        source_text = getattr(file_obj, "source_text", None)
        if isinstance(source_text, str) and source_text.strip():
            full_detections, parse_ok = _scan_iac_text_with_status(file_path, source_text)
            if parse_ok:
                if status == "added":
                    detections.extend(full_detections)
                else:
                    for det in full_detections:
                        matched_ln = det.matching_diff_line(added_line_numbers)
                        if matched_ln is not None:
                            detections.append(
                                det if matched_ln == det.line else replace(det, line=matched_ln)
                            )
                continue

        detections.extend(
            _scan_iac_added_diff_lines(file_path, added_lines, is_new_file=(status == "added"))
        )

    return _deduplicate_iac_detections(detections)


def scan_workspace_iac(workspace: Path) -> list[IaCDetection]:
    """Scan all GitHub Actions, Dockerfile, Kubernetes, and Terraform files in ``workspace``."""
    excluded_dirs = {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "target",
        "dist",
        "build",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "reference",
        "dataset",
    }
    root = workspace.resolve()
    detections: list[IaCDetection] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in excluded_dirs for part in rel_parts[:-1]):
            continue
        rel_posix = "/".join(rel_parts)
        lower_name = path.name.lower()
        if not (
            lower_name.endswith(
                (".yml", ".yaml", ".tf", ".tf.json", ".dockerfile", ".containerfile")
            )
            or lower_name in {"dockerfile", "containerfile"}
            or lower_name.startswith(("dockerfile.", "containerfile."))
        ):
            continue
        try:
            if path.stat().st_size > MAX_IAC_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8")
            detections.extend(scan_iac_text(rel_posix, text))
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Skipping unreadable IaC file %s: %s", rel_posix, exc)
    return _deduplicate_iac_detections(detections)


def run_iac_scan_gate(pr_payload: object) -> ToolRunResult:
    """Execute deterministic PR IaC scanning and package results as a :class:`ToolRunResult`."""
    started = time.perf_counter()
    detections = scan_pr_iac(pr_payload)
    duration_ms = (time.perf_counter() - started) * 1000.0
    diagnostics = tuple(item.to_tool_diagnostic() for item in detections)
    if detections:
        status = ToolStatus.failed
        summary = f"Detected {len(detections)} IaC / workflow security issue(s) in PR diff."
    else:
        status = ToolStatus.passed
        summary = "No IaC or GitHub Actions workflow security issues detected in PR diff."
    return ToolRunResult(
        tool="iac_scanner",
        status=status,
        command=("openrabbit-iac-scanner", "--diff"),
        exit_code=1 if detections else 0,
        duration_ms=duration_ms,
        summary=summary,
        diagnostics=diagnostics,
    )


# ---------------------------------------------------------------------------
# 1. GitHub Actions Workflow Scanner (IAC001, IAC002, IAC003)
# ---------------------------------------------------------------------------

_ACTIONS_EXPR_RE = re.compile(r"\$\{\{\s*(?P<expr>.*?)\s*\}\}", re.DOTALL)
_UNTRUSTED_GH_CONTEXT_RE = re.compile(
    r"\b(?:"
    r"github\.head_ref"
    r"|github\.event\.issue\.(?:title|body)"
    r"|github\.event\.pull_request\.(?:title|body|head\.(?:ref|label|repo\.default_branch))"
    r"|github\.event\.(?:comment|review|review_comment)\.body"
    r"|github\.event\.discussion\.(?:title|body)"
    r"|github\.event\.pages\[[^\]]*\]\.page_name"
    r"|github\.event\.commits\[[^\]]*\]\.(?:message|author\.(?:name|email))"
    r"|github\.event\.head_commit\.(?:message|author\.(?:name|email))"
    r")\b"
)
_UNTRUSTED_PR_CHECKOUT_REF_RE = re.compile(
    r"(?:github\.event\.pull_request\.head\.(?:sha|ref)|github\.head_ref|refs/pull/\$\{\{[^}]*\}\}/(?:merge|head))"
)
_GH_PR_CHECKOUT_CMD_RE = re.compile(r"\bgh\s+pr\s+checkout\b")
_USES_MUTABLE_BRANCH_RE = re.compile(
    r"^(?P<action>[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)@(?P<ref>main|master|HEAD|develop|dev|trunk|latest)$",
    re.IGNORECASE,
)


def _find_line_matching(
    lines: Sequence[str],
    pattern: re.Pattern[str],
    *,
    start_line: int = 1,
    end_line: int | None = None,
) -> int:
    upper = min(len(lines), end_line if end_line is not None else len(lines))
    for ln in range(max(1, start_line), upper + 1):
        if pattern.search(lines[ln - 1]) is not None:
            return ln
    return max(1, start_line)


def _workflow_triggers_pr_target(workflow: Mapping[Any, Any]) -> bool:
    # Note: PyYAML (YAML 1.1) parses unquoted `on:` as boolean `True`!
    on_block = workflow.get("on") if "on" in workflow else workflow.get(True)
    if isinstance(on_block, str):
        return on_block.strip() == "pull_request_target"
    if isinstance(on_block, list):
        return any(str(item).strip() == "pull_request_target" for item in on_block)
    if isinstance(on_block, dict):
        return "pull_request_target" in on_block
    return False


def _scan_github_actions_workflow(
    file_path: str,
    content: str,
    lines: Sequence[str],
) -> tuple[list[IaCDetection], bool]:
    try:
        loaded = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        logger.warning("Skipping malformed GitHub Actions YAML %s: %s", file_path, exc)
        return [], False
    if not isinstance(loaded, dict):
        return [], False

    detections: list[IaCDetection] = []
    has_pr_target = _workflow_triggers_pr_target(loaded)
    pr_target_line = (
        _find_line_matching(lines, re.compile(r"\bpull_request_target\b")) if has_pr_target else 1
    )

    # Top-level permissions: write-all
    top_perms = loaded.get("permissions")
    if isinstance(top_perms, str) and top_perms.strip().lower() == "write-all":
        perm_ln = _find_line_matching(lines, re.compile(r"(?i)^\s*permissions\s*:\s*write-all\b"))
        detections.append(
            IaCDetection(
                rule=RULE_ACTIONS_PERMISSIONS_OR_UNPINNED,
                target_kind="github_actions",
                file=file_path,
                line=perm_ln,
                resource="workflow.permissions",
                detail="Workflow grants `permissions: write-all` across all GITHUB_TOKEN scopes",
                related_lines=(perm_ln,),
            )
        )

    # Line-accurate scan of `run:` blocks, `uses:` refs, job `permissions: write-all`,
    # and `pull_request_target` untrusted checkouts
    detections.extend(
        _scan_actions_yaml_lines(
            file_path=file_path,
            lines=lines,
            loaded=loaded,
            has_pr_target=has_pr_target,
            pr_target_line=pr_target_line,
        )
    )
    return detections, True


def _scan_actions_yaml_lines(
    *,
    file_path: str,
    lines: Sequence[str],
    loaded: Mapping[Any, Any],
    has_pr_target: bool,
    pr_target_line: int,
) -> list[IaCDetection]:
    detections: list[IaCDetection] = []

    # 1. Inspect structured jobs/steps for `pull_request_target` untrusted checkouts & job write-all
    jobs = loaded.get("jobs")
    if isinstance(jobs, dict):
        for job_id, job_cfg in jobs.items():
            if not isinstance(job_cfg, dict):
                continue
            job_header_re = re.compile(rf"^\s{{2,4}}{re.escape(str(job_id))}\s*:")
            job_start_ln = _find_line_matching(lines, job_header_re)

            job_perms = job_cfg.get("permissions")
            if isinstance(job_perms, str) and job_perms.strip().lower() == "write-all":
                perm_ln = _find_line_matching(
                    lines,
                    re.compile(r"(?i)^\s+permissions\s*:\s*write-all\b"),
                    start_line=job_start_ln,
                )
                detections.append(
                    IaCDetection(
                        rule=RULE_ACTIONS_PERMISSIONS_OR_UNPINNED,
                        target_kind="github_actions",
                        file=file_path,
                        line=perm_ln,
                        resource=f"jobs.{job_id}.permissions",
                        detail=f"Job `{job_id}` grants `permissions: write-all` on GITHUB_TOKEN",
                        related_lines=(job_start_ln, perm_ln),
                    )
                )

            steps = job_cfg.get("steps")
            if not isinstance(steps, list):
                continue
            search_cursor = job_start_ln
            for step_idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    continue
                uses_val = step.get("uses")
                if isinstance(uses_val, str):
                    uses_clean = uses_val.strip()
                    step_ln = _find_line_matching(
                        lines,
                        re.compile(rf"uses\s*:\s*['\"]?{re.escape(uses_clean)}['\"]?"),
                        start_line=search_cursor,
                    )
                    search_cursor = max(search_cursor, step_ln)

                    if not uses_clean.startswith(("./", "docker://")):
                        m_branch = _USES_MUTABLE_BRANCH_RE.match(uses_clean)
                        if m_branch is not None:
                            detections.append(
                                IaCDetection(
                                    rule=RULE_ACTIONS_PERMISSIONS_OR_UNPINNED,
                                    target_kind="github_actions",
                                    file=file_path,
                                    line=step_ln,
                                    resource=f"jobs.{job_id}.steps[{step_idx}]",
                                    detail=(
                                        f"Step references external action `{uses_clean}` via mutable "
                                        f"branch/tag `@{m_branch.group('ref')}` instead of an immutable SHA or version tag"
                                    ),
                                    related_lines=(step_ln,),
                                )
                            )

                    if has_pr_target and "actions/checkout" in uses_clean.lower():
                        with_cfg = step.get("with")
                        ref_val = (
                            str(with_cfg.get("ref", "") or "") if isinstance(with_cfg, dict) else ""
                        )
                        if ref_val and _UNTRUSTED_PR_CHECKOUT_REF_RE.search(ref_val) is not None:
                            ref_ln = _find_line_matching(
                                lines,
                                re.compile(r"\bref\s*:"),
                                start_line=step_ln,
                                end_line=min(len(lines), step_ln + 12),
                            )
                            detections.append(
                                IaCDetection(
                                    rule=RULE_ACTIONS_PR_TARGET_CHECKOUT,
                                    target_kind="github_actions",
                                    file=file_path,
                                    line=ref_ln,
                                    resource=f"jobs.{job_id}.steps[{step_idx}]",
                                    detail=(
                                        f"`pull_request_target` workflow checks out untrusted PR head "
                                        f"`{ref_val.strip()}` with privileged base-repo context"
                                    ),
                                    related_lines=(pr_target_line, step_ln, ref_ln),
                                )
                            )

                run_val = step.get("run")
                if isinstance(run_val, str):
                    run_header_ln = _find_line_matching(
                        lines,
                        re.compile(r"^\s*(?:-\s+)?run\s*:"),
                        start_line=search_cursor,
                    )
                    search_cursor = max(search_cursor, run_header_ln)
                    if has_pr_target and _GH_PR_CHECKOUT_CMD_RE.search(run_val):
                        gh_ln = _find_line_matching(
                            lines,
                            _GH_PR_CHECKOUT_CMD_RE,
                            start_line=run_header_ln,
                        )
                        detections.append(
                            IaCDetection(
                                rule=RULE_ACTIONS_PR_TARGET_CHECKOUT,
                                target_kind="github_actions",
                                file=file_path,
                                line=gh_ln,
                                resource=f"jobs.{job_id}.steps[{step_idx}]",
                                detail=(
                                    "`pull_request_target` workflow executes `gh pr checkout` on "
                                    "untrusted pull request code"
                                ),
                                related_lines=(pr_target_line, gh_ln),
                            )
                        )

                    active_script = "\n".join(
                        sl for sl in run_val.splitlines() if not sl.lstrip().startswith("#")
                    )
                    for expr_m in _ACTIONS_EXPR_RE.finditer(active_script):
                        untrusted = _UNTRUSTED_GH_CONTEXT_RE.search(expr_m.group("expr"))
                        if untrusted is not None:
                            expr_ln = _find_line_matching(
                                lines,
                                re.compile(re.escape(untrusted.group(0))),
                                start_line=run_header_ln,
                            )
                            detections.append(
                                IaCDetection(
                                    rule=RULE_ACTIONS_EXPRESSION_INJECTION,
                                    target_kind="github_actions",
                                    file=file_path,
                                    line=expr_ln,
                                    resource="steps.run",
                                    detail=(
                                        f"Untrusted GitHub event expression `${{{{ {untrusted.group(0)} }}}}` "
                                        "is interpolated directly into a `run:` shell script"
                                    ),
                                    related_lines=(run_header_ln, expr_ln),
                                )
                            )

    # 2. Exact line-level scan of `run:` shell blocks (covers composite actions & inline blocks)
    detections.extend(_scan_actions_run_blocks_in_lines(file_path, lines))
    return detections


def _scan_actions_run_blocks_in_lines(
    file_path: str,
    lines: Sequence[str],
) -> list[IaCDetection]:
    detections: list[IaCDetection] = []
    run_key_re = re.compile(r"^(?P<indent>\s*)(?:-\s+)?run\s*:\s*(?P<rest>.*)$")
    idx = 0
    total = len(lines)
    while idx < total:
        raw_line = lines[idx]
        if raw_line.lstrip().startswith("#"):
            idx += 1
            continue
        m_run = run_key_re.match(raw_line)
        if m_run is None:
            idx += 1
            continue

        dash_offset = 2 if m_run.group(0).lstrip().startswith("- ") else 0
        base_indent = len(m_run.group("indent")) + dash_offset
        rest = m_run.group("rest").strip()
        block_start_ln = idx + 1

        if rest.startswith(("|", ">")) or rest == "":
            idx += 1
            block_lines: list[tuple[int, str]] = []
            while idx < total:
                sub_line = lines[idx]
                sub_stripped = sub_line.strip()
                if not sub_stripped:
                    block_lines.append((idx + 1, sub_line))
                    idx += 1
                    continue
                sub_indent = len(sub_line) - len(sub_line.lstrip())
                if sub_indent <= base_indent:
                    break
                block_lines.append((idx + 1, sub_line))
                idx += 1
            for ln, b_text in block_lines:
                if b_text.lstrip().startswith("#"):
                    continue
                for expr_m in _ACTIONS_EXPR_RE.finditer(b_text):
                    untrusted = _UNTRUSTED_GH_CONTEXT_RE.search(expr_m.group("expr"))
                    if untrusted is not None:
                        detections.append(
                            IaCDetection(
                                rule=RULE_ACTIONS_EXPRESSION_INJECTION,
                                target_kind="github_actions",
                                file=file_path,
                                line=ln,
                                resource="steps.run",
                                detail=(
                                    f"Untrusted GitHub event expression `${{{{ {untrusted.group(0)} }}}}` "
                                    "is interpolated directly into a `run:` shell script"
                                ),
                                related_lines=(block_start_ln, ln),
                            )
                        )
            continue

        for expr_m in _ACTIONS_EXPR_RE.finditer(rest):
            untrusted = _UNTRUSTED_GH_CONTEXT_RE.search(expr_m.group("expr"))
            if untrusted is not None:
                detections.append(
                    IaCDetection(
                        rule=RULE_ACTIONS_EXPRESSION_INJECTION,
                        target_kind="github_actions",
                        file=file_path,
                        line=block_start_ln,
                        resource="steps.run",
                        detail=(
                            f"Untrusted GitHub event expression `${{{{ {untrusted.group(0)} }}}}` "
                            "is interpolated directly into a `run:` shell script"
                        ),
                        related_lines=(block_start_ln,),
                    )
                )
        idx += 1

    return detections


# ---------------------------------------------------------------------------
# 2. Dockerfile Scanner (IAC004, IAC005, IAC006)
# ---------------------------------------------------------------------------

_DOCKER_PIPE_SHELL_RE = re.compile(
    r"(?i)\b(?:curl|wget)\b[^|;&\n]*\|\s*(?:/bin/|/usr/bin/|env\s+)?(?:ba|z|da|k|a)?sh\b"
)
_DOCKER_CHMOD_777_RE = re.compile(
    r"(?:^|[;&|\s])chmod\s+(?:-[Rfv]+\s+)*(?:0?777|a\+[rwx]*w[rwx]*)\b"
)
_DOCKER_SECRET_VAR_RE = re.compile(
    r"(?i)^(?:[A-Za-z0-9_]*?(?:SECRET|PASSWORD|PASSWD|PWD|API_KEY|APIKEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_KEY|CLIENT_SECRET|WEBHOOK_SECRET|SIGNING_KEY)[A-Za-z0-9_]*)$"
)
_DOCKER_SAFE_VAR_SUFFIXES: tuple[str, ...] = (
    "_PATH",
    "_FILE",
    "_DIR",
    "_URL",
    "_URI",
    "_ENDPOINT",
    "_NAME",
    "_HEADER",
    "_ENV",
    "_VAR",
    "_LEN",
    "_LENGTH",
    "_TTL",
    "_TIMEOUT",
    "_ALGORITHM",
    "_PUBLIC_KEY",
    "_KEY_ID",
    "_ID",
)


def _iter_dockerfile_instructions(
    lines: Sequence[str],
) -> list[tuple[int, tuple[int, ...], str, str]]:
    """Parse logical Dockerfile instructions across ``\\`` continuations."""
    instructions: list[tuple[int, tuple[int, ...], str, str]] = []
    acc_parts: list[str] = []
    acc_lines: list[int] = []

    for ln, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped:
            if acc_parts:
                joined = " ".join(acc_parts).strip()
                parts = joined.split(None, 1)
                if parts:
                    instructions.append(
                        (
                            acc_lines[0],
                            tuple(acc_lines),
                            parts[0].upper(),
                            parts[1] if len(parts) > 1 else "",
                        )
                    )
                acc_parts = []
                acc_lines = []
            continue
        if stripped.startswith("#"):
            # BuildKit allows comments inside backslash-continued instructions without breaking continuation
            continue
        if stripped.endswith("\\"):
            acc_parts.append(stripped[:-1].strip())
            acc_lines.append(ln)
            continue
        acc_parts.append(stripped)
        acc_lines.append(ln)
        joined = " ".join(acc_parts).strip()
        parts = joined.split(None, 1)
        if parts:
            instructions.append(
                (
                    acc_lines[0],
                    tuple(acc_lines),
                    parts[0].upper(),
                    parts[1] if len(parts) > 1 else "",
                )
            )
        acc_parts = []
        acc_lines = []

    if acc_parts:
        joined = " ".join(acc_parts).strip()
        parts = joined.split(None, 1)
        if parts:
            instructions.append(
                (
                    acc_lines[0],
                    tuple(acc_lines),
                    parts[0].upper(),
                    parts[1] if len(parts) > 1 else "",
                )
            )
    return instructions


def _is_root_user_spec(user_arg: str) -> bool:
    primary = user_arg.strip().split()[0].split(":", 1)[0].strip().lower()
    return primary in {"root", "0"}


def _is_sensitive_docker_var(var_name: str) -> bool:
    upper = var_name.strip().upper()
    if upper.startswith("PUBLIC_") or any(upper.endswith(sfx) for sfx in _DOCKER_SAFE_VAR_SUFFIXES):
        return False
    return _DOCKER_SECRET_VAR_RE.match(upper) is not None


def _scan_dockerfile(
    file_path: str,
    content: str,
    lines: Sequence[str],
    *,
    evaluate_final_stage_user: bool = True,
) -> list[IaCDetection]:
    del content
    instructions = _iter_dockerfile_instructions(lines)
    if not instructions:
        return []

    detections: list[IaCDetection] = []
    stage_aliases: set[str] = set()
    stage_effective_users: dict[str, str | None] = {}
    stages: list[tuple[str | None, str, list[tuple[int, tuple[int, ...], str, str]]]] = []
    current_stage: list[tuple[int, tuple[int, ...], str, str]] = []
    current_alias: str | None = None
    current_base: str = ""

    def _finalize_stage(
        alias: str | None,
        base_lower: str,
        stage_insts: list[tuple[int, tuple[int, ...], str, str]],
    ) -> None:
        stages.append((alias, base_lower, stage_insts))
        user_insts = [it for it in stage_insts if it[2] == "USER"]
        eff_user = user_insts[-1][3] if user_insts else stage_effective_users.get(base_lower)
        if alias:
            stage_effective_users[alias] = eff_user

    for inst in instructions:
        start_ln, span, keyword, rest = inst
        if keyword == "FROM":
            if current_stage:
                _finalize_stage(current_alias, current_base, current_stage)
            current_stage = [inst]
            current_alias = None
            current_base = ""
            # Parse `FROM [--platform=...] <image> [AS <alias>]`
            tokens = [tok for tok in rest.split() if not tok.startswith("--")]
            if tokens:
                image_ref = tokens[0]
                current_base = image_ref.lower()
                if len(tokens) >= 3 and tokens[1].upper() == "AS":
                    current_alias = tokens[2].lower()
                    stage_aliases.add(current_alias)
                base_no_digest = image_ref.split("@", 1)[0]
                last_segment = base_no_digest.rsplit("/", 1)[-1]
                if (
                    image_ref.lower() != "scratch"
                    and image_ref.lower() not in stage_aliases
                    and "@sha256:" not in image_ref.lower()
                    and not image_ref.startswith("$")
                    and (
                        ":" not in last_segment
                        or last_segment.rsplit(":", 1)[-1].lower() == "latest"
                    )
                ):
                    detections.append(
                        IaCDetection(
                            rule=RULE_DOCKERFILE_LATEST_OR_SECRET_ARG,
                            target_kind="dockerfile",
                            file=file_path,
                            line=start_ln,
                            resource=f"FROM {image_ref}",
                            detail=(
                                f"Base image `{image_ref}` uses an unpinned or `:latest` tag "
                                "instead of an immutable version or `@sha256:` digest"
                            ),
                            related_lines=span,
                        )
                    )
            continue

        current_stage.append(inst)

        if keyword == "RUN":
            if _DOCKER_PIPE_SHELL_RE.search(rest) is not None:
                detections.append(
                    IaCDetection(
                        rule=RULE_DOCKERFILE_UNSAFE_RUN,
                        target_kind="dockerfile",
                        file=file_path,
                        line=start_ln,
                        resource="RUN",
                        detail="Dockerfile `RUN` pipes a remote `curl`/`wget` download directly into a shell without integrity verification",
                        related_lines=span,
                    )
                )
            if _DOCKER_CHMOD_777_RE.search(rest) is not None:
                detections.append(
                    IaCDetection(
                        rule=RULE_DOCKERFILE_UNSAFE_RUN,
                        target_kind="dockerfile",
                        file=file_path,
                        line=start_ln,
                        resource="RUN chmod",
                        detail="Dockerfile `RUN` sets world-writable `777` / `a+w` permissions inside image layers",
                        related_lines=span,
                    )
                )

        elif keyword in {"ARG", "ENV"}:
            # Extract declared variable names (`ARG SECRET_KEY` / `ARG SECRET_KEY=...` / `ENV A=1 B=2`)
            var_candidates = _extract_docker_arg_env_names(keyword, rest)
            for var_name in var_candidates:
                if _is_sensitive_docker_var(var_name):
                    detections.append(
                        IaCDetection(
                            rule=RULE_DOCKERFILE_LATEST_OR_SECRET_ARG,
                            target_kind="dockerfile",
                            file=file_path,
                            line=start_ln,
                            resource=f"{keyword} {var_name}",
                            detail=(
                                f"Sensitive variable `{var_name}` declared via `{keyword}` persists in "
                                "Docker image metadata and `docker history`"
                            ),
                            related_lines=span,
                        )
                    )

    if current_stage:
        _finalize_stage(current_alias, current_base, current_stage)

    # Check final runtime stage USER state (including USER inherited from an earlier stage alias)
    if evaluate_final_stage_user and stages:
        _, final_base_lower, final_stage = stages[-1]
        user_instructions = [item for item in final_stage if item[2] == "USER"]
        if user_instructions:
            last_user_ln, last_user_span, _, last_user_val = user_instructions[-1]
            if _is_root_user_spec(last_user_val):
                detections.append(
                    IaCDetection(
                        rule=RULE_DOCKERFILE_ROOT_USER,
                        target_kind="dockerfile",
                        file=file_path,
                        line=last_user_ln,
                        resource=f"USER {last_user_val.strip()}",
                        detail="Final Dockerfile runtime stage sets `USER root`/`0` without dropping privileges",
                        related_lines=last_user_span,
                    )
                )
        else:
            inherited_user = stage_effective_users.get(final_base_lower)
            first_ln, first_span, first_kw, first_rest = final_stage[0]
            from_tokens = [t for t in first_rest.split() if not t.startswith("--")]
            base_img = from_tokens[0].lower() if (first_kw == "FROM" and from_tokens) else ""
            if inherited_user is not None:
                if _is_root_user_spec(inherited_user):
                    detections.append(
                        IaCDetection(
                            rule=RULE_DOCKERFILE_ROOT_USER,
                            target_kind="dockerfile",
                            file=file_path,
                            line=first_ln,
                            resource=f"FROM {from_tokens[0]}",
                            detail=(
                                f"Final Dockerfile runtime stage inherits `USER {inherited_user.strip()}` "
                                f"from stage `{from_tokens[0]}` without dropping privileges"
                            ),
                            related_lines=first_span,
                        )
                    )
            elif (
                first_kw == "FROM"
                and base_img
                and base_img != "scratch"
                and not base_img.startswith("$")
            ):
                detections.append(
                    IaCDetection(
                        rule=RULE_DOCKERFILE_ROOT_USER,
                        target_kind="dockerfile",
                        file=file_path,
                        line=first_ln,
                        resource=f"FROM {from_tokens[0]}",
                        detail="Final Dockerfile runtime stage omits a non-root `USER` instruction and defaults to root",
                        related_lines=first_span,
                    )
                )
    elif not evaluate_final_stage_user:
        # Diff-only partial hunk mode: only flag explicit `USER root` / `USER 0`
        for start_ln, span, keyword, rest in instructions:
            if keyword == "USER" and _is_root_user_spec(rest):
                detections.append(
                    IaCDetection(
                        rule=RULE_DOCKERFILE_ROOT_USER,
                        target_kind="dockerfile",
                        file=file_path,
                        line=start_ln,
                        resource=f"USER {rest.strip()}",
                        detail="Dockerfile switches execution user to `root`/`0`",
                        related_lines=span,
                    )
                )

    return detections


def _extract_docker_arg_env_names(keyword: str, rest: str) -> list[str]:
    cleaned = rest.strip()
    if not cleaned:
        return []
    if keyword == "ARG":
        name = cleaned.split("=", 1)[0].strip()
        return [name] if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name) else []
    if "=" not in cleaned:
        # Legacy `ENV KEY VALUE` form
        first = cleaned.split(None, 1)[0].strip()
        return [first] if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", first) else []
    return [m.group(1) for m in re.finditer(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=", cleaned)]


# ---------------------------------------------------------------------------
# 3. Kubernetes Multi-Document Manifest Scanner (IAC007, IAC008)
# ---------------------------------------------------------------------------

_SENSITIVE_K8S_HOSTPATHS: tuple[str, ...] = (
    "/",
    "/etc",
    "/proc",
    "/sys",
    "/root",
    "/var/run",
    "/run",
    "/var/lib/kubelet",
    "/var/lib/docker",
)
_DANGEROUS_LINUX_CAPABILITIES: frozenset[str] = frozenset(
    {
        "ALL",
        "SYS_ADMIN",
        "NET_ADMIN",
        "SYS_PTRACE",
        "SYS_MODULE",
        "DAC_READ_SEARCH",
        "SYS_RAWIO",
    }
)


def _split_yaml_documents_with_start_lines(content: str) -> list[tuple[int, str]]:
    docs: list[tuple[int, str]] = []
    cur_lines: list[str] = []
    cur_start = 1
    for ln, raw in enumerate(content.splitlines(), start=1):
        if re.match(r"^---(?:\s+#.*|\s*)$", raw):
            if any(item.strip() and not item.strip().startswith("#") for item in cur_lines):
                docs.append((cur_start, "\n".join(cur_lines)))
            cur_lines = []
            cur_start = ln + 1
            continue
        if not cur_lines:
            cur_start = ln
        cur_lines.append(raw)
    if any(item.strip() and not item.strip().startswith("#") for item in cur_lines):
        docs.append((cur_start, "\n".join(cur_lines)))
    return docs


def _scan_kubernetes_yaml(
    file_path: str,
    content: str,
    lines: Sequence[str],
) -> tuple[list[IaCDetection], bool]:
    detections: list[IaCDetection] = []
    parsed_any = False
    had_error = False
    for doc_start_ln, doc_text in _split_yaml_documents_with_start_lines(content):
        try:
            loaded = yaml.safe_load(doc_text)
        except yaml.YAMLError as exc:
            logger.warning("Skipping malformed Kubernetes YAML document in %s: %s", file_path, exc)
            had_error = True
            continue
        if not isinstance(loaded, dict):
            continue
        parsed_any = True
        doc_end_ln = doc_start_ln + len(doc_text.splitlines()) - 1
        detections.extend(
            _scan_k8s_object(
                file_path=file_path,
                obj=loaded,
                lines=lines,
                doc_start_ln=doc_start_ln,
                doc_end_ln=doc_end_ln,
            )
        )
    return detections, (parsed_any and not had_error)


def _scan_k8s_object(
    *,
    file_path: str,
    obj: Mapping[str, Any],
    lines: Sequence[str],
    doc_start_ln: int,
    doc_end_ln: int,
) -> list[IaCDetection]:
    api_version = obj.get("apiVersion")
    kind = obj.get("kind")
    if not isinstance(api_version, str) or not isinstance(kind, str):
        return []
    if kind not in _K8S_WORKLOAD_KINDS:
        return []

    if kind == "List":
        items = obj.get("items")
        if not isinstance(items, list):
            return []
        out: list[IaCDetection] = []
        for sub in items:
            if isinstance(sub, dict):
                out.extend(
                    _scan_k8s_object(
                        file_path=file_path,
                        obj=sub,
                        lines=lines,
                        doc_start_ln=doc_start_ln,
                        doc_end_ln=doc_end_ln,
                    )
                )
        return out

    metadata = obj.get("metadata")
    workload_name = (
        str(metadata.get("name", "") or "unnamed") if isinstance(metadata, dict) else "unnamed"
    )
    resource_id = f"{kind}/{workload_name}"

    pod_spec = _extract_k8s_pod_spec(kind, obj)
    if not isinstance(pod_spec, dict):
        return []

    detections: list[IaCDetection] = []
    for host_flag in ("hostNetwork", "hostPID", "hostIPC"):
        if pod_spec.get(host_flag) is True:
            ln = _find_line_matching(
                lines,
                re.compile(rf"^\s*{host_flag}\s*:\s*true\b", re.IGNORECASE),
                start_line=doc_start_ln,
                end_line=doc_end_ln,
            )
            detections.append(
                IaCDetection(
                    rule=RULE_K8S_PRIVILEGED_OR_HOST_NS,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource=resource_id,
                    detail=f"Pod spec enables `{host_flag}: true`, sharing the node's host namespace",
                    related_lines=(ln,),
                )
            )

    volumes = pod_spec.get("volumes")
    if isinstance(volumes, list):
        for vol in volumes:
            if not isinstance(vol, dict):
                continue
            host_path_cfg = vol.get("hostPath")
            if not isinstance(host_path_cfg, dict):
                continue
            mount_path = str(host_path_cfg.get("path", "") or "").strip()
            normalized_mount = mount_path.rstrip("/") or "/"
            if any(
                normalized_mount == sens or normalized_mount.startswith(sens.rstrip("/") + "/")
                for sens in _SENSITIVE_K8S_HOSTPATHS
            ):
                ln = _find_line_matching(
                    lines,
                    re.compile(rf"path\s*:\s*['\"]?{re.escape(mount_path)}['\"]?"),
                    start_line=doc_start_ln,
                    end_line=doc_end_ln,
                )
                hp_ln = _find_line_matching(
                    lines,
                    re.compile(r"\bhostPath\s*:"),
                    start_line=doc_start_ln,
                    end_line=ln,
                )
                detections.append(
                    IaCDetection(
                        rule=RULE_K8S_PRIVILEGED_OR_HOST_NS,
                        target_kind="kubernetes",
                        file=file_path,
                        line=ln,
                        resource=resource_id,
                        detail=f"Volume mounts sensitive host filesystem path `hostPath: {mount_path}`",
                        related_lines=(hp_ln, ln),
                    )
                )

    pod_sec_ctx = pod_spec.get("securityContext")
    pod_run_as_user = pod_sec_ctx.get("runAsUser") if isinstance(pod_sec_ctx, dict) else None

    all_containers: list[tuple[str, Mapping[str, Any]]] = []
    for field_name in ("containers", "initContainers", "ephemeralContainers"):
        c_list = pod_spec.get(field_name)
        if isinstance(c_list, list):
            for c_item in c_list:
                if isinstance(c_item, dict):
                    c_name = str(c_item.get("name", "") or field_name)
                    all_containers.append((c_name, c_item))

    if pod_run_as_user == 0 and (
        not all_containers
        or any(
            not isinstance(c.get("securityContext"), dict)
            or c["securityContext"].get("runAsUser", 0) == 0
            for _, c in all_containers
        )
    ):
        ln = _find_line_matching(
            lines,
            re.compile(r"^\s*runAsUser\s*:\s*0\b"),
            start_line=doc_start_ln,
            end_line=doc_end_ln,
        )
        detections.append(
            IaCDetection(
                rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                target_kind="kubernetes",
                file=file_path,
                line=ln,
                resource=resource_id,
                detail="Pod `securityContext` sets `runAsUser: 0` (root UID)",
                related_lines=(ln,),
            )
        )

    search_cursor = doc_start_ln
    for c_name, container in all_containers:
        c_res = f"{resource_id}:{c_name}"
        name_ln = _find_line_matching(
            lines,
            re.compile(rf"\bname\s*:\s*['\"]?{re.escape(c_name)}['\"]?"),
            start_line=search_cursor,
            end_line=doc_end_ln,
        )
        search_cursor = max(search_cursor, name_ln)
        sec_ctx = container.get("securityContext")
        if not isinstance(sec_ctx, dict):
            continue

        if sec_ctx.get("privileged") is True:
            ln = _find_line_matching(
                lines,
                re.compile(r"^\s*privileged\s*:\s*true\b", re.IGNORECASE),
                start_line=name_ln,
                end_line=doc_end_ln,
            )
            detections.append(
                IaCDetection(
                    rule=RULE_K8S_PRIVILEGED_OR_HOST_NS,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource=c_res,
                    detail=f"Container `{c_name}` runs with `privileged: true`",
                    related_lines=(name_ln, ln),
                )
            )

        if sec_ctx.get("allowPrivilegeEscalation") is True:
            ln = _find_line_matching(
                lines,
                re.compile(r"^\s*allowPrivilegeEscalation\s*:\s*true\b", re.IGNORECASE),
                start_line=name_ln,
                end_line=doc_end_ln,
            )
            detections.append(
                IaCDetection(
                    rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource=c_res,
                    detail=f"Container `{c_name}` permits privilege escalation (`allowPrivilegeEscalation: true`)",
                    related_lines=(name_ln, ln),
                )
            )

        if sec_ctx.get("runAsUser") == 0:
            ln = _find_line_matching(
                lines,
                re.compile(r"^\s*runAsUser\s*:\s*0\b"),
                start_line=name_ln,
                end_line=doc_end_ln,
            )
            detections.append(
                IaCDetection(
                    rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource=c_res,
                    detail=f"Container `{c_name}` explicitly runs as root (`runAsUser: 0`)",
                    related_lines=(name_ln, ln),
                )
            )

        if sec_ctx.get("runAsNonRoot") is False:
            ln = _find_line_matching(
                lines,
                re.compile(r"^\s*runAsNonRoot\s*:\s*false\b", re.IGNORECASE),
                start_line=name_ln,
                end_line=doc_end_ln,
            )
            detections.append(
                IaCDetection(
                    rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource=c_res,
                    detail=f"Container `{c_name}` disables non-root enforcement (`runAsNonRoot: false`)",
                    related_lines=(name_ln, ln),
                )
            )

        caps = sec_ctx.get("capabilities")
        added_caps = caps.get("add") if isinstance(caps, dict) else None
        if isinstance(added_caps, list):
            for cap_raw in added_caps:
                cap_str = str(cap_raw).strip().upper()
                normalized_cap = cap_str[4:] if cap_str.startswith("CAP_") else cap_str
                if normalized_cap in _DANGEROUS_LINUX_CAPABILITIES:
                    ln = _find_line_matching(
                        lines,
                        re.compile(rf"\b{re.escape(str(cap_raw).strip())}\b"),
                        start_line=name_ln,
                        end_line=doc_end_ln,
                    )
                    detections.append(
                        IaCDetection(
                            rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                            target_kind="kubernetes",
                            file=file_path,
                            line=ln,
                            resource=c_res,
                            detail=f"Container `{c_name}` adds high-risk Linux capability `{cap_raw}`",
                            related_lines=(name_ln, ln),
                        )
                    )

    return detections


def _extract_k8s_pod_spec(kind: str, obj: Mapping[str, Any]) -> Mapping[str, Any] | None:
    spec = obj.get("spec")
    if not isinstance(spec, dict):
        return None
    if kind == "Pod":
        return spec
    if kind == "CronJob":
        job_tmpl = spec.get("jobTemplate")
        job_spec = job_tmpl.get("spec") if isinstance(job_tmpl, dict) else None
        pod_tmpl = job_spec.get("template") if isinstance(job_spec, dict) else None
        inner = pod_tmpl.get("spec") if isinstance(pod_tmpl, dict) else None
        return inner if isinstance(inner, dict) else None
    tmpl = spec.get("template")
    inner = tmpl.get("spec") if isinstance(tmpl, dict) else None
    return inner if isinstance(inner, dict) else None


# ---------------------------------------------------------------------------
# 4. Terraform HCL & JSON Scanner (IAC009, IAC010)
# ---------------------------------------------------------------------------

_SENSITIVE_ADMIN_DB_PORTS: frozenset[int] = frozenset(
    {22, 23, 1433, 1521, 2375, 2376, 3306, 3389, 5432, 5984, 6379, 6443, 9200, 9300, 11211, 27017}
)
_WORLD_CIDR_RE = re.compile(r'(?:"0\.0\.0\.0/0"|"::/0")')
_TF_PUBLIC_ACL_RE = re.compile(r'^\s*acl\s*=\s*"(?P<acl>public-read(?:-write)?)"')
_TF_PUBLIC_DB_RE = re.compile(r"^\s*publicly_accessible\s*=\s*true\b")
_TF_S3_BLOCK_DISABLED_RE = re.compile(
    r"^\s*(?P<attr>block_public_acls|block_public_policy|ignore_public_acls|restrict_public_buckets)\s*=\s*false\b"
)
_TF_ENCRYPTION_DISABLED_RE = re.compile(
    r"^\s*(?P<attr>encrypted|storage_encrypted|at_rest_encryption_enabled|transit_encryption_enabled|enable_https_traffic_only|kms_encryption_enabled)\s*=\s*false\b"
)
_TF_TLS_SKIP_RE = re.compile(
    r"^\s*(?P<attr>insecure_skip_verify|skip_ssl_validation|skip_tls_verify)\s*=\s*true\b"
)


@dataclass
class _HCLBlock:
    header: str
    start_line: int
    end_line: int
    lines: list[tuple[int, str]]
    children: list[_HCLBlock]
    is_map: bool = False


def _strip_hcl_comments_preserving_lines(lines: Sequence[str]) -> list[str]:
    """Strip ``#``, ``//``, and ``/* ... */`` comments outside double-quoted strings."""
    cleaned_lines: list[str] = []
    in_block_comment = False

    for raw in lines:
        out: list[str] = []
        in_string = False
        escaped = False
        idx = 0
        length = len(raw)

        while idx < length:
            ch = raw[idx]
            nxt = raw[idx + 1] if idx + 1 < length else ""

            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    idx += 2
                else:
                    idx += 1
                continue

            if in_string:
                out.append(ch)
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                idx += 1
                continue

            if ch == '"':
                in_string = True
                out.append(ch)
                idx += 1
                continue

            if ch == "#":
                break
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                idx += 2
                continue

            out.append(ch)
            idx += 1

        cleaned_lines.append("".join(out))
    return cleaned_lines


def _parse_hcl_blocks(cleaned_lines: Sequence[str]) -> list[_HCLBlock]:
    roots: list[_HCLBlock] = []
    stack: list[_HCLBlock] = []
    pending_header = ""
    pending_ln = 1
    in_ingress_list_depth = 0

    for ln, line in enumerate(cleaned_lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue

        in_str = False
        esc = False
        cursor = 0
        seg_start = 0
        while cursor < len(line):
            ch = line[cursor]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "[":
                before_bracket = line[seg_start:cursor].strip()
                if re.search(r"\bingress\s*=\s*$", before_bracket):
                    in_ingress_list_depth += 1
            elif ch == "]" and in_ingress_list_depth > 0:
                in_ingress_list_depth -= 1
            elif ch == "{":
                before = line[seg_start:cursor].strip()
                is_ingress_attr_obj = (
                    in_ingress_list_depth > 0
                    or re.search(r"\bingress\s*=\s*\[?\s*$", before) is not None
                )
                is_map_attr = (
                    not is_ingress_attr_obj
                    and "=" in before
                    and not before.startswith(("resource ", "data ", "module ", "provider "))
                )
                if is_map_attr:
                    map_blk = _HCLBlock(
                        header="",
                        start_line=ln,
                        end_line=ln,
                        lines=[(ln, line)],
                        children=[],
                        is_map=True,
                    )
                    stack.append(map_blk)
                else:
                    header_text = "ingress" if is_ingress_attr_obj else (before or pending_header)
                    header_ln = ln if (before or is_ingress_attr_obj) else pending_ln
                    new_blk = _HCLBlock(
                        header=header_text,
                        start_line=header_ln,
                        end_line=ln,
                        lines=[(ln, line)],
                        children=[],
                        is_map=False,
                    )
                    # Attach to nearest non-map ancestor (or roots)
                    parent_blk = next((b for b in reversed(stack) if not b.is_map), None)
                    if parent_blk is not None:
                        parent_blk.children.append(new_blk)
                    else:
                        roots.append(new_blk)
                    stack.append(new_blk)
                    pending_header = ""
                seg_start = cursor + 1
            elif ch == "}":
                if stack:
                    top = stack.pop()
                    top.end_line = ln
                    if not top.lines or top.lines[-1][0] != ln:
                        top.lines.append((ln, line))
                seg_start = cursor + 1
            cursor += 1

        if stack and not stack[-1].is_map:
            if not stack[-1].lines or stack[-1].lines[-1][0] != ln:
                stack[-1].lines.append((ln, line))
        elif not stack and stripped and not stripped.endswith(("}", "{")) and "=" not in stripped:
            pending_header = stripped
            pending_ln = ln

    return roots


def _scan_terraform(
    file_path: str,
    content: str,
    lines: Sequence[str],
) -> tuple[list[IaCDetection], bool]:
    if file_path.lower().endswith(".tf.json"):
        return _scan_terraform_json(file_path, content, lines)

    cleaned = _strip_hcl_comments_preserving_lines(lines)
    detections: list[IaCDetection] = []

    # 1. Line-level deterministic attribute checks across cleaned HCL lines
    for ln, line in enumerate(cleaned, start=1):
        m_acl = _TF_PUBLIC_ACL_RE.match(line)
        if m_acl is not None:
            detections.append(
                IaCDetection(
                    rule=RULE_TERRAFORM_PUBLIC_EXPOSURE,
                    target_kind="terraform",
                    file=file_path,
                    line=ln,
                    resource="s3.acl",
                    detail=f"Storage bucket configures public ACL `acl = \"{m_acl.group('acl')}\"`",
                    related_lines=(ln,),
                )
            )
        if _TF_PUBLIC_DB_RE.match(line) is not None:
            detections.append(
                IaCDetection(
                    rule=RULE_TERRAFORM_PUBLIC_EXPOSURE,
                    target_kind="terraform",
                    file=file_path,
                    line=ln,
                    resource="database.publicly_accessible",
                    detail="Database resource sets `publicly_accessible = true`, exposing the endpoint to public networks",
                    related_lines=(ln,),
                )
            )
        m_s3_blk = _TF_S3_BLOCK_DISABLED_RE.match(line)
        if m_s3_blk is not None:
            detections.append(
                IaCDetection(
                    rule=RULE_TERRAFORM_PUBLIC_EXPOSURE,
                    target_kind="terraform",
                    file=file_path,
                    line=ln,
                    resource="aws_s3_bucket_public_access_block",
                    detail=f"S3 public access protection disables `{m_s3_blk.group('attr')} = false`",
                    related_lines=(ln,),
                )
            )
        m_enc = _TF_ENCRYPTION_DISABLED_RE.match(line)
        if m_enc is not None:
            detections.append(
                IaCDetection(
                    rule=RULE_TERRAFORM_DISABLED_ENCRYPTION,
                    target_kind="terraform",
                    file=file_path,
                    line=ln,
                    resource=m_enc.group("attr"),
                    detail=f"Terraform resource explicitly disables encryption (`{m_enc.group('attr')} = false`)",
                    related_lines=(ln,),
                )
            )
        m_tls = _TF_TLS_SKIP_RE.match(line)
        if m_tls is not None:
            detections.append(
                IaCDetection(
                    rule=RULE_TERRAFORM_DISABLED_ENCRYPTION,
                    target_kind="terraform",
                    file=file_path,
                    line=ln,
                    resource=m_tls.group("attr"),
                    detail=f"Terraform configuration skips TLS verification (`{m_tls.group('attr')} = true`)",
                    related_lines=(ln,),
                )
            )

    # 2. Block-level ingress / firewall CIDR + port-range analysis
    blocks = _parse_hcl_blocks(cleaned)
    for root_blk in blocks:
        detections.extend(_inspect_hcl_ingress_blocks(file_path, root_blk, parent_resource=""))
    return detections, True


def _format_hcl_resource_label(header: str) -> str:
    m = re.match(r'^resource\s+"([^"]+)"\s+"([^"]+)"', header.strip())
    if m is not None:
        return f"{m.group(1)}.{m.group(2)}"
    return header.strip().split()[0] if header.strip() else "terraform"


def _inspect_hcl_ingress_blocks(
    file_path: str,
    block: _HCLBlock,
    *,
    parent_resource: str,
) -> list[IaCDetection]:
    detections: list[IaCDetection] = []
    header_clean = block.header.strip()
    res_label = (
        _format_hcl_resource_label(header_clean)
        if header_clean.startswith("resource ")
        else (parent_resource or _format_hcl_resource_label(header_clean))
    )

    lower_hdr = header_clean.lower()
    is_candidate_rule = (
        lower_hdr == "ingress"
        or lower_hdr.startswith("ingress ")
        or any(
            t in lower_hdr
            for t in (
                "aws_security_group_rule",
                "aws_vpc_security_group_ingress_rule",
                "google_compute_firewall",
                "azurerm_network_security_rule",
            )
        )
    )

    if is_candidate_rule:
        det = _evaluate_hcl_firewall_rule(file_path, block, res_label)
        if det is not None:
            detections.append(det)

    for child in block.children:
        detections.extend(_inspect_hcl_ingress_blocks(file_path, child, parent_resource=res_label))
    return detections


def _evaluate_hcl_firewall_rule(
    file_path: str,
    block: _HCLBlock,
    resource_label: str,
) -> IaCDetection | None:
    block_span = tuple(range(block.start_line, block.end_line + 1))
    body_text = "\n".join(text for _, text in block.lines)

    # Skip explicit egress / outbound / deny rules
    if re.search(r'(?i)\btype\s*=\s*"egress"', body_text):
        return None
    if re.search(r'(?i)\bdirection\s*=\s*"(?:egress|outbound)"', body_text):
        return None
    if re.search(r'(?i)\baccess\s*=\s*"deny"', body_text):
        return None

    cidr_line: int | None = None
    for ln, text in block.lines:
        if _WORLD_CIDR_RE.search(text) is not None or re.search(
            r'(?i)\bsource_address_prefix\s*=\s*"(?:\*|Internet)"', text
        ):
            cidr_line = ln
            break
    if cidr_line is None:
        return None

    # Determine exposed port range / wildcard protocol
    exposes_all_protocols = (
        re.search(r'(?i)\b(?:ip_)?protocol\s*=\s*"(?:-1|all|\*)"', body_text) is not None
    )
    from_m = re.search(r"\bfrom_port\s*=\s*(-?\d+)", body_text)
    to_m = re.search(r"\bto_port\s*=\s*(-?\d+)", body_text)
    exposed_sensitive_ports: list[int] = []

    if exposes_all_protocols:
        exposed_sensitive_ports = [22, 3389, 5432]
    elif from_m is not None and to_m is not None:
        low_p = int(from_m.group(1))
        high_p = int(to_m.group(1))
        if low_p == 0 and high_p == 0:
            exposed_sensitive_ports = [22, 3389]
        else:
            exposed_sensitive_ports = sorted(
                p for p in _SENSITIVE_ADMIN_DB_PORTS if low_p <= p <= high_p
            )
    else:
        # GCP `ports = ["22", "80-90"]` or Azure `destination_port_range = "*" | "22"`
        if re.search(r'\bdestination_port_range\s*=\s*"\*"', body_text):
            exposed_sensitive_ports = [22, 3389]
        for port_tok in re.findall(r'"(\d+(?:-\d+)?)"', body_text):
            if "-" in port_tok:
                p_start, p_end = [int(x) for x in port_tok.split("-", 1)]
                exposed_sensitive_ports.extend(
                    p for p in _SENSITIVE_ADMIN_DB_PORTS if p_start <= p <= p_end
                )
            else:
                val = int(port_tok)
                if val in _SENSITIVE_ADMIN_DB_PORTS:
                    exposed_sensitive_ports.append(val)

    if not exposes_all_protocols and not exposed_sensitive_ports:
        return None

    ports_desc = (
        "all protocols/ports (`-1`)"
        if exposes_all_protocols
        else "sensitive port(s) "
        + ", ".join(str(p) for p in sorted(set(exposed_sensitive_ports))[:5])
    )
    return IaCDetection(
        rule=RULE_TERRAFORM_PUBLIC_EXPOSURE,
        target_kind="terraform",
        file=file_path,
        line=cidr_line,
        resource=resource_label,
        detail=f"Ingress rule opens {ports_desc} to unrestricted internet CIDR (`0.0.0.0/0` or `::/0`)",
        related_lines=block_span,
    )


def _scan_terraform_json(
    file_path: str,
    content: str,
    lines: Sequence[str],
) -> tuple[list[IaCDetection], bool]:
    try:
        data = json.loads(content)
    except ValueError as exc:
        logger.warning("Skipping malformed Terraform JSON %s: %s", file_path, exc)
        return [], False
    if not isinstance(data, dict):
        return [], False

    detections: list[IaCDetection] = []
    providers = data.get("provider")
    if isinstance(providers, dict):
        for prov_name, prov_cfgs in providers.items():
            cfg_list = prov_cfgs if isinstance(prov_cfgs, list) else [prov_cfgs]
            for p_cfg in cfg_list:
                if not isinstance(p_cfg, dict):
                    continue
                for tls_attr in ("insecure_skip_verify", "skip_ssl_validation", "skip_tls_verify"):
                    if p_cfg.get(tls_attr) is True:
                        ln = _find_line_matching(lines, re.compile(rf'"{tls_attr}"\s*:\s*true\b'))
                        detections.append(
                            IaCDetection(
                                rule=RULE_TERRAFORM_DISABLED_ENCRYPTION,
                                target_kind="terraform",
                                file=file_path,
                                line=ln,
                                resource=f"provider.{prov_name}",
                                detail=f"Terraform JSON provider skips TLS verification (`{tls_attr}: true`)",
                                related_lines=(ln,),
                            )
                        )

    resources = data.get("resource")
    if not isinstance(resources, dict):
        return detections, True

    for res_type, instances in resources.items():
        if not isinstance(instances, dict):
            continue
        for res_name, cfg in instances.items():
            if not isinstance(cfg, dict):
                continue
            res_id = f"{res_type}.{res_name}"
            res_ln = _find_line_matching(lines, re.compile(rf'"{re.escape(str(res_name))}"\s*:'))
            if cfg.get("publicly_accessible") is True:
                ln = _find_line_matching(
                    lines, re.compile(r'"publicly_accessible"\s*:\s*true\b'), start_line=res_ln
                )
                detections.append(
                    IaCDetection(
                        rule=RULE_TERRAFORM_PUBLIC_EXPOSURE,
                        target_kind="terraform",
                        file=file_path,
                        line=ln,
                        resource=res_id,
                        detail="Database resource sets `publicly_accessible: true`",
                        related_lines=(res_ln, ln),
                    )
                )
            acl_val = cfg.get("acl")
            if isinstance(acl_val, str) and acl_val in {"public-read", "public-read-write"}:
                ln = _find_line_matching(
                    lines, re.compile(rf'"acl"\s*:\s*"{re.escape(acl_val)}"'), start_line=res_ln
                )
                detections.append(
                    IaCDetection(
                        rule=RULE_TERRAFORM_PUBLIC_EXPOSURE,
                        target_kind="terraform",
                        file=file_path,
                        line=ln,
                        resource=res_id,
                        detail=f'Storage bucket configures public ACL `acl: "{acl_val}"`',
                        related_lines=(res_ln, ln),
                    )
                )
            for s3_attr in (
                "block_public_acls",
                "block_public_policy",
                "ignore_public_acls",
                "restrict_public_buckets",
            ):
                if cfg.get(s3_attr) is False:
                    ln = _find_line_matching(
                        lines, re.compile(rf'"{s3_attr}"\s*:\s*false\b'), start_line=res_ln
                    )
                    detections.append(
                        IaCDetection(
                            rule=RULE_TERRAFORM_PUBLIC_EXPOSURE,
                            target_kind="terraform",
                            file=file_path,
                            line=ln,
                            resource=res_id,
                            detail=f"S3 public access protection disables `{s3_attr}: false`",
                            related_lines=(res_ln, ln),
                        )
                    )
            for enc_field in (
                "encrypted",
                "storage_encrypted",
                "at_rest_encryption_enabled",
                "transit_encryption_enabled",
                "enable_https_traffic_only",
                "kms_encryption_enabled",
            ):
                if cfg.get(enc_field) is False:
                    ln = _find_line_matching(
                        lines, re.compile(rf'"{enc_field}"\s*:\s*false\b'), start_line=res_ln
                    )
                    detections.append(
                        IaCDetection(
                            rule=RULE_TERRAFORM_DISABLED_ENCRYPTION,
                            target_kind="terraform",
                            file=file_path,
                            line=ln,
                            resource=res_id,
                            detail=f"Terraform JSON resource disables `{enc_field}: false`",
                            related_lines=(res_ln, ln),
                        )
                    )
            for tls_attr in ("insecure_skip_verify", "skip_ssl_validation", "skip_tls_verify"):
                if cfg.get(tls_attr) is True:
                    ln = _find_line_matching(
                        lines, re.compile(rf'"{tls_attr}"\s*:\s*true\b'), start_line=res_ln
                    )
                    detections.append(
                        IaCDetection(
                            rule=RULE_TERRAFORM_DISABLED_ENCRYPTION,
                            target_kind="terraform",
                            file=file_path,
                            line=ln,
                            resource=res_id,
                            detail=f"Terraform JSON resource skips TLS verification (`{tls_attr}: true`)",
                            related_lines=(res_ln, ln),
                        )
                    )

            # Inspect inline `ingress` list/dict or standalone ingress security group rule resources
            ingress_rules: list[Mapping[str, Any]] = []
            raw_ing = cfg.get("ingress")
            if isinstance(raw_ing, dict):
                ingress_rules.append(raw_ing)
            elif isinstance(raw_ing, list):
                ingress_rules.extend(it for it in raw_ing if isinstance(it, dict))
            elif (
                res_type
                in {
                    "aws_security_group_rule",
                    "aws_vpc_security_group_ingress_rule",
                }
                and str(cfg.get("type", "ingress")).lower() != "egress"
            ):
                ingress_rules.append(cfg)

            for ing in ingress_rules:
                cidrs: list[str] = []
                for c_key in ("cidr_blocks", "ipv6_cidr_blocks"):
                    c_val = ing.get(c_key)
                    if isinstance(c_val, list):
                        cidrs.extend(str(x) for x in c_val)
                for single_key in ("cidr_ipv4", "cidr_ipv6"):
                    s_val = ing.get(single_key)
                    if isinstance(s_val, str):
                        cidrs.append(s_val)
                if not ({"0.0.0.0/0", "::/0"} & set(cidrs)):
                    continue
                proto = str(ing.get("protocol", ing.get("ip_protocol", "tcp"))).lower()
                from_p = ing.get("from_port")
                to_p = ing.get("to_port")
                all_proto = proto in {"-1", "all", "*"}
                exposed_ports: list[int] = []
                if all_proto:
                    exposed_ports = [22, 3389, 5432]
                elif isinstance(from_p, int) and isinstance(to_p, int):
                    if from_p == 0 and to_p == 0:
                        exposed_ports = [22, 3389]
                    else:
                        exposed_ports = sorted(
                            p for p in _SENSITIVE_ADMIN_DB_PORTS if from_p <= p <= to_p
                        )
                if all_proto or exposed_ports:
                    ln = _find_line_matching(
                        lines, re.compile(r'"(?:0\.0\.0\.0/0|::/0)"'), start_line=res_ln
                    )
                    ports_desc = (
                        "all protocols/ports (`-1`)"
                        if all_proto
                        else "sensitive port(s) " + ", ".join(str(p) for p in exposed_ports[:5])
                    )
                    detections.append(
                        IaCDetection(
                            rule=RULE_TERRAFORM_PUBLIC_EXPOSURE,
                            target_kind="terraform",
                            file=file_path,
                            line=ln,
                            resource=res_id,
                            detail=(
                                f"Ingress rule opens {ports_desc} to unrestricted internet CIDR "
                                "(`0.0.0.0/0` or `::/0`)"
                            ),
                            related_lines=(res_ln, ln),
                        )
                    )
    return detections, True


# ---------------------------------------------------------------------------
# Diff-only partial hunk scanner (when ParsedFile.source_text is unavailable)
# ---------------------------------------------------------------------------


def _contiguous_hunk_runs(
    added_lines: Sequence[tuple[int, str]],
) -> list[list[tuple[int, str]]]:
    runs: list[list[tuple[int, str]]] = []
    for ln, text in added_lines:
        if runs and ln == runs[-1][-1][0] + 1:
            runs[-1].append((ln, text))
        else:
            runs.append([(ln, text)])
    return runs


def _scan_iac_added_diff_lines(
    file_path: str,
    added_lines: Sequence[tuple[int, str]],
    *,
    is_new_file: bool,
) -> list[IaCDetection]:
    joined_preview = "\n".join(text for _, text in added_lines)
    target_kind = classify_iac_path(file_path, joined_preview) or classify_iac_path(file_path, None)
    if target_kind is None:
        return []

    detections: list[IaCDetection] = []
    for run in _contiguous_hunk_runs(added_lines):
        run_texts = [text for _, text in run]
        run_body = "\n".join(run_texts)

        if target_kind == "dockerfile":
            raw_dets = _scan_dockerfile(
                file_path,
                run_body,
                run_texts,
                evaluate_final_stage_user=is_new_file,
            )
            detections.extend(_remap_run_detections(raw_dets, run, run_texts))
            continue

        if target_kind == "terraform":
            raw_dets, tf_ok = _scan_terraform(file_path, run_body, run_texts)
            if tf_ok:
                detections.extend(_remap_run_detections(raw_dets, run, run_texts))
            continue

        if target_kind == "github_actions":
            raw_dets, gha_ok = _scan_github_actions_workflow(file_path, run_body, run_texts)
            if gha_ok and raw_dets:
                detections.extend(_remap_run_detections(raw_dets, run, run_texts))
            else:
                detections.extend(_scan_actions_diff_fragment(file_path, run))
            continue

        if target_kind == "kubernetes":
            raw_dets, k8s_ok = _scan_kubernetes_yaml(file_path, run_body, run_texts)
            if k8s_ok and raw_dets:
                detections.extend(_remap_run_detections(raw_dets, run, run_texts))
            else:
                detections.extend(_scan_k8s_diff_fragment(file_path, run))

    return detections


def _remap_run_detections(
    detections: Sequence[IaCDetection],
    run: Sequence[tuple[int, str]],
    run_texts: Sequence[str],
) -> list[IaCDetection]:
    remapped: list[IaCDetection] = []
    for det in detections:
        if _is_allowlisted_line(run_texts, det.line):
            continue
        idx = min(max(det.line - 1, 0), len(run) - 1)
        real_ln = run[idx][0]
        real_rel = tuple(run[min(max(r_ln - 1, 0), len(run) - 1)][0] for r_ln in det.related_lines)
        remapped.append(replace(det, line=real_ln, related_lines=real_rel))
    return remapped


def _scan_actions_diff_fragment(
    file_path: str,
    run: Sequence[tuple[int, str]],
) -> list[IaCDetection]:
    run_texts = [t for _, t in run]
    out: list[IaCDetection] = _remap_run_detections(
        _scan_actions_run_blocks_in_lines(file_path, run_texts),
        run,
        run_texts,
    )
    for idx, (ln, text) in enumerate(run):
        if _is_allowlisted_line(run_texts, idx + 1):
            continue
        if re.search(r"(?i)^\s*permissions\s*:\s*write-all\b", text):
            out.append(
                IaCDetection(
                    rule=RULE_ACTIONS_PERMISSIONS_OR_UNPINNED,
                    target_kind="github_actions",
                    file=file_path,
                    line=ln,
                    resource="permissions",
                    detail="Workflow or job grants `permissions: write-all`",
                    related_lines=(ln,),
                )
            )
        m_uses = re.search(r"\buses\s*:\s*['\"]?([^\s'\"#]+)['\"]?", text)
        if m_uses is not None and not m_uses.group(1).startswith(("./", "docker://")):
            mb = _USES_MUTABLE_BRANCH_RE.match(m_uses.group(1))
            if mb is not None:
                out.append(
                    IaCDetection(
                        rule=RULE_ACTIONS_PERMISSIONS_OR_UNPINNED,
                        target_kind="github_actions",
                        file=file_path,
                        line=ln,
                        resource="steps.uses",
                        detail=f"Action `{m_uses.group(1)}` is pinned to mutable ref `@{mb.group('ref')}`",
                        related_lines=(ln,),
                    )
                )
    return out


def _scan_k8s_diff_fragment(
    file_path: str,
    run: Sequence[tuple[int, str]],
) -> list[IaCDetection]:
    run_texts = [t for _, t in run]
    out: list[IaCDetection] = []
    for idx, (ln, text) in enumerate(run):
        if _is_allowlisted_line(run_texts, idx + 1):
            continue
        if re.search(r"(?i)^\s*(?:privileged|hostNetwork|hostPID|hostIPC)\s*:\s*true\b", text):
            out.append(
                IaCDetection(
                    rule=RULE_K8S_PRIVILEGED_OR_HOST_NS,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource="PodSpec",
                    detail=f"Kubernetes manifest enables `{text.strip()}`",
                    related_lines=(ln,),
                )
            )
        if (
            re.search(r"(?i)^\s*allowPrivilegeEscalation\s*:\s*true\b", text)
            or re.search(r"^\s*runAsUser\s*:\s*0\b", text)
            or re.search(r"(?i)^\s*runAsNonRoot\s*:\s*false\b", text)
        ):
            out.append(
                IaCDetection(
                    rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource="securityContext",
                    detail=f"Kubernetes securityContext sets `{text.strip()}`",
                    related_lines=(ln,),
                )
            )
    return out


def _deduplicate_iac_detections(detections: Iterable[IaCDetection]) -> list[IaCDetection]:
    seen: set[tuple[str, int, str, str]] = set()
    unique: list[IaCDetection] = []
    for det in detections:
        key = (det.file, det.line, det.rule.rule_id, det.detail)
        if key in seen:
            continue
        seen.add(key)
        unique.append(det)
    return unique


__all__ = [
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
]
