"""Unit and integration tests for SCA lockfile parsing, OSV.dev scanning, and SBOM generation (OP-198)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from agents.models import Severity
from github_.diff import DiffLine, Hunk
from quality.models import ToolStatus
from security_engine import (
    OfflineAdvisoryRule,
    OSVAdvisory,
    OSVScanner,
    UnsafeManifestError,
    build_purl,
    compute_cvss_v3_base_score,
    detect_manifest_format,
    extract_pr_dependencies,
    generate_cyclonedx_sbom,
    generate_spdx_sbom,
    parse_dependency_manifest,
    run_sca_osv_gate,
    scan_workspace_manifests,
)


def _make_pr_file(
    path: str,
    added_lines: list[tuple[int, str]],
    *,
    status: str = "modified",
    source_text: str | None = None,
) -> SimpleNamespace:
    runs: list[list[tuple[int, str]]] = []
    for ln, text in added_lines:
        if runs and ln == runs[-1][-1][0] + 1:
            runs[-1].append((ln, text))
        else:
            runs.append([(ln, text)])
    hunks = [
        Hunk(
            old_start=run[0][0],
            old_lines=0,
            new_start=run[0][0],
            new_lines=len(run),
            lines=[DiffLine(kind="addition", text=t) for _, t in run],
        )
        for run in runs
    ]
    return SimpleNamespace(
        path=path,
        status=status,
        is_binary=False,
        hunks=hunks,
        source_text=source_text,
    )


def test_detect_manifest_format_recognizes_all_supported_ecosystems() -> None:
    assert detect_manifest_format("poetry.lock") == "poetry.lock"
    assert detect_manifest_format("services/api/uv.lock") == "uv.lock"
    assert detect_manifest_format("requirements/production.txt") == "requirements.txt"
    assert detect_manifest_format("requirements-dev.txt") == "requirements.txt"
    assert detect_manifest_format("constraints.txt") == "requirements.txt"
    assert detect_manifest_format("web/package-lock.json") == "package-lock.json"
    assert detect_manifest_format("web/npm-shrinkwrap.json") == "package-lock.json"
    assert detect_manifest_format("pnpm-lock.yaml") == "pnpm-lock.yaml"
    assert detect_manifest_format("yarn.lock") == "yarn.lock"
    assert detect_manifest_format("go.sum") == "go.sum"
    assert detect_manifest_format("go.mod") == "go.mod"
    assert detect_manifest_format("Cargo.lock") == "Cargo.lock"
    assert detect_manifest_format("backend/pom.xml") == "pom.xml"
    assert detect_manifest_format("README.md") is None


def test_parse_requirements_txt_handles_continuations_hashes_markers_and_ranges() -> None:
    content = "\n".join(
        [
            "# Base dependencies",
            "--index-url https://pypi.org/simple",
            "-r common.txt",
            "Requests[socks]==2.31.0 \\",
            "    --hash=sha256:942c5a758f98d790eaed1a29cb6eefc7ffb0d1cf7af05c3d2791656dbd6ad1e1",
            'urllib3==1.26.5 ; python_version >= "3.10"  # pinned transitive',
            "fastapi>=0.115.0,<1.0.0",
            "internal_pkg @ https://artifacts.internal.corp/internal_pkg-1.0.0.whl",
            "-e ./local_plugin",
        ]
    )

    deps = parse_dependency_manifest("requirements/prod.txt", content)
    by_name = {d.normalized_name: d for d in deps}

    assert set(by_name) == {"requests", "urllib3", "fastapi", "internal-pkg"}
    assert by_name["requests"].version == "2.31.0"
    assert by_name["requests"].pinned is True
    assert by_name["requests"].queryable_in_osv is True
    assert by_name["requests"].purl == "pkg:pypi/requests@2.31.0"

    assert by_name["urllib3"].version == "1.26.5"
    assert by_name["urllib3"].queryable_in_osv is True

    assert by_name["fastapi"].pinned is False
    assert by_name["fastapi"].queryable_in_osv is False
    assert by_name["internal-pkg"].queryable_in_osv is False


def test_parse_poetry_and_uv_lock_exclude_local_and_virtual_workspace_packages() -> None:
    poetry_content = """
[[package]]
name = "Jinja2"
version = "3.1.2"
category = "main"

[[package]]
name = "pytest"
version = "8.3.2"
groups = ["dev"]

[[package]]
name = "local-helper"
version = "0.1.0"
[package.source]
type = "directory"
url = "../local-helper"
"""
    poetry_deps = parse_dependency_manifest("poetry.lock", poetry_content)
    p_map = {d.normalized_name: d for d in poetry_deps}
    assert p_map["jinja2"].queryable_in_osv is True
    assert p_map["jinja2"].scope == "runtime"
    assert p_map["pytest"].scope == "dev"
    assert p_map["local-helper"].is_local is True
    assert p_map["local-helper"].queryable_in_osv is False

    uv_content = """
version = 1

[[package]]
name = "openrabbit"
version = "2.2.0"
source = { editable = "." }

[[package]]
name = "httpx"
version = "0.27.2"
source = { registry = "https://pypi.org/simple" }
"""
    uv_deps = parse_dependency_manifest("uv.lock", uv_content)
    uv_map = {d.normalized_name: d for d in uv_deps}
    assert uv_map["openrabbit"].is_local is True
    assert uv_map["openrabbit"].queryable_in_osv is False
    assert uv_map["httpx"].queryable_in_osv is True


def test_parse_npm_pnpm_and_yarn_lockfiles_with_scoped_packages_and_aliases() -> None:
    npm_v3 = json.dumps(
        {
            "name": "web-app",
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "web-app", "version": "1.0.0"},
                "node_modules/@babel/core": {"version": "7.24.0"},
                "node_modules/lodash": {"version": "4.17.20", "dev": True},
                "node_modules/local-ui": {"version": "packages/ui", "link": True},
            },
        },
        indent=2,
    )
    npm_deps = parse_dependency_manifest("web/package-lock.json", npm_v3)
    npm_map = {d.name: d for d in npm_deps}
    assert set(npm_map) == {"@babel/core", "lodash"}
    assert build_purl(npm_map["@babel/core"]) == "pkg:npm/%40babel/core@7.24.0"
    assert npm_map["lodash"].scope == "dev"

    npm_v1 = json.dumps(
        {
            "lockfileVersion": 1,
            "dependencies": {
                "express": {
                    "version": "4.18.2",
                    "dependencies": {
                        "qs": {"version": "6.11.0"},
                    },
                }
            },
        }
    )
    v1_deps = parse_dependency_manifest("package-lock.json", npm_v1)
    assert {(d.name, d.version) for d in v1_deps} == {("express", "4.18.2"), ("qs", "6.11.0")}

    pnpm_yaml = """
lockfileVersion: '6.0'
packages:
  /@vitejs/plugin-react@4.2.1(vite@5.1.4):
    dev: true
  /lodash/4.17.21:
    dev: false
  string-width-cjs@npm:string-width@4.2.3:
    dev: false
"""
    pnpm_deps = parse_dependency_manifest("pnpm-lock.yaml", pnpm_yaml)
    assert {(d.name, d.version) for d in pnpm_deps} == {
        ("@vitejs/plugin-react", "4.2.1"),
        ("lodash", "4.17.21"),
        ("string-width", "4.2.3"),
    }

    yarn_lock = """
# yarn lockfile v1
"@babel/core@^7.24.0":
  version "7.24.4"

"string-width-cjs@npm:string-width@^4.2.0":
  version: 4.2.3

"my-workspace@workspace:packages/core":
  version: 0.0.0-use.local
"""
    yarn_deps = parse_dependency_manifest("yarn.lock", yarn_lock)
    assert {(d.name, d.version) for d in yarn_deps} == {
        ("@babel/core", "7.24.4"),
        ("string-width", "4.2.3"),
    }


def test_parse_go_sum_go_mod_and_cargo_lock_follow_osv_version_conventions() -> None:
    go_sum = "\n".join(
        [
            "github.com/gin-gonic/gin v1.9.0 h1:abc=",
            "github.com/gin-gonic/gin v1.9.0/go.mod h1:def=",
            "github.com/dgrijalva/jwt-go v3.2.0+incompatible h1:xyz=",
        ]
    )
    sum_deps = parse_dependency_manifest("go.sum", go_sum)
    assert len(sum_deps) == 2
    gin = next(d for d in sum_deps if "gin" in d.name)
    assert gin.osv_version == "1.9.0"
    assert gin.purl == "pkg:golang/github.com/gin-gonic/gin@v1.9.0"
    jwt_go = next(d for d in sum_deps if "jwt-go" in d.name)
    assert jwt_go.osv_version == "3.2.0"

    go_mod = """
module github.com/org/service

go 1.22

require (
    golang.org/x/net v0.17.0 // indirect
    github.com/org/internal-sdk v0.1.0
    github.com/old/pkg v1.0.0
)

replace (
    github.com/org/internal-sdk => ../internal-sdk
    github.com/old/pkg => github.com/new/pkg v1.4.2
)
"""
    mod_deps = parse_dependency_manifest("go.mod", go_mod)
    mod_by_name = {d.name: d for d in mod_deps}
    assert mod_by_name["golang.org/x/net"].osv_version == "0.17.0"
    assert mod_by_name["github.com/new/pkg"].osv_version == "1.4.2"
    assert mod_by_name["github.com/org/internal-sdk"].is_local is True
    assert mod_by_name["github.com/org/internal-sdk"].queryable_in_osv is False

    cargo_lock = """
[[package]]
name = "my-app"
version = "0.1.0"

[[package]]
name = "hyper"
version = "0.14.27"
source = "registry+https://github.com/rust-lang/crates.io-index"
"""
    cargo_deps = parse_dependency_manifest("Cargo.lock", cargo_lock)
    cargo_map = {d.name: d for d in cargo_deps}
    assert cargo_map["my-app"].queryable_in_osv is False
    assert cargo_map["hyper"].queryable_in_osv is True
    assert cargo_map["hyper"].purl == "pkg:cargo/hyper@0.14.27"


def test_parse_pom_xml_resolves_properties_managed_versions_and_blocks_xxe() -> None:
    pom = """<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.openrabbit</groupId>
  <artifactId>demo</artifactId>
  <version>1.2.0</version>
  <properties>
    <jackson.version>2.13.4</jackson.version>
    <cycle.a>${cycle.b}</cycle.a>
    <cycle.b>${cycle.a}</cycle.b>
  </properties>
  <dependencyManagement>
    <dependencies>
      <dependency>
        <groupId>org.apache.logging.log4j</groupId>
        <artifactId>log4j-core</artifactId>
        <version>2.14.1</version>
      </dependency>
    </dependencies>
  </dependencyManagement>
  <dependencies>
    <dependency>
      <groupId>com.fasterxml.jackson.core</groupId>
      <artifactId>jackson-databind</artifactId>
      <version>${jackson.version}</version>
    </dependency>
    <dependency>
      <groupId>org.apache.logging.log4j</groupId>
      <artifactId>log4j-core</artifactId>
    </dependency>
    <dependency>
      <groupId>org.example</groupId>
      <artifactId>cyclic-lib</artifactId>
      <version>${cycle.a}</version>
    </dependency>
  </dependencies>
</project>
"""
    deps = parse_dependency_manifest("pom.xml", pom)
    by_name = {d.name: d for d in deps}
    assert by_name["com.fasterxml.jackson.core:jackson-databind"].version == "2.13.4"
    assert (
        by_name["com.fasterxml.jackson.core:jackson-databind"].purl
        == "pkg:maven/com.fasterxml.jackson.core/jackson-databind@2.13.4"
    )
    assert by_name["org.apache.logging.log4j:log4j-core"].version == "2.14.1"
    assert by_name["org.apache.logging.log4j:log4j-core"].line >= 22
    assert by_name["org.example:cyclic-lib"].pinned is False
    assert by_name["org.example:cyclic-lib"].queryable_in_osv is False

    xxe_pom = """<?xml version="1.0"?>
<!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
<project><dependencies/></project>
"""
    with pytest.raises(UnsafeManifestError, match="DOCTYPE or ENTITY"):
        parse_dependency_manifest("pom.xml", xxe_pom)


def test_cvss_v3_base_score_matches_first_org_vectors() -> None:
    assert compute_cvss_v3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H") == 9.8
    assert compute_cvss_v3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H") == 10.0
    assert compute_cvss_v3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:C/C:L/I:L/A:N") == 6.1
    assert compute_cvss_v3_base_score("CVSS:3.1/AV:L/AC:H/PR:H/UI:R/S:U/C:N/I:N/A:N") == 0.0
    assert compute_cvss_v3_base_score("8.4") == 8.4
    assert compute_cvss_v3_base_score("invalid") is None


@pytest.mark.asyncio
async def test_osv_scanner_batches_queries_hydrates_stubs_and_handles_offline_fallback() -> None:
    deps = parse_dependency_manifest(
        "requirements.txt",
        "jinja2==3.1.2\nrequests==2.32.3\n",
    )

    observed_requests: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        observed_requests.append((request.method, request.url.path, body))
        if request.url.path == "/v1/querybatch":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "vulns": [
                                {"id": "GHSA-h75v-3vvj-5mfj", "modified": "2024-05-06T00:00:00Z"}
                            ]
                        },
                        {"vulns": []},
                    ]
                },
            )
        if request.url.path == "/v1/vulns/GHSA-h75v-3vvj-5mfj":
            return httpx.Response(
                200,
                json={
                    "id": "GHSA-h75v-3vvj-5mfj",
                    "aliases": ["CVE-2024-34064"],
                    "summary": "Jinja2 xmlattr filter accepts keys containing non-attribute characters.",
                    "severity": [
                        {
                            "type": "CVSS_V3",
                            "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:C/C:L/I:L/A:N",
                        }
                    ],
                    "database_specific": {"cwe_ids": ["CWE-79"]},
                    "affected": [
                        {
                            "package": {"ecosystem": "PyPI", "name": "Jinja2"},
                            "ranges": [
                                {
                                    "type": "ECOSYSTEM",
                                    "events": [{"introduced": "0"}, {"fixed": "3.1.4"}],
                                }
                            ],
                        }
                    ],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        scanner = OSVScanner(http_client=mock_client)
        report = await scanner.scan(deps)

    assert report.online_query_attempted is True
    assert report.online_query_succeeded is True
    assert report.queried_packages_count == 2
    assert len(report.vulnerabilities) == 1

    vuln = report.vulnerabilities[0]
    assert vuln.advisory.primary_cve == "CVE-2024-34064"
    assert vuln.advisory.cvss_score == 6.1
    assert vuln.advisory.severity == Severity.medium
    assert vuln.advisory.fixed_versions == ("3.1.4",)
    assert vuln.rule.rule_id == "SCA002"

    finding = vuln.to_finding()
    assert "[SCA002]" in finding.title
    assert "CVE-2024-34064" in finding.title
    assert "3.1.4" in finding.suggestion
    assert "CWE-79" in finding.reason
    assert "A06:2021" in finding.reason

    # Verify graceful degradation when network fails while offline rules still fire
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("DNS lookup failed", request=request)

    offline_rule = OfflineAdvisoryRule(
        ecosystem="PyPI",
        package_name="jinja2",
        fixed_before="3.1.4",
        advisory=OSVAdvisory(
            vuln_id="GHSA-offline-1",
            aliases=("CVE-2024-34064",),
            summary="Offline catalog Jinja2 XSS advisory",
            severity=Severity.high,
            cvss_score=7.5,
            fixed_versions=("3.1.4",),
        ),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as offline_client:
        fallback_scanner = OSVScanner(http_client=offline_client, offline_rules=(offline_rule,))
        fallback_report = await fallback_scanner.scan(deps)

    assert fallback_report.online_query_attempted is True
    assert fallback_report.online_query_succeeded is False
    assert len(fallback_report.vulnerabilities) == 1
    assert fallback_report.vulnerabilities[0].rule.rule_id == "SCA001"
    gate = fallback_report.to_tool_run_result()
    assert gate.status == ToolStatus.failed

    # Air-gapped with zero vulnerabilities reports ToolStatus.unavailable (never crashes)
    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as airgap_client:
        airgap_report = await OSVScanner(http_client=airgap_client).scan(deps)
    assert airgap_report.to_tool_run_result().status == ToolStatus.unavailable


@pytest.mark.asyncio
async def test_extract_pr_dependencies_and_sca_gate_do_not_flag_untouched_manifest_entries() -> (
    None
):
    full_pom = """<project>
  <dependencies>
    <dependency>
      <groupId>org.apache.logging.log4j</groupId>
      <artifactId>log4j-core</artifactId>
      <version>2.14.1</version>
    </dependency>
  </dependencies>
  <build>
    <!-- line 11 edited comment only -->
  </build>
</project>
"""
    untouched_pr = SimpleNamespace(
        files=[
            _make_pr_file(
                "pom.xml",
                [(11, "    <!-- updated build comment -->")],
                status="modified",
                source_text=full_pom,
            )
        ]
    )
    assert extract_pr_dependencies(untouched_pr) == []

    # Diff-only PR adding a vulnerable dependency in requirements.txt
    offline_scanner = OSVScanner(
        offline_only=True,
        offline_rules=(
            OfflineAdvisoryRule(
                ecosystem="PyPI",
                package_name="pyyaml",
                fixed_before="5.4.0",
                advisory=OSVAdvisory(
                    vuln_id="PYSEC-2021-142",
                    aliases=("CVE-2020-14343",),
                    summary="Arbitrary code execution in yaml.load",
                    severity=Severity.critical,
                    cvss_score=9.8,
                    fixed_versions=("5.4.0",),
                ),
            ),
        ),
    )
    vuln_pr = SimpleNamespace(files=[_make_pr_file("requirements.txt", [(8, "PyYAML==5.3.1")])])
    gate = await run_sca_osv_gate(vuln_pr, scanner=offline_scanner)
    assert gate.status == ToolStatus.failed
    assert gate.exit_code == 1
    assert gate.diagnostics[0].line == 8
    assert "CVE-2020-14343" in gate.diagnostics[0].message


def test_cyclonedx_and_spdx_sbom_generators_and_workspace_scan(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")
    (tmp_path / "go.sum").write_text(
        "github.com/gin-gonic/gin v1.9.1 h1:4idEAncQnU5cB7BeOkPtxjfCSye0AAm1R0RVIqJ+Jmg=\n",
        encoding="utf-8",
    )

    deps = scan_workspace_manifests(tmp_path)
    assert len(deps) == 2

    scanner_adv = OSVAdvisory(
        vuln_id="GHSA-j8r2-6x86-q33q",
        aliases=("CVE-2023-32681",),
        summary="Unintended leak of Proxy-Authorization header in requests",
        severity=Severity.medium,
        cvss_score=6.1,
        fixed_versions=("2.31.0",),
        cwe_ids=("CWE-200",),
    )
    from security_engine import RULE_SCA_MEDIUM_LOW, DependencyVulnerability

    req_dep = next(d for d in deps if d.ecosystem == "PyPI")
    vuln = DependencyVulnerability(
        dependency=req_dep, advisory=scanner_adv, rule=RULE_SCA_MEDIUM_LOW
    )

    cdx_a = generate_cyclonedx_sbom(
        deps,
        project_name="openrabbit",
        project_version="2.3.0",
        vulnerabilities=(vuln,),
        deterministic=True,
    )
    cdx_b = generate_cyclonedx_sbom(
        deps,
        project_name="openrabbit",
        project_version="2.3.0",
        vulnerabilities=(vuln,),
        deterministic=True,
    )
    assert cdx_a == cdx_b
    assert cdx_a["bomFormat"] == "CycloneDX"
    assert cdx_a["specVersion"] == "1.5"
    comp_refs = {c["bom-ref"] for c in cdx_a["components"]}
    assert "pkg:pypi/requests@2.31.0" in comp_refs
    assert "pkg:golang/github.com/gin-gonic/gin@v1.9.1" in comp_refs
    assert cdx_a["vulnerabilities"][0]["id"] == "GHSA-j8r2-6x86-q33q"
    assert cdx_a["vulnerabilities"][0]["cwes"] == [200]
    assert cdx_a["vulnerabilities"][0]["affects"][0]["ref"] in comp_refs

    spdx = generate_spdx_sbom(
        deps,
        project_name="openrabbit",
        project_version="2.3.0",
        deterministic=True,
    )
    assert spdx["spdxVersion"] == "SPDX-2.3"
    assert len(spdx["packages"]) == 3
    purls = {
        pkg["externalRefs"][0]["referenceLocator"]
        for pkg in spdx["packages"]
        if "externalRefs" in pkg
    }
    assert purls == {
        "pkg:pypi/requests@2.31.0",
        "pkg:golang/github.com/gin-gonic/gin@v1.9.1",
    }


def test_malformed_pom_xml_degrades_gracefully_in_workspace_and_pr_scan(tmp_path: Path) -> None:
    (tmp_path / "pom.xml").write_text("<project><dependencies><unclosed>", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")

    deps = scan_workspace_manifests(tmp_path)
    assert [d.normalized_name for d in deps] == ["requests"]

    broken_pr = SimpleNamespace(
        files=[
            _make_pr_file(
                "pom.xml",
                [(1, "<project><dependencies><unclosed>")],
                status="added",
                source_text="<project><dependencies><unclosed>",
            )
        ]
    )
    assert extract_pr_dependencies(broken_pr) == []


@pytest.mark.asyncio
async def test_sca_regression_fixes_for_pom_properties_go_replace_spdx_and_osv_hydration() -> None:
    # 1. POM property exponential expansion bomb is bounded safely without OOM
    bomb_pom = """<project>
  <properties>
    <p0>1234567890123456</p0>
    <p1>${p0}${p0}${p0}${p0}${p0}${p0}${p0}${p0}</p1>
    <p2>${p1}${p1}${p1}${p1}${p1}${p1}${p1}${p1}</p2>
    <p3>${p2}${p2}${p2}${p2}${p2}${p2}${p2}${p2}</p3>
  </properties>
  <dependencies>
    <dependency>
      <groupId>com.demo</groupId>
      <artifactId>bomb-lib</artifactId>
      <version>${p3}</version>
    </dependency>
  </dependencies>
</project>
"""
    bomb_deps = parse_dependency_manifest("pom.xml", bomb_pom)
    assert len(bomb_deps) == 1
    assert bomb_deps[0].pinned is False
    assert bomb_deps[0].queryable_in_osv is False

    # 2. POM property-only edit far from <dependency> stanza extracts the affected dependency
    far_pom_lines = [
        "<project>",
        "  <properties>",
        "    <jackson.version>2.13.4</jackson.version>",
        "  </properties>",
        *[f"  <!-- spacer line {i} -->" for i in range(25)],
        "  <dependencies>",
        "    <dependency>",
        "      <groupId>com.fasterxml.jackson.core</groupId>",
        "      <artifactId>jackson-databind</artifactId>",
        "      <version>${jackson.version}</version>",
        "    </dependency>",
        "  </dependencies>",
        "</project>",
    ]
    far_pom_pr = SimpleNamespace(
        files=[
            _make_pr_file(
                "pom.xml",
                [(3, "    <jackson.version>2.13.4</jackson.version>")],
                status="modified",
                source_text="\n".join(far_pom_lines),
            )
        ]
    )
    extracted_pom = extract_pr_dependencies(far_pom_pr)
    assert len(extracted_pom) == 1
    assert extracted_pom[0].name == "com.fasterxml.jackson.core:jackson-databind"
    assert extracted_pom[0].version == "2.13.4"
    assert extracted_pom[0].line == 3

    # 3. Modified go.mod require with existing local replace stays local (never queryable)
    go_mod_src = "\n".join(
        [
            "module github.com/org/svc",
            "go 1.22",
            "require github.com/org/internal-sdk v0.2.0",
            "replace github.com/org/internal-sdk => ../internal-sdk",
        ]
    )
    go_mod_pr = SimpleNamespace(
        files=[
            _make_pr_file(
                "go.mod",
                [(3, "require github.com/org/internal-sdk v0.2.0")],
                status="modified",
                source_text=go_mod_src,
            )
        ]
    )
    extracted_go = extract_pr_dependencies(go_mod_pr)
    assert len(extracted_go) == 1
    assert extracted_go[0].is_local is True
    assert extracted_go[0].queryable_in_osv is False

    # 4. Non-contiguous TOML diff lines do not cross-pair name and version across stanzas
    disjoint_toml_pr = SimpleNamespace(
        files=[
            _make_pr_file(
                "poetry.lock",
                [
                    (11, 'name = "safe-pkg"'),
                    (48, 'version = "0.9.1"'),
                ],
                status="modified",
                source_text=None,
            )
        ]
    )
    assert extract_pr_dependencies(disjoint_toml_pr) == []

    # 5. SPDX DEV_DEPENDENCY_OF points from dev package -> root application
    poetry_deps = parse_dependency_manifest(
        "poetry.lock",
        '[[package]]\nname = "pytest"\nversion = "8.3.2"\ngroups = ["dev"]\n',
    )
    spdx = generate_spdx_sbom(poetry_deps, project_name="openrabbit", project_version="2.3.0")
    dev_rel = next(r for r in spdx["relationships"] if r["relationshipType"] == "DEV_DEPENDENCY_OF")
    assert dev_rel["spdxElementId"].startswith("SPDXRef-Package-")
    assert dev_rel["relatedSpdxElement"] == "SPDXRef-Root-openrabbit"

    # 6. OSV hydration failure preserves querybatch stub findings and records warning;
    #    and mismatched querybatch result length marks online_query_succeeded=False
    req_deps = parse_dependency_manifest("requirements.txt", "jinja2==3.1.2\nrequests==2.31.0\n")

    def partial_hydration_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/querybatch":
            return httpx.Response(
                200,
                json={"results": [{"vulns": [{"id": "GHSA-stub-1"}]}, {"vulns": []}]},
            )
        return httpx.Response(503)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(partial_hydration_handler)
    ) as client:
        partial_report = await OSVScanner(http_client=client).scan(req_deps)
    assert len(partial_report.vulnerabilities) == 1
    assert partial_report.vulnerabilities[0].advisory.vuln_id == "GHSA-stub-1"
    assert partial_report.online_query_succeeded is False
    assert partial_report.warning is not None

    def truncated_batch_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [{"vulns": []}]})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(truncated_batch_handler)
    ) as trunc_client:
        trunc_report = await OSVScanner(http_client=trunc_client).scan(req_deps)
    assert trunc_report.online_query_succeeded is False
    assert trunc_report.to_tool_run_result().status == ToolStatus.unavailable


def test_pom_empty_dag_memoization_parent_override_yarn_stanza_npm_v1_tree_and_mixed_runs() -> None:
    # 1. Empty-whitespace POM property DAG completes instantaneously via memoization + step budget
    empty_dag_pom = """<project>
  <properties>
    <e0>   </e0>
    <e1>${e0}${e0}${e0}${e0}${e0}${e0}${e0}${e0}</e1>
    <e2>${e1}${e1}${e1}${e1}${e1}${e1}${e1}${e1}</e2>
    <e3>${e2}${e2}${e2}${e2}${e2}${e2}${e2}${e2}</e3>
    <e4>${e3}${e3}${e3}${e3}${e3}${e3}${e3}${e3}</e4>
    <e5>${e4}${e4}${e4}${e4}${e4}${e4}${e4}${e4}</e5>
    <e6>${e5}${e5}${e5}${e5}${e5}${e5}${e5}${e5}</e6>
  </properties>
  <dependencies>
    <dependency>
      <groupId>com.demo</groupId>
      <artifactId>fast-lib</artifactId>
      <version>1.2.3${e6}</version>
    </dependency>
  </dependencies>
</project>
"""
    dag_deps = parse_dependency_manifest("pom.xml", empty_dag_pom)
    assert len(dag_deps) == 1
    assert dag_deps[0].version == "1.2.3"

    # 2. Project <version>/<groupId> overrides <parent> provenance when changed in PR
    parent_override_pom = "\n".join(
        [
            "<project>",
            "  <parent>",
            "    <groupId>com.parent</groupId>",
            "    <artifactId>parent-pom</artifactId>",
            "    <version>1.0.0</version>",
            "  </parent>",
            "  <groupId>com.child</groupId>",
            "  <artifactId>child-app</artifactId>",
            "  <version>2.4.0</version>",
            "  <dependencies>",
            "    <dependency>",
            "      <groupId>${project.groupId}</groupId>",
            "      <artifactId>shared-core</artifactId>",
            "      <version>${project.version}</version>",
            "    </dependency>",
            "  </dependencies>",
            "</project>",
        ]
    )
    proj_ver_pr = SimpleNamespace(
        files=[
            _make_pr_file(
                "pom.xml",
                [(9, "  <version>2.4.0</version>")],
                status="modified",
                source_text=parent_override_pom,
            )
        ]
    )
    proj_extracted = extract_pr_dependencies(proj_ver_pr)
    assert len(proj_extracted) == 1
    assert proj_extracted[0].name == "com.child:shared-core"
    assert proj_extracted[0].version == "2.4.0"

    # 3. Yarn version-line-only edit is matched via stanza related_lines
    yarn_src = "\n".join(
        [
            '"lodash@^4.17.0":',
            '  version "4.17.20"',
            '  resolved "https://registry.yarnpkg.com/lodash/-/lodash-4.17.20.tgz"',
        ]
    )
    yarn_pr = SimpleNamespace(
        files=[
            _make_pr_file(
                "yarn.lock",
                [(2, '  version "4.17.20"')],
                status="modified",
                source_text=yarn_src,
            )
        ]
    )
    yarn_extracted = extract_pr_dependencies(yarn_pr)
    assert [(d.name, d.version) for d in yarn_extracted] == [("lodash", "4.17.20")]

    # 4. npm v1 nested duplicate package names track distinct JSON tree spans
    npm_v1_nested = "\n".join(
        [
            "{",
            '  "lockfileVersion": 1,',
            '  "dependencies": {',
            '    "qs": {',
            '      "version": "6.11.0"',
            "    },",
            '    "express": {',
            '      "version": "4.18.2",',
            '      "dependencies": {',
            '        "qs": {',
            '          "version": "6.5.2"',
            "        }",
            "      }",
            "    }",
            "  }",
            "}",
        ]
    )
    npm_v1_pr = SimpleNamespace(
        files=[
            _make_pr_file(
                "package-lock.json",
                [(11, '          "version": "6.5.2"')],
                status="modified",
                source_text=npm_v1_nested,
            )
        ]
    )
    v1_extracted = extract_pr_dependencies(npm_v1_pr)
    assert [(d.name, d.version) for d in v1_extracted] == [("qs", "6.5.2")]

    # 5. Diff-only poetry.lock with one full stanza run + one partial name/version run keeps both
    mixed_toml_pr = SimpleNamespace(
        files=[
            _make_pr_file(
                "poetry.lock",
                [
                    (10, "[[package]]"),
                    (11, 'name = "requests"'),
                    (12, 'version = "2.31.0"'),
                    (40, 'name = "urllib3"'),
                    (41, 'version = "1.26.5"'),
                ],
                status="modified",
                source_text=None,
            )
        ]
    )
    mixed_extracted = extract_pr_dependencies(mixed_toml_pr)
    assert {(d.normalized_name, d.version) for d in mixed_extracted} == {
        ("requests", "2.31.0"),
        ("urllib3", "1.26.5"),
    }


def test_npm_v1_package_literally_named_packages_or_dependencies_tracks_version_line() -> None:
    npm_v1_named_packages = "\n".join(
        [
            "{",
            '  "lockfileVersion": 1,',
            '  "dependencies": {',
            '    "packages": {',
            '      "version": "1.0.3"',
            "    },",
            '    "dependencies": {',
            '      "version": "2.1.0"',
            "    }",
            "  }",
            "}",
        ]
    )
    pr_payload = SimpleNamespace(
        files=[
            _make_pr_file(
                "package-lock.json",
                [(5, '      "version": "1.0.3"'), (8, '      "version": "2.1.0"')],
                status="modified",
                source_text=npm_v1_named_packages,
            )
        ]
    )
    extracted = extract_pr_dependencies(pr_payload)
    assert {(d.name, d.version) for d in extracted} == {
        ("packages", "1.0.3"),
        ("dependencies", "2.1.0"),
    }
