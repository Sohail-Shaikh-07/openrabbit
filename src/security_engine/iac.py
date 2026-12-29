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
from collections.abc import Iterable, Sequence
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


@dataclass
class _YamlNode:
    """Line-preserving safe YAML AST node."""

    value: Any
    start_line: int
    end_line: int
    entries: dict[Any, tuple[_YamlNode, _YamlNode]]
    items: list[_YamlNode]

    def entry(self, key: Any) -> tuple[_YamlNode, _YamlNode] | None:
        return self.entries.get(key)

    def val_node(self, key: Any) -> _YamlNode | None:
        pair = self.entries.get(key)
        return pair[1] if pair is not None else None


_MAX_YAML_COMPOSED_NODES = 100_000


def _compose_yaml_node(
    text: str,
    *,
    line_offset: int = 0,
    max_depth: int = 64,
    max_nodes: int = _MAX_YAML_COMPOSED_NODES,
) -> _YamlNode | None:
    """Compose ``text`` into a line-annotated tree.

    Raises :class:`yaml.YAMLError` for malformed input, excessive nesting
    (including parser ``RecursionError``), alias cycles, or node budgets.
    Alias targets are converted once and shared, so anchor fan-out cannot
    expand exponentially.
    """
    loader = yaml.SafeLoader(text)
    try:
        try:
            root = loader.get_single_node()
        except RecursionError as exc:
            raise yaml.YAMLError("YAML nesting depth exceeds parser recursion limit") from exc
        if root is None:
            return None
        active_ids: set[int] = set()
        converted: dict[int, _YamlNode] = {}
        node_budget = [max_nodes]

        def _convert(node: yaml.Node, depth: int) -> _YamlNode:
            if depth > max_depth:
                raise yaml.YAMLError("YAML nesting depth exceeds safety limit")
            node_id = id(node)
            cached = converted.get(node_id)
            if cached is not None:
                return cached
            if node_id in active_ids:
                raise yaml.YAMLError("Cyclic YAML alias detected")
            node_budget[0] -= 1
            if node_budget[0] < 0:
                raise yaml.YAMLError("YAML document exceeds node budget")
            result = _convert_uncached(node, depth)
            converted[node_id] = result
            return result

        def _convert_uncached(node: yaml.Node, depth: int) -> _YamlNode:
            node_id = id(node)

            start_ln = node.start_mark.line + 1 + line_offset
            raw_end = node.end_mark.line + (
                0 if node.end_mark.column == 0 and node.end_mark.line > node.start_mark.line else 1
            )
            end_ln = max(start_ln, raw_end + line_offset)

            if isinstance(node, yaml.MappingNode):
                active_ids.add(node_id)
                try:
                    loader.flatten_mapping(node)
                    val_dict: dict[Any, Any] = {}
                    entries: dict[Any, tuple[_YamlNode, _YamlNode]] = {}
                    for k_raw, v_raw in node.value:
                        k_node = _convert(k_raw, depth + 1)
                        v_node = _convert(v_raw, depth + 1)
                        try:
                            hash(k_node.value)
                        except TypeError as exc:
                            # Match yaml.safe_load: unhashable keys (e.g. Helm `{{ ... }}`) are invalid
                            raise yaml.YAMLError(
                                f"Unhashable YAML mapping key at line {k_node.start_line}"
                            ) from exc
                        val_dict[k_node.value] = v_node.value
                        entries[k_node.value] = (k_node, v_node)
                    return _YamlNode(
                        value=val_dict,
                        start_line=start_ln,
                        end_line=end_ln,
                        entries=entries,
                        items=[],
                    )
                finally:
                    active_ids.discard(node_id)

            if isinstance(node, yaml.SequenceNode):
                active_ids.add(node_id)
                try:
                    items = [_convert(child, depth + 1) for child in node.value]
                    return _YamlNode(
                        value=[it.value for it in items],
                        start_line=start_ln,
                        end_line=end_ln,
                        entries={},
                        items=items,
                    )
                finally:
                    active_ids.discard(node_id)

            if isinstance(node, yaml.ScalarNode):
                scalar_val = loader.construct_object(node, deep=False)
                return _YamlNode(
                    value=scalar_val,
                    start_line=start_ln,
                    end_line=end_ln,
                    entries={},
                    items=[],
                )

            return _YamlNode(
                value=None,
                start_line=start_ln,
                end_line=end_ln,
                entries={},
                items=[],
            )

        try:
            return _convert(root, 0)
        except RecursionError as exc:
            raise yaml.YAMLError("YAML nesting depth exceeds recursion limit") from exc
    finally:
        loader.dispose()  # type: ignore[no-untyped-call]


def _resolve_pr_target_trigger(root_node: _YamlNode) -> tuple[bool, int]:
    # Note: PyYAML (YAML 1.1) parses unquoted `on:` as boolean `True`.
    on_entry = root_node.entry("on") or root_node.entry(True)
    if on_entry is None:
        return False, 1
    on_key, on_val = on_entry
    if isinstance(on_val.value, str) and on_val.value.strip() == "pull_request_target":
        return True, on_val.start_line
    if isinstance(on_val.value, list):
        for item_node in on_val.items:
            if str(item_node.value).strip() == "pull_request_target":
                return True, item_node.start_line
    if isinstance(on_val.value, dict):
        prt_entry = on_val.entry("pull_request_target")
        if prt_entry is not None:
            return True, prt_entry[0].start_line
    return False, on_key.start_line


def _scan_github_actions_workflow(
    file_path: str,
    content: str,
    lines: Sequence[str],
) -> tuple[list[IaCDetection], bool]:
    try:
        root_node = _compose_yaml_node(content)
    except yaml.YAMLError as exc:
        logger.warning("Skipping malformed GitHub Actions YAML %s: %s", file_path, exc)
        return [], False
    if root_node is None or not isinstance(root_node.value, dict):
        return [], False

    detections: list[IaCDetection] = []
    has_pr_target, pr_target_line = _resolve_pr_target_trigger(root_node)

    # Top-level permissions: write-all
    top_perm_entry = root_node.entry("permissions")
    if (
        top_perm_entry is not None
        and isinstance(top_perm_entry[1].value, str)
        and top_perm_entry[1].value.strip().lower() == "write-all"
    ):
        perm_ln = top_perm_entry[0].start_line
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

    jobs_node = root_node.val_node("jobs")
    runs_node = root_node.val_node("runs")
    scanned_structured_steps = False

    if jobs_node is not None and isinstance(jobs_node.value, dict):
        scanned_structured_steps = True
        for job_id, (job_key_node, job_node) in jobs_node.entries.items():
            if not isinstance(job_node.value, dict):
                continue
            job_start_ln = job_key_node.start_line
            job_perm_entry = job_node.entry("permissions")
            if (
                job_perm_entry is not None
                and isinstance(job_perm_entry[1].value, str)
                and job_perm_entry[1].value.strip().lower() == "write-all"
            ):
                perm_ln = job_perm_entry[0].start_line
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

            steps_node = job_node.val_node("steps")
            if steps_node is not None and isinstance(steps_node.value, list):
                detections.extend(
                    _scan_actions_step_nodes(
                        file_path=file_path,
                        lines=lines,
                        steps_node=steps_node,
                        resource_prefix=f"jobs.{job_id}.steps",
                        has_pr_target=has_pr_target,
                        pr_target_line=pr_target_line,
                    )
                )

    if runs_node is not None and isinstance(runs_node.value, dict):
        comp_steps = runs_node.val_node("steps")
        if comp_steps is not None and isinstance(comp_steps.value, list):
            scanned_structured_steps = True
            detections.extend(
                _scan_actions_step_nodes(
                    file_path=file_path,
                    lines=lines,
                    steps_node=comp_steps,
                    resource_prefix="runs.steps",
                    has_pr_target=has_pr_target,
                    pr_target_line=pr_target_line,
                )
            )

    if not scanned_structured_steps:
        detections.extend(_scan_actions_run_blocks_in_lines(file_path, lines))

    return detections, True


def _scan_actions_step_nodes(
    *,
    file_path: str,
    lines: Sequence[str],
    steps_node: _YamlNode,
    resource_prefix: str,
    has_pr_target: bool,
    pr_target_line: int,
) -> list[IaCDetection]:
    detections: list[IaCDetection] = []
    for step_idx, step_node in enumerate(steps_node.items):
        if not isinstance(step_node.value, dict):
            continue
        step_res = f"{resource_prefix}[{step_idx}]"
        uses_entry = step_node.entry("uses")
        if uses_entry is not None and isinstance(uses_entry[1].value, str):
            uses_key_node, uses_val_node = uses_entry
            uses_clean = uses_val_node.value.strip()
            step_ln = uses_key_node.start_line

            if not uses_clean.startswith(("./", "docker://")):
                m_branch = _USES_MUTABLE_BRANCH_RE.match(uses_clean)
                if m_branch is not None:
                    detections.append(
                        IaCDetection(
                            rule=RULE_ACTIONS_PERMISSIONS_OR_UNPINNED,
                            target_kind="github_actions",
                            file=file_path,
                            line=step_ln,
                            resource=step_res,
                            detail=(
                                f"Step references external action `{uses_clean}` via mutable "
                                f"branch/tag `@{m_branch.group('ref')}` instead of an immutable SHA or version tag"
                            ),
                            related_lines=(step_ln,),
                        )
                    )

            if has_pr_target and "actions/checkout" in uses_clean.lower():
                with_node = step_node.val_node("with")
                ref_entry = with_node.entry("ref") if with_node is not None else None
                ref_val = (
                    str(ref_entry[1].value or "")
                    if ref_entry is not None and ref_entry[1].value is not None
                    else ""
                )
                if ref_val and _UNTRUSTED_PR_CHECKOUT_REF_RE.search(ref_val) is not None:
                    ref_ln = ref_entry[0].start_line if ref_entry is not None else step_ln
                    detections.append(
                        IaCDetection(
                            rule=RULE_ACTIONS_PR_TARGET_CHECKOUT,
                            target_kind="github_actions",
                            file=file_path,
                            line=ref_ln,
                            resource=step_res,
                            detail=(
                                f"`pull_request_target` workflow checks out untrusted PR head "
                                f"`{ref_val.strip()}` with privileged base-repo context"
                            ),
                            related_lines=(pr_target_line, step_ln, ref_ln),
                        )
                    )

        run_entry = step_node.entry("run")
        if run_entry is not None and isinstance(run_entry[1].value, str):
            run_key_node, run_val_node = run_entry
            run_val = run_val_node.value
            run_start_ln = run_key_node.start_line
            run_end_ln = max(run_start_ln, run_val_node.end_line)

            if has_pr_target and _GH_PR_CHECKOUT_CMD_RE.search(run_val):
                gh_ln = _find_line_matching(
                    lines,
                    _GH_PR_CHECKOUT_CMD_RE,
                    start_line=run_start_ln,
                    end_line=run_end_ln,
                )
                detections.append(
                    IaCDetection(
                        rule=RULE_ACTIONS_PR_TARGET_CHECKOUT,
                        target_kind="github_actions",
                        file=file_path,
                        line=gh_ln,
                        resource=step_res,
                        detail=(
                            "`pull_request_target` workflow executes `gh pr checkout` on "
                            "untrusted pull request code"
                        ),
                        related_lines=(pr_target_line, run_start_ln, gh_ln),
                    )
                )

            # GitHub substitutes `${{ }}` before the shell runs, so shell comment lines are still injectable
            expr_cursor = run_start_ln
            for expr_m in _ACTIONS_EXPR_RE.finditer(run_val):
                untrusted = _UNTRUSTED_GH_CONTEXT_RE.search(expr_m.group("expr"))
                if untrusted is None:
                    continue
                token_re = re.compile(re.escape(untrusted.group(0)))
                expr_ln = _find_line_matching(
                    lines,
                    token_re,
                    start_line=expr_cursor,
                    end_line=run_end_ln,
                )
                if token_re.search(lines[expr_ln - 1]) is None:
                    expr_ln = _find_line_matching(
                        lines,
                        token_re,
                        start_line=run_start_ln,
                        end_line=run_end_ln,
                    )
                expr_cursor = min(run_end_ln, expr_ln + 1)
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
                        related_lines=(run_start_ln, expr_ln),
                    )
                )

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


_DOCKER_HEREDOC_RE = re.compile(
    r"<<(?P<strip>-?)\s*(?:'(?P<sq>[^']+)'|\"(?P<dq>[^\"]+)\"|(?P<bare>[A-Za-z_][A-Za-z0-9_-]*))"
)


def _extract_heredoc_delimiters(segment: str) -> list[tuple[bool, str]]:
    out: list[tuple[bool, str]] = []
    for match in _DOCKER_HEREDOC_RE.finditer(segment):
        delim = match.group("sq") or match.group("dq") or match.group("bare")
        if delim:
            out.append((match.group("strip") == "-", delim))
    return out


def _iter_dockerfile_instructions(
    lines: Sequence[str],
) -> list[tuple[int, tuple[int, ...], str, str]]:
    """Parse logical Dockerfile instructions across ``\\`` continuations and BuildKit heredocs."""
    instructions: list[tuple[int, tuple[int, ...], str, str]] = []
    acc_parts: list[str] = []
    acc_lines: list[int] = []
    pending_heredocs: list[tuple[bool, str]] = []
    heredoc_body: list[str] = []

    def _flush() -> None:
        nonlocal acc_parts, acc_lines, pending_heredocs, heredoc_body
        if not acc_parts:
            return
        header = " ".join(acc_parts).strip()
        parts = header.split(None, 1)
        if parts:
            rest = parts[1] if len(parts) > 1 else ""
            if heredoc_body:
                rest = f"{rest}\n" + "\n".join(heredoc_body) if rest else "\n".join(heredoc_body)
            instructions.append((acc_lines[0], tuple(acc_lines), parts[0].upper(), rest))
        acc_parts = []
        acc_lines = []
        pending_heredocs = []
        heredoc_body = []

    idx = 0
    total = len(lines)
    while idx < total:
        ln = idx + 1
        raw = lines[idx]

        if pending_heredocs and not acc_parts:
            idx += 1
            continue

        stripped = raw.strip()
        if not stripped:
            if acc_parts:
                _flush()
            idx += 1
            continue
        if stripped.startswith("#"):
            # BuildKit allows comments inside backslash-continued instructions without breaking continuation
            idx += 1
            continue
        if stripped.endswith("\\"):
            chunk = stripped[:-1].strip()
            acc_parts.append(chunk)
            acc_lines.append(ln)
            pending_heredocs.extend(_extract_heredoc_delimiters(chunk))
            idx += 1
            continue

        acc_parts.append(stripped)
        acc_lines.append(ln)
        pending_heredocs.extend(_extract_heredoc_delimiters(stripped))
        idx += 1

        # Consume any BuildKit heredoc bodies opened by this logical instruction
        while pending_heredocs and idx < total:
            strip_tabs, delim = pending_heredocs.pop(0)
            while idx < total:
                h_ln = idx + 1
                h_raw = lines[idx]
                acc_lines.append(h_ln)
                idx += 1
                candidate = (
                    h_raw.lstrip("\t").rstrip("\r\n") if strip_tabs else h_raw.rstrip("\r\n")
                )
                if candidate == delim or candidate.strip() == delim:
                    break
                heredoc_body.append(h_raw)

        _flush()

    if acc_parts:
        _flush()
    return instructions


def _is_root_user_spec(user_arg: str) -> bool:
    parts = user_arg.strip().split()
    if not parts:
        return False
    primary = parts[0].split(":", 1)[0].strip().lower()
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
                pipe_ln = next(
                    (
                        ln_i
                        for ln_i in span
                        if 1 <= ln_i <= len(lines)
                        and _DOCKER_PIPE_SHELL_RE.search(lines[ln_i - 1]) is not None
                    ),
                    start_ln,
                )
                detections.append(
                    IaCDetection(
                        rule=RULE_DOCKERFILE_UNSAFE_RUN,
                        target_kind="dockerfile",
                        file=file_path,
                        line=pipe_ln,
                        resource="RUN",
                        detail="Dockerfile `RUN` pipes a remote `curl`/`wget` download directly into a shell without integrity verification",
                        related_lines=span,
                    )
                )
            if _DOCKER_CHMOD_777_RE.search(rest) is not None:
                chmod_ln = next(
                    (
                        ln_i
                        for ln_i in span
                        if 1 <= ln_i <= len(lines)
                        and _DOCKER_CHMOD_777_RE.search(lines[ln_i - 1]) is not None
                    ),
                    start_ln,
                )
                detections.append(
                    IaCDetection(
                        rule=RULE_DOCKERFILE_UNSAFE_RUN,
                        target_kind="dockerfile",
                        file=file_path,
                        line=chmod_ln,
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
            if (
                first_kw == "FROM"
                and from_tokens
                and inherited_user is not None
                and _is_root_user_spec(inherited_user)
            ):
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


_DOCKER_VAR_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _tokenize_docker_declarations(rest: str) -> list[tuple[str, str | None]]:
    """Split ``ARG`` / ``ENV`` declarations into ``(raw_token, key_before_unquoted_eq)`` pairs."""
    tokens: list[tuple[str, str | None]] = []
    cur: list[str] = []
    key_before_eq: str | None = None
    saw_unquoted_eq = False
    in_single = False
    in_double = False
    escaped = False

    def _emit() -> None:
        nonlocal cur, key_before_eq, saw_unquoted_eq
        if cur or saw_unquoted_eq:
            tokens.append(("".join(cur), key_before_eq))
        cur = []
        key_before_eq = None
        saw_unquoted_eq = False

    for ch in rest:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            else:
                cur.append(ch)
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            else:
                cur.append(ch)
            continue

        if ch == "\\":
            escaped = True
        elif ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch.isspace():
            _emit()
        elif ch == "=" and not saw_unquoted_eq:
            key_before_eq = "".join(cur)
            saw_unquoted_eq = True
            cur.append(ch)
        else:
            cur.append(ch)

    _emit()
    return tokens


def _extract_docker_arg_env_names(keyword: str, rest: str) -> list[str]:
    cleaned = rest.strip()
    if not cleaned:
        return []
    tokens = _tokenize_docker_declarations(cleaned)
    if not tokens:
        return []

    if keyword == "ENV":
        first_raw, first_eq_key = tokens[0]
        if first_eq_key is None:
            # Legacy single-variable `ENV <key> <value>` form (value may itself contain `=`)
            return [first_raw] if _DOCKER_VAR_IDENT_RE.match(first_raw) else []
        return [
            eq_key
            for _, eq_key in tokens
            if eq_key is not None and _DOCKER_VAR_IDENT_RE.match(eq_key)
        ]

    # `ARG` supports `ARG VAR1` and BuildKit `ARG VAR1=default VAR2="a=b"`
    names: list[str] = []
    for raw_tok, eq_key in tokens:
        candidate = eq_key if eq_key is not None else raw_tok
        if _DOCKER_VAR_IDENT_RE.match(candidate):
            names.append(candidate)
    return names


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
    del lines
    detections: list[IaCDetection] = []
    parsed_any = False
    had_error = False
    for doc_start_ln, doc_text in _split_yaml_documents_with_start_lines(content):
        try:
            doc_node = _compose_yaml_node(doc_text, line_offset=doc_start_ln - 1)
        except yaml.YAMLError as exc:
            logger.warning("Skipping malformed Kubernetes YAML document in %s: %s", file_path, exc)
            had_error = True
            continue
        if doc_node is None or not isinstance(doc_node.value, dict):
            continue
        parsed_any = True
        detections.extend(_scan_k8s_object_node(file_path=file_path, obj_node=doc_node))
    return detections, (parsed_any and not had_error)


def _scan_k8s_object_node(
    *,
    file_path: str,
    obj_node: _YamlNode,
) -> list[IaCDetection]:
    obj = obj_node.value
    if not isinstance(obj, dict):
        return []
    api_version = obj.get("apiVersion")
    kind = obj.get("kind")
    if not isinstance(api_version, str) or not isinstance(kind, str):
        return []
    if kind not in _K8S_WORKLOAD_KINDS:
        return []

    if kind == "List":
        items_node = obj_node.val_node("items")
        if items_node is None or not isinstance(items_node.value, list):
            return []
        out: list[IaCDetection] = []
        for sub_node in items_node.items:
            if isinstance(sub_node.value, dict):
                out.extend(_scan_k8s_object_node(file_path=file_path, obj_node=sub_node))
        return out

    metadata = obj.get("metadata")
    workload_name = (
        str(metadata.get("name", "") or "unnamed") if isinstance(metadata, dict) else "unnamed"
    )
    resource_id = f"{kind}/{workload_name}"

    pod_spec_node = _extract_k8s_pod_spec_node(kind, obj_node)
    if pod_spec_node is None or not isinstance(pod_spec_node.value, dict):
        return []

    detections: list[IaCDetection] = []
    for host_flag in ("hostNetwork", "hostPID", "hostIPC"):
        flag_entry = pod_spec_node.entry(host_flag)
        if flag_entry is not None and flag_entry[1].value is True:
            ln = flag_entry[0].start_line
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

    volumes_node = pod_spec_node.val_node("volumes")
    if volumes_node is not None and isinstance(volumes_node.value, list):
        for vol_node in volumes_node.items:
            if not isinstance(vol_node.value, dict):
                continue
            hp_entry = vol_node.entry("hostPath")
            if hp_entry is None or not isinstance(hp_entry[1].value, dict):
                continue
            hp_key_node, hp_val_node = hp_entry
            path_entry = hp_val_node.entry("path")
            mount_path = (
                str(path_entry[1].value or "").strip()
                if path_entry is not None and path_entry[1].value is not None
                else ""
            )
            if not mount_path:
                continue
            normalized_mount = mount_path.rstrip("/") or "/"
            if any(
                normalized_mount == sens
                or (sens != "/" and normalized_mount.startswith(sens.rstrip("/") + "/"))
                for sens in _SENSITIVE_K8S_HOSTPATHS
            ):
                ln = path_entry[0].start_line if path_entry is not None else hp_key_node.start_line
                hp_ln = hp_key_node.start_line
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

    pod_sec_ctx_node = pod_spec_node.val_node("securityContext")
    pod_run_as_entry = (
        pod_sec_ctx_node.entry("runAsUser")
        if pod_sec_ctx_node is not None and isinstance(pod_sec_ctx_node.value, dict)
        else None
    )

    all_containers: list[tuple[str, _YamlNode]] = []
    for field_name in ("containers", "initContainers", "ephemeralContainers"):
        c_list_node = pod_spec_node.val_node(field_name)
        if c_list_node is not None and isinstance(c_list_node.value, list):
            for c_node in c_list_node.items:
                if isinstance(c_node.value, dict):
                    c_name = str(c_node.value.get("name", "") or field_name)
                    all_containers.append((c_name, c_node))

    if (
        pod_run_as_entry is not None
        and pod_run_as_entry[1].value == 0
        and not isinstance(pod_run_as_entry[1].value, bool)
        and (
            not all_containers
            or any(
                not isinstance(cn.value.get("securityContext"), dict)
                or cn.value["securityContext"].get("runAsUser", 0) == 0
                for _, cn in all_containers
            )
        )
    ):
        ln = pod_run_as_entry[0].start_line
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

    pod_non_root_entry = (
        pod_sec_ctx_node.entry("runAsNonRoot")
        if pod_sec_ctx_node is not None and isinstance(pod_sec_ctx_node.value, dict)
        else None
    )
    if (
        pod_non_root_entry is not None
        and pod_non_root_entry[1].value is False
        and (
            not all_containers
            or any(
                not isinstance(cn.value.get("securityContext"), dict)
                or "runAsNonRoot" not in cn.value["securityContext"]
                for _, cn in all_containers
            )
        )
    ):
        ln = pod_non_root_entry[0].start_line
        detections.append(
            IaCDetection(
                rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                target_kind="kubernetes",
                file=file_path,
                line=ln,
                resource=resource_id,
                detail="Pod `securityContext` disables non-root enforcement (`runAsNonRoot: false`)",
                related_lines=(ln,),
            )
        )

    for c_name, c_node in all_containers:
        c_res = f"{resource_id}:{c_name}"
        name_entry = c_node.entry("name")
        anchor_ln = name_entry[0].start_line if name_entry is not None else c_node.start_line
        sec_ctx_node = c_node.val_node("securityContext")
        if sec_ctx_node is None or not isinstance(sec_ctx_node.value, dict):
            continue

        priv_entry = sec_ctx_node.entry("privileged")
        if priv_entry is not None and priv_entry[1].value is True:
            ln = priv_entry[0].start_line
            detections.append(
                IaCDetection(
                    rule=RULE_K8S_PRIVILEGED_OR_HOST_NS,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource=c_res,
                    detail=f"Container `{c_name}` runs with `privileged: true`",
                    related_lines=(anchor_ln, ln),
                )
            )

        ape_entry = sec_ctx_node.entry("allowPrivilegeEscalation")
        if ape_entry is not None and ape_entry[1].value is True:
            ln = ape_entry[0].start_line
            detections.append(
                IaCDetection(
                    rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource=c_res,
                    detail=f"Container `{c_name}` permits privilege escalation (`allowPrivilegeEscalation: true`)",
                    related_lines=(anchor_ln, ln),
                )
            )

        rau_entry = sec_ctx_node.entry("runAsUser")
        if (
            rau_entry is not None
            and rau_entry[1].value == 0
            and not isinstance(rau_entry[1].value, bool)
        ):
            ln = rau_entry[0].start_line
            detections.append(
                IaCDetection(
                    rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource=c_res,
                    detail=f"Container `{c_name}` explicitly runs as root (`runAsUser: 0`)",
                    related_lines=(anchor_ln, ln),
                )
            )

        ranr_entry = sec_ctx_node.entry("runAsNonRoot")
        if ranr_entry is not None and ranr_entry[1].value is False:
            ln = ranr_entry[0].start_line
            detections.append(
                IaCDetection(
                    rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                    target_kind="kubernetes",
                    file=file_path,
                    line=ln,
                    resource=c_res,
                    detail=f"Container `{c_name}` disables non-root enforcement (`runAsNonRoot: false`)",
                    related_lines=(anchor_ln, ln),
                )
            )

        caps_node = sec_ctx_node.val_node("capabilities")
        added_node = caps_node.val_node("add") if caps_node is not None else None
        if added_node is not None and isinstance(added_node.value, list):
            for cap_item_node in added_node.items:
                cap_raw = cap_item_node.value
                cap_str = str(cap_raw).strip().upper()
                normalized_cap = cap_str[4:] if cap_str.startswith("CAP_") else cap_str
                if normalized_cap in _DANGEROUS_LINUX_CAPABILITIES:
                    ln = cap_item_node.start_line
                    detections.append(
                        IaCDetection(
                            rule=RULE_K8S_INSECURE_SECURITY_CONTEXT,
                            target_kind="kubernetes",
                            file=file_path,
                            line=ln,
                            resource=c_res,
                            detail=f"Container `{c_name}` adds high-risk Linux capability `{cap_raw}`",
                            related_lines=(anchor_ln, ln),
                        )
                    )

    return detections


def _extract_k8s_pod_spec_node(kind: str, obj_node: _YamlNode) -> _YamlNode | None:
    spec_node = obj_node.val_node("spec")
    if spec_node is None or not isinstance(spec_node.value, dict):
        return None
    if kind == "Pod":
        return spec_node
    if kind == "CronJob":
        job_tmpl = spec_node.val_node("jobTemplate")
        job_spec = job_tmpl.val_node("spec") if job_tmpl is not None else None
        pod_tmpl = job_spec.val_node("template") if job_spec is not None else None
        inner = pod_tmpl.val_node("spec") if pod_tmpl is not None else None
        return inner if (inner is not None and isinstance(inner.value, dict)) else None
    tmpl = spec_node.val_node("template")
    inner = tmpl.val_node("spec") if tmpl is not None else None
    return inner if (inner is not None and isinstance(inner.value, dict)) else None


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


_HCL_HEREDOC_OPEN_RE = re.compile(r"<<-?\s*(?P<ident>[A-Za-z_][A-Za-z0-9_-]*)\s*$")


def _strip_hcl_comments_preserving_lines(lines: Sequence[str]) -> list[str]:
    """Strip comments and heredoc bodies from HCL while preserving line numbering.

    ``#``, ``//``, and ``/* ... */`` comments outside double-quoted strings are
    removed. ``<<EOF`` / ``<<-EOF`` heredoc openers are replaced with an empty
    string literal and their bodies (plus terminator) are blanked, so text
    inside heredocs never feeds attribute checks or brace-depth parsing.
    """
    cleaned_lines: list[str] = []
    in_block_comment = False
    heredoc_ident: str | None = None

    for raw in lines:
        if heredoc_ident is not None:
            if raw.strip() == heredoc_ident:
                heredoc_ident = None
            cleaned_lines.append("")
            continue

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

        cleaned = "".join(out)
        heredoc_m = _HCL_HEREDOC_OPEN_RE.search(cleaned)
        if heredoc_m is not None and not in_block_comment:
            heredoc_ident = heredoc_m.group("ident")
            cleaned = cleaned[: heredoc_m.start()] + '""'
        cleaned_lines.append(cleaned)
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
                if in_ingress_list_depth > 0 or re.search(r"\bingress\s*=\s*$", before_bracket):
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


_HCL_SOURCE_CIDR_ATTR_RE = re.compile(
    r"(?i)\b(?:cidr_blocks|ipv6_cidr_blocks|cidr_ipv4|cidr_ipv6|source_ranges"
    r"|source_address_prefix(?:es)?)\s*=\s*"
)
_HCL_ANY_SOURCE_PREFIX_RE = re.compile(r'(?i)"(?:\*|Internet|Any)"')


def _find_world_source_cidr_line(block_lines: Sequence[tuple[int, str]]) -> int | None:
    """Return the line of a world-open CIDR inside a *source* CIDR attribute only.

    Free-text attributes such as ``description`` are ignored, and multi-line
    ``cidr_blocks = [ ... ]`` lists are followed until their closing bracket.
    """
    list_depth = 0
    for ln, text in block_lines:
        segments: list[str] = []
        if list_depth > 0:
            close_idx = text.find("]")
            segments.append(text if close_idx < 0 else text[:close_idx])
            if close_idx >= 0:
                list_depth = 0
        for attr_m in _HCL_SOURCE_CIDR_ATTR_RE.finditer(text):
            value_part = text[attr_m.end() :]
            if value_part.startswith("["):
                close_idx = value_part.find("]")
                if close_idx < 0:
                    segments.append(value_part)
                    list_depth = 1
                else:
                    segments.append(value_part[: close_idx + 1])
            else:
                str_m = re.match(r'"[^"]*"', value_part)
                if str_m is not None:
                    segments.append(str_m.group(0))
        for seg in segments:
            if _WORLD_CIDR_RE.search(seg) is not None or _HCL_ANY_SOURCE_PREFIX_RE.search(seg):
                return ln
    return None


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

    cidr_line = _find_world_source_cidr_line(block.lines)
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


@dataclass
class _JsonNode:
    """Line-preserving JSON AST node."""

    value: Any
    start_line: int
    end_line: int
    entries: dict[str, tuple[_JsonNode, _JsonNode]]
    items: list[_JsonNode]

    def entry(self, key: str) -> tuple[_JsonNode, _JsonNode] | None:
        return self.entries.get(key)

    def val_node(self, key: str) -> _JsonNode | None:
        pair = self.entries.get(key)
        return pair[1] if pair is not None else None


_JSON_NUMBER_RE = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?")


def _parse_json_with_lines(content: str, *, max_depth: int = 64) -> _JsonNode | None:
    """Parse JSON ``content`` into a line-annotated :class:`_JsonNode` tree."""
    # Validate syntax strictly via stdlib json.loads first
    json.loads(content)
    decoder = json.JSONDecoder()
    length = len(content)
    pos = 0
    line = 1

    def _advance_to(target: int) -> None:
        nonlocal pos, line
        if target > pos:
            line += content.count("\n", pos, target)
            pos = target

    def _skip_ws() -> None:
        nonlocal pos, line
        while pos < length and content[pos] in " \t\r\n":
            if content[pos] == "\n":
                line += 1
            pos += 1

    def _parse_value(depth: int) -> _JsonNode:
        if depth > max_depth:
            raise ValueError("JSON nesting depth exceeds safety limit")
        _skip_ws()
        start_ln = line
        ch = content[pos]

        if ch == "{":
            _advance_to(pos + 1)
            _skip_ws()
            val_dict: dict[str, Any] = {}
            entries: dict[str, tuple[_JsonNode, _JsonNode]] = {}
            if pos < length and content[pos] == "}":
                end_ln = line
                _advance_to(pos + 1)
                return _JsonNode(val_dict, start_ln, end_ln, entries, [])
            while True:
                k_node = _parse_value(depth + 1)
                _skip_ws()
                _advance_to(pos + 1)  # ':'
                v_node = _parse_value(depth + 1)
                key_str = str(k_node.value)
                val_dict[key_str] = v_node.value
                entries[key_str] = (k_node, v_node)
                _skip_ws()
                if content[pos] == "}":
                    end_ln = line
                    _advance_to(pos + 1)
                    break
                _advance_to(pos + 1)  # ','
            return _JsonNode(val_dict, start_ln, end_ln, entries, [])

        if ch == "[":
            _advance_to(pos + 1)
            _skip_ws()
            items: list[_JsonNode] = []
            if pos < length and content[pos] == "]":
                end_ln = line
                _advance_to(pos + 1)
                return _JsonNode([], start_ln, end_ln, {}, items)
            while True:
                items.append(_parse_value(depth + 1))
                _skip_ws()
                if content[pos] == "]":
                    end_ln = line
                    _advance_to(pos + 1)
                    break
                _advance_to(pos + 1)  # ','
            return _JsonNode([it.value for it in items], start_ln, end_ln, {}, items)

        if ch == '"':
            str_val, end_pos = decoder.raw_decode(content, pos)
            _advance_to(end_pos)
            return _JsonNode(str_val, start_ln, line, {}, [])

        if content.startswith("true", pos):
            _advance_to(pos + 4)
            return _JsonNode(True, start_ln, line, {}, [])
        if content.startswith("false", pos):
            _advance_to(pos + 5)
            return _JsonNode(False, start_ln, line, {}, [])
        if content.startswith("null", pos):
            _advance_to(pos + 4)
            return _JsonNode(None, start_ln, line, {}, [])

        num_m = _JSON_NUMBER_RE.match(content, pos)
        if num_m is None:
            raise ValueError(f"Unexpected JSON token at offset {pos}")
        raw_num = num_m.group(0)
        num_val: int | float = (
            float(raw_num) if ("." in raw_num or "e" in raw_num.lower()) else int(raw_num)
        )
        _advance_to(num_m.end())
        return _JsonNode(num_val, start_ln, line, {}, [])

    return _parse_value(0)


def _scan_terraform_json(
    file_path: str,
    content: str,
    lines: Sequence[str],
) -> tuple[list[IaCDetection], bool]:
    del lines
    try:
        root_node = _parse_json_with_lines(content)
    except ValueError as exc:
        logger.warning("Skipping malformed Terraform JSON %s: %s", file_path, exc)
        return [], False
    if root_node is None or not isinstance(root_node.value, dict):
        return [], False

    detections: list[IaCDetection] = []
    providers_node = root_node.val_node("provider")
    if providers_node is not None and isinstance(providers_node.value, dict):
        for prov_name, (prov_key_node, prov_cfgs_node) in providers_node.entries.items():
            cfg_nodes = (
                prov_cfgs_node.items if isinstance(prov_cfgs_node.value, list) else [prov_cfgs_node]
            )
            for p_node in cfg_nodes:
                if not isinstance(p_node.value, dict):
                    continue
                for tls_attr in ("insecure_skip_verify", "skip_ssl_validation", "skip_tls_verify"):
                    tls_entry = p_node.entry(tls_attr)
                    if tls_entry is not None and tls_entry[1].value is True:
                        ln = tls_entry[0].start_line
                        detections.append(
                            IaCDetection(
                                rule=RULE_TERRAFORM_DISABLED_ENCRYPTION,
                                target_kind="terraform",
                                file=file_path,
                                line=ln,
                                resource=f"provider.{prov_name}",
                                detail=f"Terraform JSON provider skips TLS verification (`{tls_attr}: true`)",
                                related_lines=(prov_key_node.start_line, ln),
                            )
                        )

    resources_node = root_node.val_node("resource")
    if resources_node is None or not isinstance(resources_node.value, dict):
        return detections, True

    for res_type, (_, instances_node) in resources_node.entries.items():
        if not isinstance(instances_node.value, dict):
            continue
        for res_name, (inst_key_node, cfg_node) in instances_node.entries.items():
            if not isinstance(cfg_node.value, dict):
                continue
            cfg = cfg_node.value
            res_id = f"{res_type}.{res_name}"
            res_ln = inst_key_node.start_line

            pub_entry = cfg_node.entry("publicly_accessible")
            if pub_entry is not None and pub_entry[1].value is True:
                ln = pub_entry[0].start_line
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

            acl_entry = cfg_node.entry("acl")
            if (
                acl_entry is not None
                and isinstance(acl_entry[1].value, str)
                and acl_entry[1].value in {"public-read", "public-read-write"}
            ):
                ln = acl_entry[0].start_line
                acl_val = acl_entry[1].value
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
                s3_entry = cfg_node.entry(s3_attr)
                if s3_entry is not None and s3_entry[1].value is False:
                    ln = s3_entry[0].start_line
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
                enc_entry = cfg_node.entry(enc_field)
                if enc_entry is not None and enc_entry[1].value is False:
                    ln = enc_entry[0].start_line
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
                tls_entry = cfg_node.entry(tls_attr)
                if tls_entry is not None and tls_entry[1].value is True:
                    ln = tls_entry[0].start_line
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
            ingress_nodes: list[_JsonNode] = []
            raw_ing_node = cfg_node.val_node("ingress")
            if raw_ing_node is not None and isinstance(raw_ing_node.value, dict):
                ingress_nodes.append(raw_ing_node)
            elif raw_ing_node is not None and isinstance(raw_ing_node.value, list):
                ingress_nodes.extend(it for it in raw_ing_node.items if isinstance(it.value, dict))
            elif (
                res_type
                in {
                    "aws_security_group_rule",
                    "aws_vpc_security_group_ingress_rule",
                }
                and str(cfg.get("type", "ingress")).lower() != "egress"
            ):
                ingress_nodes.append(cfg_node)

            for ing_node in ingress_nodes:
                ing = ing_node.value
                if not isinstance(ing, dict):
                    continue
                world_cidr_ln: int | None = None
                for c_key in ("cidr_blocks", "ipv6_cidr_blocks"):
                    c_node = ing_node.val_node(c_key)
                    if c_node is not None and isinstance(c_node.value, list):
                        for elem_node in c_node.items:
                            if str(elem_node.value) in {"0.0.0.0/0", "::/0"}:
                                world_cidr_ln = world_cidr_ln or elem_node.start_line
                for single_key in ("cidr_ipv4", "cidr_ipv6"):
                    s_entry = ing_node.entry(single_key)
                    if s_entry is not None and str(s_entry[1].value) in {"0.0.0.0/0", "::/0"}:
                        world_cidr_ln = world_cidr_ln or s_entry[0].start_line
                if world_cidr_ln is None:
                    continue

                proto = str(ing.get("protocol", ing.get("ip_protocol", "tcp"))).lower()
                from_p = ing.get("from_port")
                to_p = ing.get("to_port")
                all_proto = proto in {"-1", "all", "*"}
                exposed_ports: list[int] = []
                if all_proto:
                    exposed_ports = [22, 3389, 5432]
                elif (
                    isinstance(from_p, int)
                    and not isinstance(from_p, bool)
                    and isinstance(to_p, int)
                    and not isinstance(to_p, bool)
                ):
                    if from_p == 0 and to_p == 0:
                        exposed_ports = [22, 3389]
                    else:
                        exposed_ports = sorted(
                            p for p in _SENSITIVE_ADMIN_DB_PORTS if from_p <= p <= to_p
                        )
                if all_proto or exposed_ports:
                    ports_desc = (
                        "all protocols/ports (`-1`)"
                        if all_proto
                        else "sensitive port(s) " + ", ".join(str(p) for p in exposed_ports[:5])
                    )
                    ing_span = tuple(range(ing_node.start_line, ing_node.end_line + 1))
                    detections.append(
                        IaCDetection(
                            rule=RULE_TERRAFORM_PUBLIC_EXPOSURE,
                            target_kind="terraform",
                            file=file_path,
                            line=world_cidr_ln,
                            resource=res_id,
                            detail=(
                                f"Ingress rule opens {ports_desc} to unrestricted internet CIDR "
                                "(`0.0.0.0/0` or `::/0`)"
                            ),
                            related_lines=(res_ln, *ing_span),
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
