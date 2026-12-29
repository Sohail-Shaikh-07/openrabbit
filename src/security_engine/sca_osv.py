"""Software Composition Analysis (SCA), OSV.dev CVE Scanner, and SBOM Generator (OP-198).

Supports deterministic dependency extraction across 10 lockfile and manifest formats:
* Python: ``poetry.lock``, ``uv.lock``, ``requirements*.txt`` / ``constraints*.txt``
* JavaScript / TypeScript: ``package-lock.json`` (v1/v2/v3) / ``npm-shrinkwrap.json``,
  ``pnpm-lock.yaml`` (v5/v6/v9), ``yarn.lock`` (Classic v1 & Berry v2+)
* Go: ``go.sum``, ``go.mod`` (including ``replace`` directives)
* Rust: ``Cargo.lock``
* Java: ``pom.xml`` (with XXE / ``<!DOCTYPE`` / ``<!ENTITY`` rejection,
  ``<dependencyManagement>`` inheritance, and cycle-safe ``${property}`` resolution)

Provides:
* Offline-safe async :class:`OSVScanner` using ``POST /v1/querybatch`` +
  ``GET /v1/vulns/{id}`` hydration, FIRST.org CVSS v3.0/v3.1 vector scoring,
  and offline advisory catalog fallback.
* Deterministic **CycloneDX 1.5** JSON and **SPDX 2.3** JSON SBOM generation
  with spec-compliant Package URLs (PURLs).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
import tomllib
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import quote

import httpx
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

OSVEcosystem = Literal["PyPI", "npm", "Go", "crates.io", "Maven"]
ManifestFormat = Literal[
    "poetry.lock",
    "uv.lock",
    "requirements.txt",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "go.sum",
    "go.mod",
    "Cargo.lock",
    "pom.xml",
]

DEFAULT_OSV_BASE_URL = "https://api.osv.dev"
MAX_LOCKFILE_BYTES = 8 * 1024 * 1024
MAX_YAML_LOCKFILE_BYTES = 4 * 1024 * 1024
MAX_XML_POM_BYTES = 2 * 1024 * 1024
MAX_OSV_BATCH_SIZE = 500
DEFAULT_OSV_HYDRATE_CONCURRENCY = 8

_CWE_VULNERABLE_DEPENDENCY: tuple[str, ...] = ("CWE-1395", "CWE-1104")
_OWASP_VULNERABLE_COMPONENTS: tuple[str, ...] = ("A06:2021-Vulnerable and Outdated Components",)
_SOC2_VULNERABILITY_MGMT: tuple[str, ...] = ("CC7.1", "CC6.1")

RULE_SCA_HIGH_CRITICAL = SecurityRuleMetadata(
    rule_id="SCA001",
    slug="vulnerable-dependency-critical-high",
    title="High or Critical CVE in Third-Party Dependency",
    severity=Severity.critical,
    cwe_ids=_CWE_VULNERABLE_DEPENDENCY,
    owasp_categories=_OWASP_VULNERABLE_COMPONENTS,
    soc2_controls=_SOC2_VULNERABILITY_MGMT,
    remediation=(
        "Upgrade the affected package to a patched release and regenerate the repository lockfile."
    ),
)

RULE_SCA_MEDIUM_LOW = SecurityRuleMetadata(
    rule_id="SCA002",
    slug="vulnerable-dependency-medium-low",
    title="Known Vulnerability in Third-Party Dependency",
    severity=Severity.medium,
    cwe_ids=_CWE_VULNERABLE_DEPENDENCY,
    owasp_categories=_OWASP_VULNERABLE_COMPONENTS,
    soc2_controls=_SOC2_VULNERABILITY_MGMT,
    remediation=(
        "Plan an upgrade to a fixed dependency version and verify transitive lockfile resolution."
    ),
)

_PEP503_NORMALIZE_RE = re.compile(r"[-_.]+")
_REQ_INLINE_COMMENT_RE = re.compile(r"(?:^|\s)#.*$")
_REQ_HASH_OPT_RE = re.compile(r"--hash(?:=|\s+)\S+")
_REQ_PARSE_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)"
    r"(?:\s*\[[^\]]*\])?\s*(?P<spec>(?:===|==|~=|!=|<=|>=|<|>).*)?$"
)
_EXACT_PIN_RE = re.compile(r"^(?:===|==)\s*(?P<ver>[^\s,;]+)$")
_FORBIDDEN_XML_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_POM_PROP_RE = re.compile(r"\$\{([A-Za-z0-9_.-]+)\}")
_MAVEN_RANGE_CHARS = frozenset({"[", "]", "(", ")", ","})
_CVE_ID_RE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)
_CWE_TAG_RE = re.compile(r"^CWE-\d+$", re.IGNORECASE)
_SEMVER_PREFIX_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


class UnsafeManifestError(ValueError):
    """Raised when a manifest exceeds size limits or contains unsafe XML declarations."""


@dataclass(frozen=True)
class LockedDependency:
    """One resolved or declared third-party dependency extracted from a manifest."""

    name: str
    version: str
    ecosystem: OSVEcosystem
    source_file: str
    manifest_format: ManifestFormat
    line: int = 1
    pinned: bool = True
    is_local: bool = False
    raw_version: str = ""
    scope: str = "runtime"
    related_lines: tuple[int, ...] = ()

    def matching_diff_line(self, added_lines: set[int]) -> int | None:
        """Return the earliest touched diff line overlapping this dependency, if any."""
        if self.line in added_lines:
            return self.line
        overlaps = [ln for ln in self.related_lines if ln in added_lines]
        return min(overlaps) if overlaps else None

    @property
    def normalized_name(self) -> str:
        if self.ecosystem == "PyPI":
            return normalize_pypi_name(self.name)
        if self.ecosystem == "npm":
            return self.name.strip().lower()
        return self.name.strip()

    @property
    def osv_package_name(self) -> str:
        if self.ecosystem == "PyPI":
            return normalize_pypi_name(self.name)
        return self.name.strip()

    @property
    def osv_version(self) -> str:
        if not self.pinned or not self.version:
            return ""
        if self.ecosystem == "Go":
            return normalize_go_osv_version(self.version)
        return self.version.strip()

    @property
    def queryable_in_osv(self) -> bool:
        return self.pinned and (not self.is_local) and bool(self.osv_version)

    @property
    def purl(self) -> str:
        return build_purl(self)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "raw_version": self.raw_version or self.version,
            "ecosystem": self.ecosystem,
            "source_file": self.source_file,
            "manifest_format": self.manifest_format,
            "line": self.line,
            "pinned": self.pinned,
            "is_local": self.is_local,
            "scope": self.scope,
            "purl": self.purl,
        }


@dataclass(frozen=True)
class OSVAdvisory:
    """Normalized vulnerability advisory returned by OSV.dev or an offline catalog."""

    vuln_id: str
    aliases: tuple[str, ...]
    summary: str
    severity: Severity
    cvss_score: float | None = None
    fixed_versions: tuple[str, ...] = ()
    cwe_ids: tuple[str, ...] = ()
    references: tuple[str, ...] = ()

    @property
    def primary_cve(self) -> str:
        for alias in self.aliases:
            if _CVE_ID_RE.match(alias):
                return alias.upper()
        if _CVE_ID_RE.match(self.vuln_id):
            return self.vuln_id.upper()
        return self.vuln_id

    def as_dict(self) -> dict[str, Any]:
        return {
            "vuln_id": self.vuln_id,
            "primary_cve": self.primary_cve,
            "aliases": list(self.aliases),
            "summary": self.summary,
            "severity": self.severity.name,
            "cvss_score": self.cvss_score,
            "fixed_versions": list(self.fixed_versions),
            "cwe_ids": list(self.cwe_ids),
            "references": list(self.references),
        }


@dataclass(frozen=True)
class OfflineAdvisoryRule:
    """Offline vulnerability matching rule for air-gapped or unit-tested SCA checks."""

    ecosystem: OSVEcosystem
    package_name: str
    advisory: OSVAdvisory
    affected_versions: tuple[str, ...] = ()
    fixed_before: str = ""


@dataclass(frozen=True)
class DependencyVulnerability:
    """One vulnerable dependency matched against an :class:`OSVAdvisory`."""

    dependency: LockedDependency
    advisory: OSVAdvisory
    rule: SecurityRuleMetadata

    def to_finding(self) -> Finding:
        """Convert this SCA detection into a review :class:`~agents.models.Finding`."""
        dep = self.dependency
        adv = self.advisory
        cve_label = adv.primary_cve
        id_display = f"{cve_label} ({adv.vuln_id})" if cve_label != adv.vuln_id else adv.vuln_id
        cvss_text = f" (CVSS {adv.cvss_score:.1f})" if adv.cvss_score is not None else ""
        fixed_text = (
            f"Upgrade `{dep.name}` to `{adv.fixed_versions[0]}` or newer."
            if adv.fixed_versions
            else self.rule.remediation
        )
        merged_cwes = tuple(dict.fromkeys((*adv.cwe_ids, *self.rule.cwe_ids)))
        compliance = " | ".join(
            [
                ", ".join(merged_cwes),
                ", ".join(self.rule.owasp_categories),
                "SOC2 " + ", ".join(self.rule.soc2_controls),
            ]
        )
        summary_sentence = adv.summary.strip().rstrip(".") or "Known security vulnerability"
        reason = (
            f"`{dep.name}@{dep.raw_version or dep.version}` ({dep.ecosystem}) is affected by "
            f"{id_display}{cvss_text}: {summary_sentence}. Compliance: {compliance}."
        )
        return Finding(
            severity=adv.severity,
            category="security",
            file=dep.source_file,
            line=dep.line,
            confidence=0.98,
            title=f"Vulnerable dependency {dep.name}@{dep.version} ({cve_label}) [{self.rule.rule_id}]",
            reason=reason,
            suggestion=fixed_text,
            fix="",
        )

    def to_tool_diagnostic(self) -> ToolDiagnostic:
        """Convert this SCA detection into a Check Run :class:`~quality.models.ToolDiagnostic`."""
        dep = self.dependency
        adv = self.advisory
        fix_hint = f" -> upgrade to {adv.fixed_versions[0]}" if adv.fixed_versions else ""
        summary = adv.summary.strip() or "Known security vulnerability"
        return ToolDiagnostic(
            severity=adv.severity.name,
            message=(
                f"{dep.name}@{dep.version} ({dep.ecosystem}) affected by "
                f"{adv.primary_cve}: {summary}{fix_hint}"
            ),
            file=dep.source_file,
            line=dep.line,
            column=1,
            code=self.rule.rule_id,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule.rule_id,
            "dependency": self.dependency.as_dict(),
            "advisory": self.advisory.as_dict(),
        }


@dataclass(frozen=True)
class OSVScanReport:
    """Complete result of scanning a dependency inventory against OSV.dev / offline rules."""

    dependencies: tuple[LockedDependency, ...]
    vulnerabilities: tuple[DependencyVulnerability, ...]
    queried_packages_count: int
    online_query_attempted: bool
    online_query_succeeded: bool
    warning: str | None = None

    def to_findings(self) -> list[Finding]:
        return [item.to_finding() for item in self.vulnerabilities]

    def to_tool_run_result(self, *, duration_ms: float = 0.0) -> ToolRunResult:
        diagnostics = tuple(item.to_tool_diagnostic() for item in self.vulnerabilities)
        if self.vulnerabilities:
            status = ToolStatus.failed
            exit_code: int | None = 1
            summary = (
                f"Detected {len(self.vulnerabilities)} vulnerability advisory match(es) "
                f"across {len(self.dependencies)} dependency entries."
            )
        elif self.online_query_attempted and not self.online_query_succeeded:
            status = ToolStatus.unavailable
            exit_code = None
            summary = (
                f"Parsed {len(self.dependencies)} dependencies; online OSV lookup unavailable "
                f"({self.warning or 'offline'})."
            )
        else:
            status = ToolStatus.passed
            exit_code = 0
            summary = (
                f"No known vulnerabilities detected across {len(self.dependencies)} dependencies."
            )
        return ToolRunResult(
            tool="sca_osv",
            status=status,
            command=("openrabbit-sca-osv", "--scan"),
            exit_code=exit_code,
            duration_ms=duration_ms,
            summary=summary,
            diagnostics=diagnostics,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "dependencies_count": len(self.dependencies),
            "queried_packages_count": self.queried_packages_count,
            "vulnerabilities_count": len(self.vulnerabilities),
            "online_query_attempted": self.online_query_attempted,
            "online_query_succeeded": self.online_query_succeeded,
            "warning": self.warning,
            "vulnerabilities": [v.as_dict() for v in self.vulnerabilities],
        }


def normalize_pypi_name(name: str) -> str:
    """Normalize a Python distribution name according to PEP 503."""
    return _PEP503_NORMALIZE_RE.sub("-", name.strip()).lower()


def normalize_go_osv_version(version: str) -> str:
    """Normalize a Go module version for OSV ``SEMVER`` queries (no leading ``v``)."""
    cleaned = version.strip()
    if cleaned.endswith("/go.mod"):
        cleaned = cleaned[: -len("/go.mod")]
    if cleaned.endswith("+incompatible"):
        cleaned = cleaned[: -len("+incompatible")]
    if cleaned.startswith("v") and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]
    return cleaned


def build_purl(dep: LockedDependency) -> str:
    """Construct a spec-compliant Package URL (PURL) for ``dep``."""
    ver_str = (dep.raw_version or dep.version).strip()
    ver_suffix = f"@{quote(ver_str, safe='.-_+')}" if dep.pinned and ver_str else ""

    if dep.ecosystem == "PyPI":
        pkg = quote(normalize_pypi_name(dep.name), safe="-")
        return f"pkg:pypi/{pkg}{ver_suffix}"

    if dep.ecosystem == "npm":
        raw_name = dep.name.strip()
        if raw_name.startswith("@") and "/" in raw_name:
            scope, pkg_name = raw_name.split("/", 1)
            encoded_scope = "%40" + quote(scope[1:], safe=".-_")
            encoded_name = quote(pkg_name, safe=".-_")
            return f"pkg:npm/{encoded_scope}/{encoded_name}{ver_suffix}"
        return f"pkg:npm/{quote(raw_name, safe='.-_')}{ver_suffix}"

    if dep.ecosystem == "crates.io":
        return f"pkg:cargo/{quote(dep.name.strip(), safe='.-_')}{ver_suffix}"

    if dep.ecosystem == "Go":
        segments = [quote(seg, safe=".-_") for seg in dep.name.strip().split("/") if seg]
        go_ver = ver_str
        if dep.pinned and go_ver and not go_ver.startswith("v") and go_ver[0].isdigit():
            go_ver = f"v{go_ver}"
        go_suffix = f"@{quote(go_ver, safe='.-_+')}" if dep.pinned and go_ver else ""
        return f"pkg:golang/{'/'.join(segments)}{go_suffix}"

    if dep.ecosystem == "Maven":
        raw_maven = dep.name.strip()
        if ":" in raw_maven:
            group_id, artifact_id = raw_maven.split(":", 1)
            return (
                f"pkg:maven/{quote(group_id, safe='.-_')}/"
                f"{quote(artifact_id, safe='.-_')}{ver_suffix}"
            )
        return f"pkg:maven/{quote(raw_maven, safe='.-_')}{ver_suffix}"

    return f"pkg:generic/{quote(dep.name.strip(), safe='.-_')}{ver_suffix}"


def detect_manifest_format(file_path: str) -> ManifestFormat | None:
    """Identify the supported dependency manifest format from ``file_path``, if any."""
    normalized = normalize_repo_rel_path(file_path)
    if not normalized:
        return None
    posix = PurePosixPath(normalized)
    lower_name = posix.name.lower()
    lower_parts = tuple(part.lower() for part in posix.parts[:-1])

    if lower_name == "poetry.lock":
        return "poetry.lock"
    if lower_name == "uv.lock":
        return "uv.lock"
    if lower_name in {"package-lock.json", "npm-shrinkwrap.json"}:
        return "package-lock.json"
    if lower_name == "pnpm-lock.yaml":
        return "pnpm-lock.yaml"
    if lower_name == "yarn.lock":
        return "yarn.lock"
    if lower_name == "go.sum":
        return "go.sum"
    if lower_name == "go.mod":
        return "go.mod"
    if lower_name == "cargo.lock":
        return "Cargo.lock"
    if lower_name == "pom.xml":
        return "pom.xml"
    if lower_name.endswith(".txt") and (
        lower_name == "requirements.txt"
        or lower_name.startswith(("requirements-", "requirements_", "requirements."))
        or lower_name == "constraints.txt"
        or lower_name.startswith(("constraints-", "constraints_", "constraints."))
        or "requirements" in lower_parts
    ):
        return "requirements.txt"
    return None


def parse_dependency_manifest(
    file_path: str,
    content: str,
) -> list[LockedDependency]:
    """Parse ``content`` of a supported lockfile or manifest into :class:`LockedDependency` items."""
    normalized_path = normalize_repo_rel_path(file_path)
    manifest_format = detect_manifest_format(normalized_path)
    if manifest_format is None:
        return []

    encoded_size = len(content.encode("utf-8", errors="replace"))
    if encoded_size > MAX_LOCKFILE_BYTES:
        raise UnsafeManifestError(
            f"Manifest {normalized_path} exceeds maximum size ({encoded_size} > {MAX_LOCKFILE_BYTES} bytes)"
        )

    if manifest_format == "requirements.txt":
        return _parse_requirements_txt(normalized_path, content)
    if manifest_format == "poetry.lock":
        return _parse_poetry_lock(normalized_path, content)
    if manifest_format == "uv.lock":
        return _parse_uv_lock(normalized_path, content)
    if manifest_format == "package-lock.json":
        return _parse_package_lock_json(normalized_path, content)
    if manifest_format == "pnpm-lock.yaml":
        return _parse_pnpm_lock_yaml(normalized_path, content)
    if manifest_format == "yarn.lock":
        return _parse_yarn_lock(normalized_path, content)
    if manifest_format == "go.sum":
        return _parse_go_sum(normalized_path, content)
    if manifest_format == "go.mod":
        return _parse_go_mod(normalized_path, content)
    if manifest_format == "Cargo.lock":
        return _parse_cargo_lock(normalized_path, content)
    if manifest_format == "pom.xml":
        return _parse_pom_xml(normalized_path, content)
    return []


def scan_workspace_manifests(workspace: Path) -> list[LockedDependency]:
    """Discover and parse all supported dependency lockfiles in a local ``workspace``."""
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
    discovered: list[LockedDependency] = []
    root = workspace.resolve()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in excluded_dirs for part in rel_parts[:-1]):
            continue
        rel_posix = "/".join(rel_parts)
        if detect_manifest_format(rel_posix) is None:
            continue
        try:
            if path.stat().st_size > MAX_LOCKFILE_BYTES:
                logger.warning("Skipping oversized manifest %s", rel_posix)
                continue
            text = path.read_text(encoding="utf-8")
            discovered.extend(parse_dependency_manifest(rel_posix, text))
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError, ET.ParseError) as exc:
            logger.warning("Failed to parse dependency manifest %s: %s", rel_posix, exc)
    return discovered


def extract_pr_dependencies(pr_payload: object) -> list[LockedDependency]:
    """Extract added or modified dependencies from a :class:`~github_.pr.PullRequestPayload`.

    When ``ParsedFile.source_text`` is populated, parses the complete manifest and
    scopes results to lines touched by the PR diff (when line numbers are present).
    When only diff hunks are available, reconstructs dependency entries directly
    from added diff lines.
    """
    files = getattr(pr_payload, "files", None)
    if not isinstance(files, list):
        return []

    collected: list[LockedDependency] = []
    for file_obj in files:
        if bool(getattr(file_obj, "is_binary", False)):
            continue
        status = str(getattr(file_obj, "status", "") or "").lower()
        if status == "removed":
            continue
        file_path = normalize_repo_rel_path(extract_file_path(file_obj))
        manifest_format = detect_manifest_format(file_path)
        if manifest_format is None:
            continue

        added_lines = extract_added_lines(file_obj)
        if not added_lines:
            continue
        added_line_numbers = {line_num for line_num, _ in added_lines}

        source_text = getattr(file_obj, "source_text", None)
        if isinstance(source_text, str) and source_text.strip():
            parse_succeeded = True
            try:
                parsed_full = parse_dependency_manifest(file_path, source_text)
            except (ValueError, yaml.YAMLError, ET.ParseError) as exc:
                logger.warning("Manifest parse failed on %s: %s", file_path, exc)
                parsed_full = []
                parse_succeeded = False
            if parse_succeeded:
                if status == "added":
                    collected.extend(parsed_full)
                else:
                    for dep in parsed_full:
                        matched_ln = dep.matching_diff_line(added_line_numbers)
                        if matched_ln is not None:
                            collected.append(
                                dep if matched_ln == dep.line else replace(dep, line=matched_ln)
                            )
                continue

        collected.extend(
            _extract_dependencies_from_added_lines(file_path, manifest_format, added_lines)
        )

    return _deduplicate_dependencies(collected)


# ---------------------------------------------------------------------------
# Format-specific parsers
# ---------------------------------------------------------------------------


def _parse_requirements_txt(
    file_path: str,
    content: str,
    *,
    numbered_lines: Sequence[tuple[int, str]] | None = None,
) -> list[LockedDependency]:
    raw_lines = (
        list(numbered_lines)
        if numbered_lines is not None
        else list(enumerate(content.splitlines(), start=1))
    )

    logical_entries: list[tuple[int, tuple[int, ...], str]] = []
    acc_text = ""
    acc_start_line = 1
    acc_lines: list[int] = []
    for line_num, raw in raw_lines:
        no_comment = _REQ_INLINE_COMMENT_RE.sub("", raw).rstrip()
        if not acc_text:
            acc_start_line = line_num
            acc_lines = []
        if no_comment.endswith("\\"):
            acc_text += " " + no_comment[:-1].strip()
            acc_lines.append(line_num)
            continue
        full_entry = (
            (acc_text + " " + no_comment.strip()).strip() if acc_text else no_comment.strip()
        )
        if full_entry:
            acc_lines.append(line_num)
            logical_entries.append((acc_start_line, tuple(acc_lines), full_entry))
        acc_text = ""
        acc_lines = []
    if acc_text.strip():
        logical_entries.append((acc_start_line, tuple(acc_lines), acc_text.strip()))

    deps: list[LockedDependency] = []
    for line_num, entry_lines, entry in logical_entries:
        cleaned = _REQ_HASH_OPT_RE.sub("", entry).strip()
        if not cleaned or cleaned.startswith(
            ("-", "git+", "hg+", "svn+", "bzr+", "./", "../", "/")
        ):
            continue
        if "://" in cleaned and "@" not in cleaned.split("://", 1)[0]:
            continue
        if ";" in cleaned:
            cleaned = cleaned.split(";", 1)[0].strip()
        if " @" in cleaned or "\t@" in cleaned:
            # Direct PEP 440 URL reference (`pkg @ https://...`) has no registry version
            pkg_part = re.split(r"\s+@", cleaned, maxsplit=1)[0].strip()
            pkg_name = pkg_part.split("[", 1)[0].strip()
            if pkg_name:
                deps.append(
                    LockedDependency(
                        name=pkg_name,
                        version="",
                        raw_version="direct-url",
                        ecosystem="PyPI",
                        source_file=file_path,
                        manifest_format="requirements.txt",
                        line=line_num,
                        pinned=False,
                        related_lines=entry_lines,
                    )
                )
            continue

        match = _REQ_PARSE_RE.match(cleaned)
        if match is None:
            continue
        name = match.group("name")
        spec = (match.group("spec") or "").strip()
        exact = _EXACT_PIN_RE.match(spec) if spec else None
        if exact is not None and "*" not in exact.group("ver"):
            ver = exact.group("ver")
            deps.append(
                LockedDependency(
                    name=name,
                    version=ver,
                    raw_version=ver,
                    ecosystem="PyPI",
                    source_file=file_path,
                    manifest_format="requirements.txt",
                    line=line_num,
                    pinned=True,
                    related_lines=entry_lines,
                )
            )
        else:
            deps.append(
                LockedDependency(
                    name=name,
                    version="",
                    raw_version=spec,
                    ecosystem="PyPI",
                    source_file=file_path,
                    manifest_format="requirements.txt",
                    line=line_num,
                    pinned=False,
                    related_lines=entry_lines,
                )
            )
    return _deduplicate_dependencies(deps)


def _index_toml_package_lines(content: str) -> dict[tuple[str, str], tuple[int, tuple[int, ...]]]:
    """Map ``(name_lower, version)`` to ``(name_line, stanza_lines)`` for ``[[package]]`` stanzas."""
    index: dict[tuple[str, str], tuple[int, tuple[int, ...]]] = {}
    lines = content.splitlines()
    stanzas: list[tuple[int, int]] = []
    current_start: int | None = None
    for line_num, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("[[") and stripped.endswith("]]"):
            if current_start is not None:
                stanzas.append((current_start, line_num - 1))
            current_start = line_num if stripped == "[[package]]" else None
        elif (
            stripped.startswith("[")
            and stripped.endswith("]")
            and not stripped.startswith("[package.")
        ):
            if current_start is not None:
                stanzas.append((current_start, line_num - 1))
                current_start = None
    if current_start is not None:
        stanzas.append((current_start, len(lines)))

    name_re = re.compile(r'^\s*name\s*=\s*["\']([^"\']+)["\']')
    ver_re = re.compile(r'^\s*version\s*=\s*["\']([^"\']+)["\']')
    for start_ln, end_ln in stanzas:
        pkg_name: str | None = None
        pkg_ver: str | None = None
        name_ln = start_ln
        for ln in range(start_ln, end_ln + 1):
            raw_line = lines[ln - 1]
            if pkg_name is None:
                nm = name_re.match(raw_line)
                if nm is not None:
                    pkg_name = nm.group(1).strip().lower()
                    name_ln = ln
                    continue
            if pkg_ver is None:
                vm = ver_re.match(raw_line)
                if vm is not None:
                    pkg_ver = vm.group(1).strip()
        if pkg_name is not None:
            span = tuple(range(start_ln, end_ln + 1))
            index.setdefault((pkg_name, pkg_ver or ""), (name_ln, span))
    return index


def _parse_poetry_lock(file_path: str, content: str) -> list[LockedDependency]:
    data = tomllib.loads(content)
    packages = data.get("package")
    if not isinstance(packages, list):
        return []
    line_map = _index_toml_package_lines(content)
    deps: list[LockedDependency] = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        name = str(pkg.get("name", "") or "").strip()
        version = str(pkg.get("version", "") or "").strip()
        if not name or not version:
            continue
        source = pkg.get("source")
        is_local = isinstance(source, dict) and str(source.get("type", "")).lower() in {
            "directory",
            "file",
        }
        groups = pkg.get("groups")
        category = str(pkg.get("category", "") or "").lower()
        scope = "runtime"
        if category == "dev" or (
            isinstance(groups, list) and groups and all(str(g).lower() != "main" for g in groups)
        ):
            scope = "dev"
        line, stanza_lines = line_map.get((name.lower(), version), (1, ()))
        deps.append(
            LockedDependency(
                name=name,
                version=version,
                raw_version=version,
                ecosystem="PyPI",
                source_file=file_path,
                manifest_format="poetry.lock",
                line=line,
                pinned=True,
                is_local=is_local,
                scope=scope,
                related_lines=stanza_lines,
            )
        )
    return _deduplicate_dependencies(deps)


def _parse_uv_lock(file_path: str, content: str) -> list[LockedDependency]:
    data = tomllib.loads(content)
    packages = data.get("package")
    if not isinstance(packages, list):
        return []
    line_map = _index_toml_package_lines(content)
    deps: list[LockedDependency] = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        name = str(pkg.get("name", "") or "").strip()
        version = str(pkg.get("version", "") or "").strip()
        if not name:
            continue
        source = pkg.get("source")
        is_local = isinstance(source, dict) and any(
            key in source for key in ("virtual", "editable", "directory", "path")
        )
        if is_local and not version:
            continue
        line, stanza_lines = line_map.get((name.lower(), version), (1, ()))
        deps.append(
            LockedDependency(
                name=name,
                version=version,
                raw_version=version,
                ecosystem="PyPI",
                source_file=file_path,
                manifest_format="uv.lock",
                line=line,
                pinned=bool(version),
                is_local=is_local,
                related_lines=stanza_lines,
            )
        )
    return _deduplicate_dependencies(deps)


def _derive_npm_name_from_packages_key(pkg_key: str) -> str:
    normalized = pkg_key.replace("\\", "/").strip("/")
    marker = "node_modules/"
    idx = normalized.rfind(marker)
    if idx == -1:
        return ""
    return normalized[idx + len(marker) :].strip("/")


_JSON_CONTAINER_KEYS: frozenset[str] = frozenset(
    {"dependencies", "packages", "peerDependencies", "optionalDependencies", "devDependencies"}
)


def _is_json_container_node(key: str, parent_is_container: bool | None) -> bool:
    if parent_is_container is None:
        return key in {"packages", "dependencies"}
    if parent_is_container:
        return False
    return key in _JSON_CONTAINER_KEYS


def _index_json_lines(content: str) -> dict[str, tuple[int, tuple[int, ...]]]:
    index: dict[str, tuple[int, tuple[int, ...]]] = {}
    key_re = re.compile(r'^(?P<indent>\s*)"(?P<key>[^"]+)"\s*:\s*\{')
    lines = content.splitlines()
    active_keys: list[tuple[str, str, int, int, bool, list[int]]] = []

    def _attribute_line_to_innermost_package(ln: int) -> None:
        for _, _, _, _, is_container, own_lines in reversed(active_keys):
            if not is_container:
                own_lines.append(ln)
                return

    for line_num, line in enumerate(lines, start=1):
        stripped = line.strip()
        if active_keys:
            indent_len = len(line) - len(line.lstrip())
            closed_any = False
            while active_keys and stripped.startswith("}") and indent_len <= active_keys[-1][2]:
                bare_k, full_path, _, start_ln, is_container, own_lines = active_keys.pop()
                closed_any = True
                if not is_container:
                    own_lines.append(line_num)
                span = tuple(dict.fromkeys(own_lines)) or (start_ln,)
                index.setdefault(full_path, (start_ln, span))
                index.setdefault(bare_k, (start_ln, span))
            if closed_any and not key_re.match(line):
                continue

        m = key_re.match(line)
        if m is not None:
            key = m.group("key")
            indent_len = len(m.group("indent"))
            full_path = "/".join([*(item[0] for item in active_keys), key])
            parent_is_container = active_keys[-1][4] if active_keys else None
            is_container = _is_json_container_node(key, parent_is_container)
            if stripped.endswith("}") or stripped.endswith("},"):
                index.setdefault(full_path, (line_num, (line_num,)))
                index.setdefault(key, (line_num, (line_num,)))
            else:
                own_lines = [] if is_container else [line_num]
                active_keys.append((key, full_path, indent_len, line_num, is_container, own_lines))
                if is_container:
                    _attribute_line_to_innermost_package(line_num)
            continue

        if active_keys:
            _attribute_line_to_innermost_package(line_num)

    for bare_k, full_path, _, start_ln, _, own_lines in active_keys:
        span = tuple(dict.fromkeys(own_lines)) or (start_ln,)
        index.setdefault(full_path, (start_ln, span))
        index.setdefault(bare_k, (start_ln, span))
    return index


def _parse_package_lock_json(file_path: str, content: str) -> list[LockedDependency]:
    data = json.loads(content)
    if not isinstance(data, dict):
        return []
    line_map = _index_json_lines(content)
    deps: list[LockedDependency] = []

    packages = data.get("packages")
    if isinstance(packages, dict):
        for pkg_key, entry in packages.items():
            if pkg_key == "" or not isinstance(entry, dict):
                continue
            if bool(entry.get("link", False)):
                continue
            explicit_name = entry.get("name")
            name = (
                explicit_name.strip()
                if isinstance(explicit_name, str) and explicit_name.strip()
                else _derive_npm_name_from_packages_key(str(pkg_key))
            )
            if not name:
                continue
            version = str(entry.get("version", "") or "").strip()
            resolved = str(entry.get("resolved", "") or "").strip()
            is_local = version.startswith(("file:", "link:", "workspace:")) or resolved.startswith(
                "file:"
            )
            if not version:
                continue
            scope = "dev" if bool(entry.get("dev", False)) else "runtime"
            key_str = str(pkg_key)
            line, span = line_map.get(
                f"packages/{key_str}",
                line_map.get(key_str, line_map.get(name, (1, ()))),
            )
            deps.append(
                LockedDependency(
                    name=name,
                    version=version,
                    raw_version=version,
                    ecosystem="npm",
                    source_file=file_path,
                    manifest_format="package-lock.json",
                    line=line,
                    pinned=not is_local,
                    is_local=is_local,
                    scope=scope,
                    related_lines=span,
                )
            )
        return _deduplicate_dependencies(deps)

    # Fallback for npm lockfileVersion 1 recursive `dependencies` tree
    v1_deps = data.get("dependencies")
    if isinstance(v1_deps, dict):
        stack: list[tuple[str, str, dict[str, Any]]] = [
            (f"dependencies/{k}", str(k), v) for k, v in v1_deps.items() if isinstance(v, dict)
        ]
        while stack:
            json_path, name, entry = stack.pop()
            version = str(entry.get("version", "") or "").strip()
            is_local = version.startswith(("file:", "link:", "workspace:"))
            if version and not version.startswith(("git+", "http://", "https://")):
                line, span = line_map.get(json_path, line_map.get(name, (1, ())))
                deps.append(
                    LockedDependency(
                        name=name,
                        version=version,
                        raw_version=version,
                        ecosystem="npm",
                        source_file=file_path,
                        manifest_format="package-lock.json",
                        line=line,
                        pinned=not is_local,
                        is_local=is_local,
                        scope="dev" if bool(entry.get("dev", False)) else "runtime",
                        related_lines=span,
                    )
                )
            nested = entry.get("dependencies")
            if isinstance(nested, dict):
                for child_name, child_entry in nested.items():
                    if isinstance(child_entry, dict):
                        stack.append(
                            (
                                f"{json_path}/dependencies/{child_name}",
                                str(child_name),
                                child_entry,
                            )
                        )
    return _deduplicate_dependencies(deps)


def _split_pnpm_package_key(raw_key: str, *, _depth: int = 0) -> tuple[str, str] | None:
    if _depth > 3:
        return None
    key = raw_key.strip().lstrip("/")
    if not key or key.startswith(("link:", "file:", "workspace:", "portal:")):
        return None

    if key.startswith("@"):
        slash_idx = key.find("/")
        if slash_idx <= 1:
            return None
        rest_after_scope = key[slash_idx + 1 :]
        sep_match = re.search(r"[@/]", rest_after_scope)
        if sep_match is None:
            return None
        split_pos = slash_idx + 1 + sep_match.start()
        pkg_name = key[:split_pos]
        ver_part = key[split_pos + 1 :]
    else:
        sep_match = re.search(r"[@/]", key)
        if sep_match is None:
            return None
        pkg_name = key[: sep_match.start()]
        ver_part = key[sep_match.start() + 1 :]

    if ver_part.startswith("npm:"):
        aliased = _split_pnpm_package_key(ver_part[4:], _depth=_depth + 1)
        if aliased is not None:
            return aliased

    clean_ver = re.split(r"[(_]", ver_part, maxsplit=1)[0].strip()
    if not pkg_name or not clean_ver or clean_ver.startswith(("file:", "link:", "git+", "http")):
        return None
    return pkg_name, clean_ver


def _parse_pnpm_lock_yaml(file_path: str, content: str) -> list[LockedDependency]:
    encoded_len = len(content.encode("utf-8", errors="replace"))
    if encoded_len > MAX_YAML_LOCKFILE_BYTES:
        raise UnsafeManifestError(
            f"pnpm lockfile {file_path} exceeds maximum YAML size ({encoded_len} bytes)"
        )
    loaded = yaml.safe_load(content)
    if not isinstance(loaded, dict):
        return []

    line_index: dict[str, tuple[int, tuple[int, ...]]] = {}
    yaml_lines = content.splitlines()
    active_entry: tuple[str, int, int, int] | None = None
    for ln, raw_line in enumerate(yaml_lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip())
        if active_entry is not None and indent <= active_entry[1]:
            e_key, _, e_start, e_end = active_entry
            line_index.setdefault(e_key, (e_start, tuple(range(e_start, e_end + 1))))
            active_entry = None
        if raw_line.rstrip().endswith(":"):
            unquoted = stripped[:-1].strip().strip("\"'")
            if unquoted and indent > 0 and active_entry is None:
                active_entry = (unquoted, indent, ln, ln)
                continue
        if active_entry is not None:
            active_entry = (active_entry[0], active_entry[1], active_entry[2], ln)
    if active_entry is not None:
        e_key, _, e_start, e_end = active_entry
        line_index.setdefault(e_key, (e_start, tuple(range(e_start, e_end + 1))))

    packages_map = loaded.get("packages")
    if not isinstance(packages_map, dict):
        packages_map = loaded.get("snapshots")
    if not isinstance(packages_map, dict):
        return []

    deps: list[LockedDependency] = []
    for raw_key, meta in packages_map.items():
        key_str = str(raw_key)
        parsed = _split_pnpm_package_key(key_str)
        if parsed is None:
            continue
        name, version = parsed
        scope = "dev" if isinstance(meta, dict) and bool(meta.get("dev", False)) else "runtime"
        line, span = line_index.get(key_str, (1, ()))
        deps.append(
            LockedDependency(
                name=name,
                version=version,
                raw_version=version,
                ecosystem="npm",
                source_file=file_path,
                manifest_format="pnpm-lock.yaml",
                line=line,
                pinned=True,
                scope=scope,
                related_lines=span,
            )
        )
    return _deduplicate_dependencies(deps)


def _extract_yarn_descriptor_name(header: str) -> tuple[str, bool] | None:
    first_descriptor = header.split(",", 1)[0].strip().rstrip(":").strip("\"'")
    if not first_descriptor or first_descriptor == "__metadata":
        return None
    if first_descriptor.startswith("@"):
        at_idx = first_descriptor.find("@", 1)
        if at_idx == -1:
            return None
        name = first_descriptor[:at_idx]
        protocol_spec = first_descriptor[at_idx + 1 :]
    else:
        at_idx = first_descriptor.find("@")
        if at_idx == -1:
            return None
        name = first_descriptor[:at_idx]
        protocol_spec = first_descriptor[at_idx + 1 :]

    if protocol_spec.startswith("npm:"):
        alias_rest = protocol_spec[4:]
        if alias_rest.startswith("@"):
            alias_at = alias_rest.find("@", 1)
            if alias_at != -1:
                name = alias_rest[:alias_at]
        else:
            alias_at = alias_rest.find("@")
            if alias_at > 0:
                name = alias_rest[:alias_at]

    is_local = protocol_spec.startswith(("workspace:", "link:", "file:", "portal:"))
    return name, is_local


def _parse_yarn_lock(file_path: str, content: str) -> list[LockedDependency]:
    deps: list[LockedDependency] = []
    current_name: str | None = None
    current_local = False
    current_line = 1
    current_version: str | None = None
    stanza_lines: list[int] = []
    ver_re = re.compile(r'^\s+version(?:\s+|:\s*)["\']?([^"\'\s]+)["\']?\s*$')

    def _flush_stanza() -> None:
        if current_name is not None and current_version and current_version != "0.0.0-use.local":
            deps.append(
                LockedDependency(
                    name=current_name,
                    version=current_version,
                    raw_version=current_version,
                    ecosystem="npm",
                    source_file=file_path,
                    manifest_format="yarn.lock",
                    line=current_line,
                    pinned=not current_local,
                    is_local=current_local,
                    related_lines=tuple(stanza_lines),
                )
            )

    for line_num, raw_line in enumerate(content.splitlines(), start=1):
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if not raw_line[0].isspace() and raw_line.rstrip().endswith(":"):
            _flush_stanza()
            extracted = _extract_yarn_descriptor_name(raw_line)
            if extracted is not None:
                current_name, current_local = extracted
                current_line = line_num
                current_version = None
                stanza_lines = [line_num]
            else:
                current_name = None
                current_version = None
                stanza_lines = []
            continue
        if current_name is not None:
            stanza_lines.append(line_num)
            if current_version is None:
                m = ver_re.match(raw_line)
                if m is not None:
                    current_version = m.group(1).strip()
    _flush_stanza()
    return _deduplicate_dependencies(deps)


def _parse_go_sum(
    file_path: str,
    content: str,
    *,
    numbered_lines: Sequence[tuple[int, str]] | None = None,
) -> list[LockedDependency]:
    raw_lines = (
        list(numbered_lines)
        if numbered_lines is not None
        else list(enumerate(content.splitlines(), start=1))
    )
    deps: list[LockedDependency] = []
    for line_num, line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        parts = stripped.split()
        if len(parts) < 3:
            continue
        module_name, ver_token = parts[0], parts[1]
        raw_ver = ver_token[: -len("/go.mod")] if ver_token.endswith("/go.mod") else ver_token
        osv_ver = normalize_go_osv_version(raw_ver)
        if not module_name or not osv_ver:
            continue
        deps.append(
            LockedDependency(
                name=module_name,
                version=osv_ver,
                raw_version=raw_ver,
                ecosystem="Go",
                source_file=file_path,
                manifest_format="go.sum",
                line=line_num,
                pinned=True,
            )
        )
    return _deduplicate_dependencies(deps)


def _parse_go_mod(file_path: str, content: str) -> list[LockedDependency]:
    raw_requires: list[tuple[int, str, str]] = []
    replacements: dict[tuple[str, str | None], tuple[str, str, bool, int]] = {}
    block_mode: Literal["require", "replace"] | None = None

    for line_num, raw_line in enumerate(content.splitlines(), start=1):
        no_comment = raw_line.split("//", 1)[0].strip()
        if not no_comment:
            continue
        if no_comment == ")":
            block_mode = None
            continue
        if no_comment.startswith("require (") or no_comment == "require(":
            block_mode = "require"
            continue
        if no_comment.startswith("replace (") or no_comment == "replace(":
            block_mode = "replace"
            continue

        if no_comment.startswith("require "):
            body = no_comment[len("require ") :].strip()
            tokens = body.split()
            if len(tokens) >= 2:
                raw_requires.append((line_num, tokens[0], tokens[1]))
            continue

        if no_comment.startswith("replace "):
            _record_go_mod_replace(no_comment[len("replace ") :].strip(), line_num, replacements)
            continue

        if block_mode == "require":
            tokens = no_comment.split()
            if len(tokens) >= 2:
                raw_requires.append((line_num, tokens[0], tokens[1]))
        elif block_mode == "replace":
            _record_go_mod_replace(no_comment, line_num, replacements)

    deps: list[LockedDependency] = []
    for line_num, mod_name, raw_ver in raw_requires:
        replacement = replacements.get((mod_name, raw_ver)) or replacements.get((mod_name, None))
        related: tuple[int, ...] = (line_num,)
        if replacement is not None:
            new_mod, new_ver, is_local, rep_ln = replacement
            related = (line_num, rep_ln)
            if is_local:
                deps.append(
                    LockedDependency(
                        name=mod_name,
                        version="",
                        raw_version=new_mod,
                        ecosystem="Go",
                        source_file=file_path,
                        manifest_format="go.mod",
                        line=line_num,
                        pinned=False,
                        is_local=True,
                        related_lines=related,
                    )
                )
                continue
            mod_name, raw_ver = new_mod, new_ver

        osv_ver = normalize_go_osv_version(raw_ver)
        deps.append(
            LockedDependency(
                name=mod_name,
                version=osv_ver,
                raw_version=raw_ver,
                ecosystem="Go",
                source_file=file_path,
                manifest_format="go.mod",
                line=line_num,
                pinned=bool(osv_ver),
                related_lines=related,
            )
        )
    return _deduplicate_dependencies(deps)


def _record_go_mod_replace(
    clause: str,
    line_num: int,
    replacements: dict[tuple[str, str | None], tuple[str, str, bool, int]],
) -> None:
    if "=>" not in clause:
        return
    left, right = [part.strip() for part in clause.split("=>", 1)]
    left_tokens = left.split()
    right_tokens = right.split()
    if not left_tokens or not right_tokens:
        return
    old_mod = left_tokens[0]
    old_ver: str | None = left_tokens[1] if len(left_tokens) >= 2 else None
    target = right_tokens[0]
    if target.startswith(("./", "../", "/")) or len(right_tokens) == 1:
        replacements[(old_mod, old_ver)] = (target, "", True, line_num)
    else:
        replacements[(old_mod, old_ver)] = (target, right_tokens[1], False, line_num)


def _parse_cargo_lock(file_path: str, content: str) -> list[LockedDependency]:
    data = tomllib.loads(content)
    packages = data.get("package")
    if not isinstance(packages, list):
        return []
    line_map = _index_toml_package_lines(content)
    deps: list[LockedDependency] = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        name = str(pkg.get("name", "") or "").strip()
        version = str(pkg.get("version", "") or "").strip()
        if not name or not version:
            continue
        source_val = str(pkg.get("source", "") or "").strip()
        is_registry = source_val.startswith("registry+")
        is_local = not source_val
        line, stanza_lines = line_map.get((name.lower(), version), (1, ()))
        deps.append(
            LockedDependency(
                name=name,
                version=version,
                raw_version=version,
                ecosystem="crates.io",
                source_file=file_path,
                manifest_format="Cargo.lock",
                line=line,
                pinned=is_registry,
                is_local=is_local,
                related_lines=stanza_lines,
            )
        )
    return _deduplicate_dependencies(deps)


def _xml_local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _xml_child_text(parent: ET.Element, child_local_name: str) -> str:
    for child in parent:
        if _xml_local_name(child.tag) == child_local_name:
            return (child.text or "").strip()
    return ""


MAX_POM_RESOLVED_VALUE_CHARS = 512
MAX_POM_EXPANSION_STEPS = 64


def _resolve_pom_property(
    value: str,
    props: Mapping[str, str],
    *,
    prop_lines: Mapping[str, int] | None = None,
) -> tuple[str, tuple[int, ...]]:
    """Expand Maven ``${property}`` placeholders with memoization, cycle detection, and budgets."""
    memo: dict[str, tuple[str | None, tuple[int, ...], bool]] = {}
    steps_remaining = MAX_POM_EXPANSION_STEPS

    def _expand(
        expr: str,
        stack: frozenset[str],
        depth: int,
    ) -> tuple[str | None, tuple[int, ...], bool]:
        nonlocal steps_remaining
        steps_remaining -= 1
        if steps_remaining < 0 or depth > 8 or len(expr) > MAX_POM_RESOLVED_VALUE_CHARS:
            return None, (), False
        if "${" not in expr:
            return expr, (), False

        pieces: list[str] = []
        local_lines: list[int] = []
        hit_cycle = False
        cursor = 0
        total_len = 0
        for match in _POM_PROP_RE.finditer(expr):
            literal_prefix = expr[cursor : match.start()]
            pieces.append(literal_prefix)
            total_len += len(literal_prefix)
            if total_len > MAX_POM_RESOLVED_VALUE_CHARS:
                return None, tuple(dict.fromkeys(local_lines)), hit_cycle

            prop_key = match.group(1)
            if prop_key in stack:
                hit_cycle = True
                raw_token = match.group(0)
                pieces.append(raw_token)
                total_len += len(raw_token)
            elif prop_key in props:
                if prop_lines is not None and prop_key in prop_lines:
                    local_lines.append(prop_lines[prop_key])
                if prop_key in memo:
                    sub_val, cached_lines, sub_cycle = memo[prop_key]
                else:
                    sub_val, cached_lines, sub_cycle = _expand(
                        props[prop_key],
                        stack | {prop_key},
                        depth + 1,
                    )
                    if not sub_cycle:
                        memo[prop_key] = (sub_val, cached_lines, False)
                local_lines.extend(cached_lines)
                hit_cycle = hit_cycle or sub_cycle
                if sub_val is None:
                    return None, tuple(dict.fromkeys(local_lines)), hit_cycle
                pieces.append(sub_val)
                total_len += len(sub_val)
            else:
                raw_token = match.group(0)
                pieces.append(raw_token)
                total_len += len(raw_token)

            if total_len > MAX_POM_RESOLVED_VALUE_CHARS:
                return None, tuple(dict.fromkeys(local_lines)), hit_cycle
            cursor = match.end()

        suffix = expr[cursor:]
        if total_len + len(suffix) > MAX_POM_RESOLVED_VALUE_CHARS:
            return None, tuple(dict.fromkeys(local_lines)), hit_cycle
        pieces.append(suffix)
        return "".join(pieces), tuple(dict.fromkeys(local_lines)), hit_cycle

    cleaned = value.strip()
    expanded, used_lines, _ = _expand(cleaned, frozenset(), 0)
    if expanded is None:
        return cleaned[:MAX_POM_RESOLVED_VALUE_CHARS] + "${overflow}", used_lines
    return expanded, used_lines


_POM_NON_PROJECT_SECTIONS: frozenset[str] = frozenset(
    {
        "build",
        "profiles",
        "reporting",
        "repositories",
        "pluginRepositories",
        "distributionManagement",
        "scm",
        "organization",
        "developers",
        "contributors",
        "licenses",
        "mailingLists",
        "issueManagement",
        "ciManagement",
    }
)


def _index_pom_lines(
    content: str,
) -> tuple[
    dict[str, int],
    dict[tuple[str, str], tuple[int, tuple[int, ...]]],
    dict[tuple[str, str], tuple[int, tuple[int, ...]]],
    dict[str, int],
]:
    prop_lines: dict[str, int] = {}
    mgmt_spans: dict[tuple[str, str], tuple[int, tuple[int, ...]]] = {}
    dep_spans: dict[tuple[str, str], tuple[int, tuple[int, ...]]] = {}
    art_fallback_lines: dict[str, int] = {}

    in_props = False
    in_parent = False
    in_dep_mgmt = False
    other_section_stack: list[str] = []
    current_dep_start: int | None = None
    current_raw_group = ""
    current_raw_art = ""

    prop_tag_re = re.compile(r"<([A-Za-z0-9_.-]+)>\s*[^<]*\s*</\1>")
    grp_re = re.compile(r"<groupId>\s*([^<\s]+)\s*</groupId>")
    art_re = re.compile(r"<artifactId>\s*([^<\s]+)\s*</artifactId>")
    ver_re = re.compile(r"<version>\s*([^<\s]+)\s*</version>")

    for ln, raw_line in enumerate(content.splitlines(), start=1):
        for sec in _POM_NON_PROJECT_SECTIONS:
            if f"<{sec}>" in raw_line or f"<{sec} " in raw_line:
                other_section_stack.append(sec)
            if f"</{sec}>" in raw_line and sec in other_section_stack:
                other_section_stack.remove(sec)

        if "<properties>" in raw_line or "<properties " in raw_line:
            in_props = True
        if "</properties>" in raw_line:
            in_props = False
        if in_props:
            pm = prop_tag_re.search(raw_line)
            if pm is not None and pm.group(1) != "properties":
                prop_lines.setdefault(pm.group(1), ln)

        if "<parent>" in raw_line or "<parent " in raw_line:
            in_parent = True
        if "</parent>" in raw_line:
            in_parent = False
            continue

        if "<dependencyManagement>" in raw_line or "<dependencyManagement " in raw_line:
            in_dep_mgmt = True
        if "</dependencyManagement>" in raw_line:
            in_dep_mgmt = False
            current_dep_start = None
            continue

        if "<dependency>" in raw_line or "<dependency " in raw_line:
            current_dep_start = ln
            current_raw_group = ""
            current_raw_art = ""
        elif current_dep_start is None and not in_props and not other_section_stack:
            if ver_re.search(raw_line) is not None:
                if in_parent:
                    prop_lines.setdefault("project.version", ln)
                    prop_lines.setdefault("pom.version", ln)
                elif not in_dep_mgmt:
                    prop_lines["project.version"] = ln
                    prop_lines["pom.version"] = ln
            if grp_re.search(raw_line) is not None:
                if in_parent:
                    prop_lines.setdefault("project.groupId", ln)
                    prop_lines.setdefault("pom.groupId", ln)
                elif not in_dep_mgmt:
                    prop_lines["project.groupId"] = ln
                    prop_lines["pom.groupId"] = ln

        if current_dep_start is not None:
            gm = grp_re.search(raw_line)
            if gm is not None:
                current_raw_group = gm.group(1)
            am = art_re.search(raw_line)
            if am is not None:
                current_raw_art = am.group(1)
                if not in_dep_mgmt:
                    art_fallback_lines.setdefault(current_raw_art, ln)
            if "</dependency>" in raw_line:
                if current_raw_group and current_raw_art:
                    span = tuple(range(current_dep_start, ln + 1))
                    target_map = mgmt_spans if in_dep_mgmt else dep_spans
                    target_map.setdefault(
                        (current_raw_group, current_raw_art),
                        (current_dep_start, span),
                    )
                current_dep_start = None

    return prop_lines, mgmt_spans, dep_spans, art_fallback_lines


def _parse_pom_xml(file_path: str, content: str) -> list[LockedDependency]:
    encoded_len = len(content.encode("utf-8", errors="replace"))
    if encoded_len > MAX_XML_POM_BYTES:
        raise UnsafeManifestError(
            f"Maven POM {file_path} exceeds maximum XML size ({encoded_len} bytes)"
        )
    if _FORBIDDEN_XML_DECL_RE.search(content) is not None:
        raise UnsafeManifestError(
            f"Maven POM {file_path} contains forbidden DOCTYPE or ENTITY declaration"
        )

    root = ET.fromstring(content)
    prop_lines, mgmt_spans, dep_spans, art_fallback_lines = _index_pom_lines(content)

    properties: dict[str, str] = {}
    project_version = _xml_child_text(root, "version")
    project_group = _xml_child_text(root, "groupId")
    if not project_version or not project_group:
        for child in root:
            if _xml_local_name(child.tag) == "parent":
                if not project_version:
                    project_version = _xml_child_text(child, "version")
                if not project_group:
                    project_group = _xml_child_text(child, "groupId")
    if project_version:
        properties["project.version"] = project_version
        properties["pom.version"] = project_version
    if project_group:
        properties["project.groupId"] = project_group
        properties["pom.groupId"] = project_group

    for child in root:
        if _xml_local_name(child.tag) == "properties":
            for prop_el in child:
                prop_key = _xml_local_name(prop_el.tag)
                if prop_key and prop_el.text:
                    properties[prop_key] = prop_el.text.strip()

    managed_versions: dict[str, tuple[str, tuple[int, ...]]] = {}
    for child in root:
        if _xml_local_name(child.tag) == "dependencyManagement":
            for sub in child:
                if _xml_local_name(sub.tag) == "dependencies":
                    for dep_el in sub:
                        if _xml_local_name(dep_el.tag) != "dependency":
                            continue
                        raw_mg = _xml_child_text(dep_el, "groupId")
                        raw_ma = _xml_child_text(dep_el, "artifactId")
                        raw_mv = _xml_child_text(dep_el, "version")
                        g_id, g_lns = _resolve_pom_property(
                            raw_mg, properties, prop_lines=prop_lines
                        )
                        a_id, a_lns = _resolve_pom_property(
                            raw_ma, properties, prop_lines=prop_lines
                        )
                        ver, v_lns = _resolve_pom_property(
                            raw_mv, properties, prop_lines=prop_lines
                        )
                        if g_id and a_id and ver:
                            _, m_span = mgmt_spans.get((raw_mg, raw_ma), (1, ()))
                            combined_mgmt_lns = tuple(
                                dict.fromkeys((*m_span, *g_lns, *a_lns, *v_lns))
                            )
                            managed_versions[f"{g_id}:{a_id}"] = (ver, combined_mgmt_lns)

    deps: list[LockedDependency] = []
    for child in root:
        if _xml_local_name(child.tag) != "dependencies":
            continue
        for dep_el in child:
            if _xml_local_name(dep_el.tag) != "dependency":
                continue
            raw_grp = _xml_child_text(dep_el, "groupId")
            raw_art = _xml_child_text(dep_el, "artifactId")
            group_id, grp_lns = _resolve_pom_property(raw_grp, properties, prop_lines=prop_lines)
            artifact_id, art_lns = _resolve_pom_property(raw_art, properties, prop_lines=prop_lines)
            if not group_id or not artifact_id:
                continue
            coord = f"{group_id}:{artifact_id}"
            raw_ver = _xml_child_text(dep_el, "version")
            if raw_ver:
                resolved_ver, ver_lns = _resolve_pom_property(
                    raw_ver, properties, prop_lines=prop_lines
                )
            else:
                resolved_ver, ver_lns = managed_versions.get(coord, ("", ()))
            scope_val = _xml_child_text(dep_el, "scope") or "compile"
            is_unpinned = (
                not resolved_ver
                or "${" in resolved_ver
                or any(ch in resolved_ver for ch in _MAVEN_RANGE_CHARS)
            )
            line_num, dep_span = dep_spans.get(
                (raw_grp, raw_art),
                (art_fallback_lines.get(raw_art, 1), ()),
            )
            related = tuple(dict.fromkeys((*dep_span, *grp_lns, *art_lns, *ver_lns)))
            deps.append(
                LockedDependency(
                    name=coord,
                    version="" if is_unpinned else resolved_ver,
                    raw_version=resolved_ver or raw_ver,
                    ecosystem="Maven",
                    source_file=file_path,
                    manifest_format="pom.xml",
                    line=line_num,
                    pinned=not is_unpinned,
                    scope="dev" if scope_val.lower() == "test" else "runtime",
                    related_lines=related,
                )
            )
    return _deduplicate_dependencies(deps)


def _contiguous_line_runs(
    added_lines: Sequence[tuple[int, str]],
) -> list[list[tuple[int, str]]]:
    runs: list[list[tuple[int, str]]] = []
    for ln, text in added_lines:
        if runs and ln == runs[-1][-1][0] + 1:
            runs[-1].append((ln, text))
        else:
            runs.append([(ln, text)])
    return runs


def _extract_dependencies_from_added_lines(
    file_path: str,
    manifest_format: ManifestFormat,
    added_lines: Sequence[tuple[int, str]],
) -> list[LockedDependency]:
    """Best-effort dependency extraction directly from unified diff added lines."""
    if manifest_format == "requirements.txt":
        return _parse_requirements_txt(file_path, "", numbered_lines=added_lines)
    if manifest_format == "go.sum":
        return _parse_go_sum(file_path, "", numbered_lines=added_lines)

    run_parsed: list[LockedDependency] = []
    unparsed_lines: list[tuple[int, str]] = []
    for run in _contiguous_line_runs(added_lines):
        synthetic_text = "\n".join(text for _, text in run)
        first_line = run[0][0]
        try:
            parsed = parse_dependency_manifest(file_path, synthetic_text)
        except (ValueError, yaml.YAMLError, ET.ParseError):
            parsed = []
        if not parsed:
            unparsed_lines.extend(run)
            continue
        for item in parsed:
            mapped_line = run[min(item.line - 1, len(run) - 1)][0] if item.line >= 1 else first_line
            mapped_related = tuple(
                run[min(rel_ln - 1, len(run) - 1)][0]
                for rel_ln in item.related_lines
                if rel_ln >= 1
            )
            run_parsed.append(
                LockedDependency(
                    name=item.name,
                    version=item.version,
                    raw_version=item.raw_version,
                    ecosystem=item.ecosystem,
                    source_file=item.source_file,
                    manifest_format=item.manifest_format,
                    line=mapped_line,
                    pinned=item.pinned,
                    is_local=item.is_local,
                    scope=item.scope,
                    related_lines=mapped_related,
                )
            )
    if not unparsed_lines:
        return _deduplicate_dependencies(run_parsed)

    # Fallback stanza/line heuristic for partial TOML / JSON / go.mod diff hunks
    fallback: list[LockedDependency] = []
    if manifest_format == "go.mod":
        mod_re = re.compile(r"^\s*(?:require\s+)?([A-Za-z0-9._-]+/[A-Za-z0-9._/-]+)\s+(v\d+\.\S+)")
        for ln, text in unparsed_lines:
            no_comment = text.split("//", 1)[0].strip()
            m = mod_re.match(no_comment)
            if m is not None:
                raw_v = m.group(2)
                fallback.append(
                    LockedDependency(
                        name=m.group(1),
                        version=normalize_go_osv_version(raw_v),
                        raw_version=raw_v,
                        ecosystem="Go",
                        source_file=file_path,
                        manifest_format="go.mod",
                        line=ln,
                        pinned=True,
                    )
                )
    elif manifest_format in {"poetry.lock", "uv.lock", "Cargo.lock"}:
        eco: OSVEcosystem = "crates.io" if manifest_format == "Cargo.lock" else "PyPI"
        pending_name: tuple[int, str] | None = None
        name_re = re.compile(r'^\s*name\s*=\s*["\']([^"\']+)["\']')
        ver_re = re.compile(r'^\s*version\s*=\s*["\']([^"\']+)["\']')
        for ln, text in unparsed_lines:
            if pending_name is not None and ln != pending_name[0] + 1:
                pending_name = None
            if text.strip() == "[[package]]":
                pending_name = None
                continue
            nm = name_re.match(text)
            if nm is not None:
                pending_name = (ln, nm.group(1).strip())
                continue
            vm = ver_re.match(text)
            if vm is not None and pending_name is not None:
                fallback.append(
                    LockedDependency(
                        name=pending_name[1],
                        version=vm.group(1).strip(),
                        raw_version=vm.group(1).strip(),
                        ecosystem=eco,
                        source_file=file_path,
                        manifest_format=manifest_format,
                        line=pending_name[0],
                        pinned=True,
                        related_lines=(pending_name[0], ln),
                    )
                )
                pending_name = None
    elif manifest_format == "package-lock.json":
        pending_pkg: tuple[int, int, str] | None = None
        key_re = re.compile(r'^\s*"([^"]*node_modules/[^"]+)"\s*:\s*\{')
        ver_re = re.compile(r'^\s*"version"\s*:\s*"([^"]+)"')
        for ln, text in unparsed_lines:
            if pending_pkg is not None and (
                ln != pending_pkg[1] + 1 or "}" in text or '"link": true' in text.lower()
            ):
                pending_pkg = None
            km = key_re.match(text)
            if km is not None:
                derived = _derive_npm_name_from_packages_key(km.group(1))
                pending_pkg = (ln, ln, derived) if derived else None
                continue
            vm = ver_re.match(text)
            if vm is not None and pending_pkg is not None:
                ver_val = vm.group(1).strip()
                if not ver_val.startswith(("file:", "link:", "workspace:")):
                    fallback.append(
                        LockedDependency(
                            name=pending_pkg[2],
                            version=ver_val,
                            raw_version=ver_val,
                            ecosystem="npm",
                            source_file=file_path,
                            manifest_format="package-lock.json",
                            line=pending_pkg[0],
                            pinned=True,
                            related_lines=(pending_pkg[0], ln),
                        )
                    )
                pending_pkg = None
            elif pending_pkg is not None:
                pending_pkg = (pending_pkg[0], ln, pending_pkg[2])
    return _deduplicate_dependencies([*run_parsed, *fallback])


def _deduplicate_dependencies(deps: Iterable[LockedDependency]) -> list[LockedDependency]:
    index_by_key: dict[tuple[str, str, str, str, bool], int] = {}
    unique: list[LockedDependency] = []
    for dep in deps:
        key = (
            dep.source_file,
            dep.ecosystem,
            dep.normalized_name,
            dep.version or dep.raw_version,
            dep.pinned,
        )
        existing_idx = index_by_key.get(key)
        if existing_idx is not None:
            existing = unique[existing_idx]
            merged_related = tuple(
                dict.fromkeys(
                    (*existing.related_lines, existing.line, dep.line, *dep.related_lines)
                )
            )
            unique[existing_idx] = replace(existing, related_lines=merged_related)
            continue
        index_by_key[key] = len(unique)
        unique.append(dep)
    return unique


# ---------------------------------------------------------------------------
# CVSS v3.0 / v3.1 vector scoring & OSV advisory normalization
# ---------------------------------------------------------------------------

_CVSS3_AV = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.20}
_CVSS3_AC = {"L": 0.77, "H": 0.44}
_CVSS3_PR_UNCHANGED = {"N": 0.85, "L": 0.62, "H": 0.27}
_CVSS3_PR_CHANGED = {"N": 0.85, "L": 0.68, "H": 0.50}
_CVSS3_UI = {"N": 0.85, "R": 0.62}
_CVSS3_CIA = {"H": 0.56, "L": 0.22, "N": 0.0}


def _cvss_roundup(value: float) -> float:
    int_input = round(value * 100_000)
    if int_input % 10_000 == 0:
        return int_input / 100_000.0
    return (math.floor(int_input / 10_000) + 1) / 10.0


def compute_cvss_v3_base_score(vector: str) -> float | None:
    """Compute FIRST.org CVSS v3.0 / v3.1 Base Score from a ``CVSS:3.x/...`` vector string."""
    cleaned = vector.strip()
    try:
        numeric = float(cleaned)
        if 0.0 <= numeric <= 10.0:
            return round(numeric, 1)
    except ValueError:
        pass

    if not cleaned.upper().startswith(("CVSS:3.0/", "CVSS:3.1/")):
        return None
    metrics: dict[str, str] = {}
    for segment in cleaned.split("/")[1:]:
        if ":" not in segment:
            continue
        k, v = segment.split(":", 1)
        metrics[k.upper()] = v.upper()

    scope = metrics.get("S")
    av = _CVSS3_AV.get(metrics.get("AV", ""))
    ac = _CVSS3_AC.get(metrics.get("AC", ""))
    ui = _CVSS3_UI.get(metrics.get("UI", ""))
    c_val = _CVSS3_CIA.get(metrics.get("C", ""))
    i_val = _CVSS3_CIA.get(metrics.get("I", ""))
    a_val = _CVSS3_CIA.get(metrics.get("A", ""))
    if (
        scope not in {"U", "C"}
        or av is None
        or ac is None
        or ui is None
        or c_val is None
        or i_val is None
        or a_val is None
    ):
        return None
    pr_table = _CVSS3_PR_CHANGED if scope == "C" else _CVSS3_PR_UNCHANGED
    pr = pr_table.get(metrics.get("PR", ""))
    if pr is None:
        return None

    iss = 1.0 - ((1.0 - c_val) * (1.0 - i_val) * (1.0 - a_val))
    impact = 6.42 * iss if scope == "U" else 7.52 * (iss - 0.029) - 3.25 * ((iss - 0.02) ** 15)

    if impact <= 0.0:
        return 0.0
    exploitability = 8.22 * av * ac * pr * ui
    raw_score = (
        min(impact + exploitability, 10.0)
        if scope == "U"
        else min(1.08 * (impact + exploitability), 10.0)
    )
    return _cvss_roundup(raw_score)


def _cvss_score_to_severity(score: float) -> Severity:
    if score >= 9.0:
        return Severity.critical
    if score >= 7.0:
        return Severity.high
    if score >= 4.0:
        return Severity.medium
    return Severity.low


def _parse_severity_label(label: str) -> Severity | None:
    normalized = label.strip().upper()
    if normalized == "CRITICAL":
        return Severity.critical
    if normalized == "HIGH":
        return Severity.high
    if normalized in {"MODERATE", "MEDIUM"}:
        return Severity.medium
    if normalized in {"LOW", "INFORMATIONAL", "INFO"}:
        return Severity.low
    return None


def parse_osv_advisory(
    payload: Mapping[str, Any],
    *,
    ecosystem: OSVEcosystem | None = None,
    package_name: str | None = None,
) -> OSVAdvisory:
    """Normalize a raw OSV JSON vulnerability payload into an :class:`OSVAdvisory`."""
    vuln_id = str(payload.get("id", "") or "UNKNOWN-ADVISORY").strip()
    raw_aliases = payload.get("aliases")
    aliases = (
        tuple(str(item).strip() for item in raw_aliases if str(item).strip())
        if isinstance(raw_aliases, list)
        else ()
    )
    summary = str(payload.get("summary", "") or "").strip()
    if not summary:
        details = str(payload.get("details", "") or "").strip()
        summary = details.splitlines()[0][:240] if details else f"Advisory {vuln_id}"

    best_score: float | None = None
    raw_sev_list = payload.get("severity")
    if isinstance(raw_sev_list, list):
        for sev_entry in raw_sev_list:
            if not isinstance(sev_entry, dict):
                continue
            score_val = compute_cvss_v3_base_score(str(sev_entry.get("score", "") or ""))
            if score_val is not None and (best_score is None or score_val > best_score):
                best_score = score_val

    db_spec = payload.get("database_specific")
    label_severity: Severity | None = None
    cwe_list: list[str] = []
    if isinstance(db_spec, dict):
        if isinstance(db_spec.get("severity"), str):
            label_severity = _parse_severity_label(db_spec["severity"])
        raw_cwes = db_spec.get("cwe_ids")
        if isinstance(raw_cwes, list):
            for item in raw_cwes:
                cwe_str = str(item).strip().upper()
                if _CWE_TAG_RE.match(cwe_str):
                    cwe_list.append(cwe_str)

    fixed_versions: list[str] = []
    affected_list = payload.get("affected")
    if isinstance(affected_list, list):
        for aff in affected_list:
            if not isinstance(aff, dict):
                continue
            pkg_obj = aff.get("package")
            if isinstance(pkg_obj, dict):
                aff_eco = str(pkg_obj.get("ecosystem", "") or "")
                aff_name = str(pkg_obj.get("name", "") or "")
                if ecosystem and aff_eco and not aff_eco.startswith(ecosystem):
                    continue
                if package_name and aff_name:
                    if ecosystem == "PyPI":
                        if normalize_pypi_name(aff_name) != normalize_pypi_name(package_name):
                            continue
                    elif aff_name.lower() != package_name.lower():
                        continue
            if label_severity is None:
                eco_spec = aff.get("ecosystem_specific")
                if isinstance(eco_spec, dict) and isinstance(eco_spec.get("severity"), str):
                    label_severity = _parse_severity_label(eco_spec["severity"])
            ranges = aff.get("ranges")
            if isinstance(ranges, list):
                for rng in ranges:
                    if not isinstance(rng, dict):
                        continue
                    events = rng.get("events")
                    if isinstance(events, list):
                        for ev in events:
                            if isinstance(ev, dict) and isinstance(ev.get("fixed"), str):
                                fixed_ver = ev["fixed"].strip()
                                if fixed_ver and fixed_ver not in fixed_versions:
                                    fixed_versions.append(fixed_ver)

    if best_score is not None:
        resolved_severity = _cvss_score_to_severity(best_score)
        if label_severity is not None and label_severity > resolved_severity:
            resolved_severity = label_severity
    elif label_severity is not None:
        resolved_severity = label_severity
    else:
        resolved_severity = Severity.high

    refs: list[str] = []
    raw_refs = payload.get("references")
    if isinstance(raw_refs, list):
        for ref in raw_refs:
            if isinstance(ref, dict) and isinstance(ref.get("url"), str):
                url = ref["url"].strip()
                if url.startswith(("https://", "http://")) and url not in refs:
                    refs.append(url)
            if len(refs) >= 5:
                break

    return OSVAdvisory(
        vuln_id=vuln_id,
        aliases=aliases,
        summary=summary,
        severity=resolved_severity,
        cvss_score=best_score,
        fixed_versions=tuple(fixed_versions),
        cwe_ids=tuple(dict.fromkeys(cwe_list)),
        references=tuple(refs),
    )


def _semver_tuple(version: str) -> tuple[int, int, int] | None:
    m = _SEMVER_PREFIX_RE.match(version.strip())
    if m is None:
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    return (major, minor, patch)


def _matches_offline_rule(dep: LockedDependency, rule: OfflineAdvisoryRule) -> bool:
    if not dep.queryable_in_osv or dep.ecosystem != rule.ecosystem:
        return False
    dep_pkg = dep.osv_package_name
    rule_pkg = (
        normalize_pypi_name(rule.package_name)
        if rule.ecosystem == "PyPI"
        else rule.package_name.strip()
    )
    if dep_pkg.lower() != rule_pkg.lower():
        return False
    if rule.affected_versions and dep.osv_version in rule.affected_versions:
        return True
    if rule.fixed_before:
        dep_sv = _semver_tuple(dep.osv_version)
        fix_sv = _semver_tuple(rule.fixed_before)
        if dep_sv is not None and fix_sv is not None:
            return dep_sv < fix_sv
    return False


class OSVScanner:
    """Offline-safe async OSV.dev batch vulnerability scanner."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OSV_BASE_URL,
        timeout: float = 15.0,
        offline_only: bool = False,
        offline_rules: Sequence[OfflineAdvisoryRule] = (),
        http_client: httpx.AsyncClient | None = None,
        hydrate_concurrency: int = DEFAULT_OSV_HYDRATE_CONCURRENCY,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._offline_only = offline_only
        self._offline_rules = tuple(offline_rules)
        self._external_client = http_client
        self._hydrate_concurrency = max(1, hydrate_concurrency)
        self._vuln_cache: dict[str, Mapping[str, Any]] = {}

    async def scan(self, dependencies: Sequence[LockedDependency]) -> OSVScanReport:
        """Scan ``dependencies`` against offline rules and (unless ``offline_only``) OSV.dev."""
        dep_tuple = tuple(dependencies)
        vulnerabilities: list[DependencyVulnerability] = []
        seen_matches: set[tuple[str, int, str, str]] = set()

        # 1. Deterministic offline advisory matching
        for dep in dep_tuple:
            for off_rule in self._offline_rules:
                if _matches_offline_rule(dep, off_rule):
                    match_key = (
                        dep.source_file,
                        dep.line,
                        dep.normalized_name,
                        off_rule.advisory.vuln_id,
                    )
                    if match_key not in seen_matches:
                        seen_matches.add(match_key)
                        vulnerabilities.append(
                            _build_dependency_vulnerability(dep, off_rule.advisory)
                        )

        query_groups: dict[tuple[OSVEcosystem, str, str], list[LockedDependency]] = {}
        for dep in dep_tuple:
            if not dep.queryable_in_osv:
                continue
            q_key = (dep.ecosystem, dep.osv_package_name, dep.osv_version)
            query_groups.setdefault(q_key, []).append(dep)

        if self._offline_only or not query_groups:
            return OSVScanReport(
                dependencies=dep_tuple,
                vulnerabilities=tuple(vulnerabilities),
                queried_packages_count=0,
                online_query_attempted=False,
                online_query_succeeded=False,
            )

        # 2. Online OSV.dev batch lookup with graceful network degradation
        if self._external_client is not None:
            online_vulns, warning = await self._query_osv_batches(
                self._external_client,
                query_groups,
            )
        else:
            async with httpx.AsyncClient(timeout=self._timeout) as owned_client:
                online_vulns, warning = await self._query_osv_batches(
                    owned_client,
                    query_groups,
                )

        for item in online_vulns:
            match_key = (
                item.dependency.source_file,
                item.dependency.line,
                item.dependency.normalized_name,
                item.advisory.vuln_id,
            )
            if match_key not in seen_matches:
                seen_matches.add(match_key)
                vulnerabilities.append(item)

        return OSVScanReport(
            dependencies=dep_tuple,
            vulnerabilities=tuple(vulnerabilities),
            queried_packages_count=len(query_groups),
            online_query_attempted=True,
            online_query_succeeded=(warning is None),
            warning=warning,
        )

    async def _query_osv_batches(
        self,
        client: httpx.AsyncClient,
        query_groups: Mapping[tuple[OSVEcosystem, str, str], list[LockedDependency]],
    ) -> tuple[list[DependencyVulnerability], str | None]:
        keys = list(query_groups.keys())
        raw_results_by_key: list[tuple[tuple[OSVEcosystem, str, str], list[Mapping[str, Any]]]] = []
        ids_to_hydrate: set[str] = set()
        warnings: list[str] = []

        try:
            for offset in range(0, len(keys), MAX_OSV_BATCH_SIZE):
                batch_keys = keys[offset : offset + MAX_OSV_BATCH_SIZE]
                queries_payload = [
                    {
                        "version": osv_ver,
                        "package": {"ecosystem": eco, "name": pkg_name},
                    }
                    for eco, pkg_name, osv_ver in batch_keys
                ]
                resp = await client.post(
                    f"{self._base_url}/v1/querybatch",
                    json={"queries": queries_payload},
                )
                resp.raise_for_status()
                body = resp.json()
                results_list = body.get("results") if isinstance(body, dict) else None
                if not isinstance(results_list, list):
                    warnings.append("Malformed /v1/querybatch response payload")
                    break

                for q_key, res_obj in zip(batch_keys, results_list, strict=True):
                    vulns = res_obj.get("vulns") if isinstance(res_obj, dict) else None
                    if not isinstance(vulns, list) or not vulns:
                        continue
                    valid_vulns: list[Mapping[str, Any]] = []
                    for v_item in vulns:
                        if not isinstance(v_item, dict):
                            continue
                        v_id = str(v_item.get("id", "") or "").strip()
                        if not v_id:
                            continue
                        valid_vulns.append(v_item)
                        if not _is_hydrated_osv_record(v_item) and v_id not in self._vuln_cache:
                            ids_to_hydrate.add(v_id)
                    if valid_vulns:
                        raw_results_by_key.append((q_key, valid_vulns))
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("OSV.dev querybatch failed; using collected/offline results: %s", exc)
            warnings.append(str(exc))

        if ids_to_hydrate:
            hydration_warnings = await self._hydrate_vulnerability_details(
                client,
                sorted(ids_to_hydrate),
            )
            warnings.extend(hydration_warnings)

        matched_vulns: list[DependencyVulnerability] = []
        for q_key, stub_or_full_list in raw_results_by_key:
            eco, pkg_name, _ = q_key
            deps_for_key = query_groups[q_key]
            for raw_vuln in stub_or_full_list:
                v_id = str(raw_vuln.get("id", "") or "").strip()
                hydrated = self._vuln_cache.get(v_id, raw_vuln)
                advisory = parse_osv_advisory(hydrated, ecosystem=eco, package_name=pkg_name)
                for dep in deps_for_key:
                    matched_vulns.append(_build_dependency_vulnerability(dep, advisory))
        warning_summary = "; ".join(warnings) if warnings else None
        return matched_vulns, warning_summary

    async def _hydrate_vulnerability_details(
        self,
        client: httpx.AsyncClient,
        vuln_ids: Sequence[str],
    ) -> list[str]:
        semaphore = asyncio.Semaphore(self._hydrate_concurrency)
        errors: list[str] = []

        async def _fetch_one(vuln_id: str) -> None:
            async with semaphore:
                try:
                    encoded_id = quote(vuln_id, safe="")
                    resp = await client.get(f"{self._base_url}/v1/vulns/{encoded_id}")
                    resp.raise_for_status()
                    payload = resp.json()
                    if isinstance(payload, dict):
                        self._vuln_cache[vuln_id] = payload
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("OSV detail fetch failed for %s: %s", vuln_id, exc)
                    errors.append(f"{vuln_id}: {exc}")

        await asyncio.gather(*(_fetch_one(v_id) for v_id in vuln_ids))
        return errors


def _is_hydrated_osv_record(record: Mapping[str, Any]) -> bool:
    return any(key in record for key in ("summary", "details", "severity", "affected", "aliases"))


def _build_dependency_vulnerability(
    dep: LockedDependency,
    advisory: OSVAdvisory,
) -> DependencyVulnerability:
    rule = RULE_SCA_HIGH_CRITICAL if advisory.severity >= Severity.high else RULE_SCA_MEDIUM_LOW
    return DependencyVulnerability(dependency=dep, advisory=advisory, rule=rule)


async def scan_pr_dependencies(
    pr_payload: object,
    *,
    scanner: OSVScanner | None = None,
) -> OSVScanReport:
    """Extract PR manifest dependencies and scan them with ``scanner``."""
    deps = extract_pr_dependencies(pr_payload)
    active_scanner = scanner or OSVScanner()
    return await active_scanner.scan(deps)


async def run_sca_osv_gate(
    pr_payload: object,
    *,
    scanner: OSVScanner | None = None,
) -> ToolRunResult:
    """Run SCA dependency extraction + OSV scanning and return a :class:`ToolRunResult`."""
    started = time.perf_counter()
    report = await scan_pr_dependencies(pr_payload, scanner=scanner)
    duration_ms = (time.perf_counter() - started) * 1000.0
    return report.to_tool_run_result(duration_ms=duration_ms)


# ---------------------------------------------------------------------------
# CycloneDX 1.5 & SPDX 2.3 SBOM Generators
# ---------------------------------------------------------------------------


def _deterministic_uuid(seed: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"https://openrabbit.dev/sbom/{seed}"))


def _spdx_safe_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9.-]+", "-", raw).strip("-")
    return cleaned or "component"


def generate_cyclonedx_sbom(
    dependencies: Sequence[LockedDependency],
    *,
    project_name: str = "openrabbit-target",
    project_version: str = "0.0.0",
    vulnerabilities: Sequence[DependencyVulnerability] = (),
    timestamp: str | None = None,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Generate a CycloneDX 1.5 JSON Software Bill of Materials (SBOM)."""
    all_input_deps = (
        [*dependencies, *(v.dependency for v in vulnerabilities)]
        if vulnerabilities
        else dependencies
    )
    deduped = _deduplicate_sbom_components(all_input_deps)
    created_at = timestamp or (
        "1970-01-01T00:00:00Z"
        if deterministic
        else datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    seed_fingerprint = hashlib.sha256(
        "|".join(item.purl for item in deduped).encode("utf-8")
    ).hexdigest()[:24]
    serial_uuid = (
        _deterministic_uuid(f"{project_name}:{project_version}:{seed_fingerprint}")
        if deterministic
        else str(uuid.uuid4())
    )

    components: list[dict[str, Any]] = []
    for dep in deduped:
        comp: dict[str, Any] = {
            "type": "library",
            "bom-ref": dep.purl,
            "name": dep.name,
            "purl": dep.purl,
            "scope": "optional" if dep.scope == "dev" else "required",
            "properties": [
                {"name": "openrabbit:ecosystem", "value": dep.ecosystem},
                {"name": "openrabbit:manifest", "value": dep.source_file},
            ],
        }
        if dep.version or dep.raw_version:
            comp["version"] = dep.version or dep.raw_version
        components.append(comp)

    sbom: dict[str, Any] = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial_uuid}",
        "version": 1,
        "metadata": {
            "timestamp": created_at,
            "tools": [
                {
                    "vendor": "OpenRabbit",
                    "name": "openrabbit-sca-osv",
                    "version": "2.3.0",
                }
            ],
            "component": {
                "type": "application",
                "bom-ref": f"pkg:generic/{quote(project_name, safe='.-_')}@{quote(project_version, safe='.-_')}",
                "name": project_name,
                "version": project_version,
            },
        },
        "components": components,
    }

    if vulnerabilities:
        vuln_entries: dict[str, dict[str, Any]] = {}
        for item in vulnerabilities:
            adv = item.advisory
            entry = vuln_entries.get(adv.vuln_id)
            if entry is None:
                ratings: list[dict[str, Any]] = [{"severity": adv.severity.name}]
                if adv.cvss_score is not None:
                    ratings[0]["score"] = adv.cvss_score
                    ratings[0]["method"] = "CVSSv3"
                entry = {
                    "id": adv.vuln_id,
                    "source": {
                        "name": "OSV",
                        "url": f"https://osv.dev/vulnerability/{adv.vuln_id}",
                    },
                    "ratings": ratings,
                    "description": adv.summary,
                    "affects": [{"ref": item.dependency.purl}],
                }
                if adv.cwe_ids:
                    cwe_ints = [
                        int(c.split("-", 1)[1])
                        for c in adv.cwe_ids
                        if "-" in c and c.split("-", 1)[1].isdigit()
                    ]
                    if cwe_ints:
                        entry["cwes"] = cwe_ints
                vuln_entries[adv.vuln_id] = entry
            else:
                affects_list = entry["affects"]
                if not any(ref_obj.get("ref") == item.dependency.purl for ref_obj in affects_list):
                    affects_list.append({"ref": item.dependency.purl})
        sbom["vulnerabilities"] = list(vuln_entries.values())

    return sbom


def generate_spdx_sbom(
    dependencies: Sequence[LockedDependency],
    *,
    project_name: str = "openrabbit-target",
    project_version: str = "0.0.0",
    timestamp: str | None = None,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Generate an SPDX 2.3 JSON Software Bill of Materials (SBOM)."""
    deduped = _deduplicate_sbom_components(dependencies)
    created_at = timestamp or (
        "1970-01-01T00:00:00Z"
        if deterministic
        else datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    seed_fingerprint = hashlib.sha256(
        "|".join(item.purl for item in deduped).encode("utf-8")
    ).hexdigest()[:24]
    ns_uuid = (
        _deterministic_uuid(f"spdx:{project_name}:{project_version}:{seed_fingerprint}")
        if deterministic
        else str(uuid.uuid4())
    )
    root_spdx_id = f"SPDXRef-Root-{_spdx_safe_id(project_name)}"

    packages: list[dict[str, Any]] = [
        {
            "SPDXID": root_spdx_id,
            "name": project_name,
            "versionInfo": project_version,
            "downloadLocation": "NOASSERTION",
            "filesAnalyzed": False,
            "primaryPackagePurpose": "APPLICATION",
        }
    ]
    relationships: list[dict[str, str]] = [
        {
            "spdxElementId": "SPDXRef-DOCUMENT",
            "relationshipType": "DESCRIBES",
            "relatedSpdxElement": root_spdx_id,
        }
    ]

    for idx, dep in enumerate(deduped, start=1):
        pkg_spdx_id = f"SPDXRef-Package-{idx}-{_spdx_safe_id(f'{dep.ecosystem}-{dep.name}')}"
        pkg_entry: dict[str, Any] = {
            "SPDXID": pkg_spdx_id,
            "name": dep.name,
            "downloadLocation": "NOASSERTION",
            "filesAnalyzed": False,
            "licenseConcluded": "NOASSERTION",
            "licenseDeclared": "NOASSERTION",
            "copyrightText": "NOASSERTION",
            "externalRefs": [
                {
                    "referenceCategory": "PACKAGE-MANAGER",
                    "referenceType": "purl",
                    "referenceLocator": dep.purl,
                }
            ],
        }
        if dep.version or dep.raw_version:
            pkg_entry["versionInfo"] = dep.version or dep.raw_version
        packages.append(pkg_entry)
        relationships.append(
            {
                "spdxElementId": pkg_spdx_id if dep.scope == "dev" else root_spdx_id,
                "relationshipType": ("DEV_DEPENDENCY_OF" if dep.scope == "dev" else "DEPENDS_ON"),
                "relatedSpdxElement": root_spdx_id if dep.scope == "dev" else pkg_spdx_id,
            }
        )

    return {
        "spdxVersion": "SPDX-2.3",
        "dataLicense": "CC0-1.0",
        "SPDXID": "SPDXRef-DOCUMENT",
        "name": f"{project_name}-{project_version}-sbom",
        "documentNamespace": f"https://openrabbit.dev/spdx/{quote(project_name, safe='.-_')}/{ns_uuid}",
        "creationInfo": {
            "created": created_at,
            "creators": ["Tool: openrabbit-sca-osv-2.3.0"],
        },
        "packages": packages,
        "relationships": relationships,
    }


def _deduplicate_sbom_components(
    dependencies: Sequence[LockedDependency],
) -> list[LockedDependency]:
    by_purl: dict[str, LockedDependency] = {}
    for dep in dependencies:
        if dep.is_local and not dep.version:
            continue
        by_purl.setdefault(dep.purl, dep)
    return sorted(by_purl.values(), key=lambda d: (d.ecosystem, d.normalized_name, d.version))


__all__ = [
    "DEFAULT_OSV_BASE_URL",
    "MAX_LOCKFILE_BYTES",
    "RULE_SCA_HIGH_CRITICAL",
    "RULE_SCA_MEDIUM_LOW",
    "DependencyVulnerability",
    "LockedDependency",
    "ManifestFormat",
    "OSVAdvisory",
    "OSVEcosystem",
    "OSVScanReport",
    "OSVScanner",
    "OfflineAdvisoryRule",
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
]
