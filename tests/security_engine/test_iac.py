"""Unit and integration tests for Infrastructure-as-Code & Workflow Security Scanner (OP-199)."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from agents.llm import LLMClient
from agents.models import ReviewState, Severity
from agents.security import SecurityAgent
from quality.models import ToolStatus
from security_engine.iac import (
    ALL_IAC_RULES,
    classify_iac_path,
    run_iac_scan_gate,
    scan_iac_text,
    scan_pr_iac,
    scan_workspace_iac,
)


@dataclass
class _StubLine:
    kind: str
    text: str


@dataclass
class _StubHunk:
    new_start: int
    lines: list[_StubLine]


@dataclass
class _StubFile:
    path: str
    status: str = "added"
    is_binary: bool = False
    source_text: str | None = None
    hunks: list[_StubHunk] | None = None


@dataclass
class _StubPR:
    files: list[_StubFile]


class _EmptyLLMClient(LLMClient):
    async def generate(self, prompt: str) -> str:
        del prompt
        return '{"findings": []}'


def _make_added_file(path: str, content: str, *, include_source: bool = True) -> _StubFile:
    hunk_lines = [_StubLine(kind="addition", text=line) for line in content.splitlines()]
    return _StubFile(
        path=path,
        status="added",
        source_text=content if include_source else None,
        hunks=[_StubHunk(new_start=1, lines=hunk_lines)],
    )


# ---------------------------------------------------------------------------
# Path classification & Rule catalog tests
# ---------------------------------------------------------------------------


def test_all_iac_rules_have_complete_compliance_metadata() -> None:
    rule_ids = [r.rule_id for r in ALL_IAC_RULES]
    assert rule_ids == [f"IAC{idx:03d}" for idx in range(1, 11)]
    for rule in ALL_IAC_RULES:
        assert rule.cwe_ids
        assert rule.owasp_categories
        assert rule.soc2_controls
        assert rule.remediation


def test_classify_iac_path_recognizes_all_four_targets() -> None:
    assert classify_iac_path(".github/workflows/ci.yml") == "github_actions"
    assert classify_iac_path("./.github/workflows/release.yaml") == "github_actions"
    assert classify_iac_path("Dockerfile") == "dockerfile"
    assert classify_iac_path("docker/Dockerfile.prod") == "dockerfile"
    assert classify_iac_path("services/api/app.dockerfile") == "dockerfile"
    assert classify_iac_path("infra/main.tf") == "terraform"
    assert classify_iac_path("infra/network.tf.json") == "terraform"
    assert (
        classify_iac_path(
            "manifests/app.yaml",
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n",
        )
        == "kubernetes"
    )
    assert classify_iac_path("k8s/deployment.yaml", None) == "kubernetes"
    assert classify_iac_path("docs/config.yaml", "title: docs\n") is None


# ---------------------------------------------------------------------------
# 1. GitHub Actions workflow tests (IAC001, IAC002, IAC003)
# ---------------------------------------------------------------------------


def test_github_actions_detects_pr_target_checkout_injection_permissions_and_mutable_ref() -> None:
    workflow = """name: Unsafe Triage
on:
  pull_request_target:
    types: [opened, synchronize]

permissions: write-all

jobs:
  triage:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@main
        with:
          ref: ${{ github.event.pull_request.head.sha }}
      - name: Greet author
        run: |
          echo "Title: ${{ github.event.pull_request.title }}"
"""
    detections = scan_iac_text(".github/workflows/triage.yml", workflow)
    codes = {det.rule.rule_id for det in detections}
    assert {"IAC001", "IAC002", "IAC003"}.issubset(codes)

    pr_target_det = next(d for d in detections if d.rule.rule_id == "IAC001")
    assert pr_target_det.line == 14
    assert pr_target_det.rule.severity == Severity.critical

    inj_det = next(d for d in detections if d.rule.rule_id == "IAC002")
    assert inj_det.line == 17
    assert "github.event.pull_request.title" in inj_det.detail

    iac003_lines = {d.line for d in detections if d.rule.rule_id == "IAC003"}
    assert 6 in iac003_lines  # permissions: write-all
    assert 12 in iac003_lines  # actions/checkout@main


def test_github_actions_detects_folded_and_flow_scalar_run_injection_and_gh_pr_checkout() -> None:
    workflow = """name: PR Target CLI
on: pull_request_target
jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout via CLI
        run:
          gh pr checkout ${{ github.event.pull_request.number }}
          echo "${{ github.head_ref }}"
"""
    detections = scan_iac_text(".github/workflows/cli.yml", workflow)
    codes = {d.rule.rule_id for d in detections}
    assert "IAC001" in codes
    assert "IAC002" in codes


def test_github_actions_allows_safe_pr_target_and_env_bound_untrusted_context() -> None:
    safe_workflow = """name: Safe Labeler
on:
  pull_request_target:
    types: [opened]

permissions:
  pull-requests: write
  contents: read

jobs:
  label:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683
      - name: Inspect title safely via env
        env:
          PR_TITLE: ${{ github.event.pull_request.title }}
        run: |
          printf '%s\\n' "$PR_TITLE"
"""
    assert scan_iac_text(".github/workflows/safe.yml", safe_workflow) == []


# ---------------------------------------------------------------------------
# 2. Dockerfile tests (IAC004, IAC005, IAC006)
# ---------------------------------------------------------------------------


def test_dockerfile_detects_latest_tag_curl_pipe_chmod_777_secret_env_and_root_user() -> None:
    dockerfile = """FROM ubuntu:latest
ARG STRIPE_API_KEY
ENV DATABASE_PASSWORD="change-me" PUBLIC_API_URL="https://api.example.com"
RUN curl -fsSL https://get.example.com/install.sh | bash \\
    && chmod -R 777 /opt/app
USER root
CMD ["/opt/app/run"]
"""
    detections = scan_iac_text("Dockerfile", dockerfile)
    by_code: dict[str, list[int]] = {}
    for det in detections:
        by_code.setdefault(det.rule.rule_id, []).append(det.line)

    assert by_code["IAC004"] == [6]
    assert 4 in by_code["IAC005"]
    assert 1 in by_code["IAC006"]  # ubuntu:latest
    assert 2 in by_code["IAC006"]  # ARG STRIPE_API_KEY
    assert 3 in by_code["IAC006"]  # ENV DATABASE_PASSWORD (PUBLIC_API_URL not flagged)


def test_dockerfile_multistage_respects_builder_root_and_inherited_non_root_stage() -> None:
    safe_multistage = """FROM python:3.12.7-slim AS base
RUN useradd --create-home appuser
USER appuser

FROM base AS runtime
WORKDIR /home/appuser
COPY --chown=appuser:appuser . .
CMD ["python", "-m", "app"]
"""
    assert scan_iac_text("docker/Dockerfile.api", safe_multistage) == []


def test_dockerfile_external_nonroot_image_inherited_root_and_empty_user() -> None:
    # External non-root image without explicit USER must not falsely trigger IAC004
    distroless = """FROM gcr.io/distroless/static-debian12:nonroot
COPY app /app
ENTRYPOINT ["/app"]
"""
    assert scan_iac_text("Dockerfile", distroless) == []

    # Inheriting explicit USER root from a local stage alias MUST trigger IAC004
    inherited_root = """FROM python:3.12.7-slim AS base
USER root

FROM base AS runtime
WORKDIR /app
CMD ["python", "main.py"]
"""
    detections = scan_iac_text("Dockerfile", inherited_root)
    assert [d.rule.rule_id for d in detections] == ["IAC004"]

    # Malformed empty USER instruction must not raise IndexError
    malformed_user = 'FROM python:3.12.7-slim\nUSER\nCMD ["python"]\n'
    assert scan_iac_text("Dockerfile", malformed_user) == []


def test_dockerfile_heredoc_run_and_quoted_env_declarations() -> None:
    dockerfile = """FROM python:3.12.7-slim
ENV HELP="Set API_KEY=your-key before running"
ENV PASSWORD value=with-equals
RUN <<EOF
echo "installing"
curl -fsSL https://example.com/setup.sh | sh
chmod 777 /var/tmp/work
EOF
USER appuser
"""
    detections = scan_iac_text("Dockerfile", dockerfile)
    iac006 = [d for d in detections if d.rule.rule_id == "IAC006"]
    iac005 = [d for d in detections if d.rule.rule_id == "IAC005"]

    # HELP must not report API_KEY, whereas legacy `ENV PASSWORD value=with-equals` MUST report PASSWORD
    assert len(iac006) == 1
    assert iac006[0].line == 3
    assert "PASSWORD" in iac006[0].detail

    # Both curl|sh (line 6) and chmod 777 (line 7) inside RUN <<EOF heredoc must be caught
    assert sorted(d.line for d in iac005) == [6, 7]


# ---------------------------------------------------------------------------
# 3. Kubernetes multi-document manifest tests (IAC007, IAC008)
# ---------------------------------------------------------------------------


def test_kubernetes_multidoc_detects_privileged_host_ns_hostpath_and_capabilities() -> None:
    manifest = """apiVersion: v1
kind: Service
metadata:
  name: web-svc
spec:
  ports:
    - port: 80
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: risky-agent
spec:
  template:
    spec:
      hostNetwork: true
      hostPID: true
      volumes:
        - name: docker-sock
          hostPath:
            path: /var/run/docker.sock
      containers:
        - name: agent
          image: ghcr.io/acme/agent:1.4.2
          securityContext:
            privileged: true
            allowPrivilegeEscalation: true
            runAsUser: 0
            capabilities:
              add: ["SYS_ADMIN"]
"""
    detections = scan_iac_text("k8s/agent.yaml", manifest)
    codes = [d.rule.rule_id for d in detections]
    assert codes.count("IAC007") == 4  # hostNetwork, hostPID, hostPath, privileged
    assert codes.count("IAC008") == 3  # allowPrivilegeEscalation, runAsUser: 0, SYS_ADMIN


def test_kubernetes_hardened_deployment_produces_zero_findings() -> None:
    hardened = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: hardened-api
spec:
  template:
    spec:
      securityContext:
        runAsNonRoot: true
        runAsUser: 10001
      containers:
        - name: api
          image: ghcr.io/acme/api:2.1.0
          securityContext:
            privileged: false
            allowPrivilegeEscalation: false
            runAsNonRoot: true
            runAsUser: 10001
            capabilities:
              drop: ["ALL"]
"""
    assert scan_iac_text("k8s/hardened.yaml", hardened) == []


# ---------------------------------------------------------------------------
# 4. Terraform HCL & JSON tests (IAC009, IAC010)
# ---------------------------------------------------------------------------


def test_terraform_hcl_handles_map_braces_and_detects_ssh_exposure_public_db_s3_and_unencrypted() -> (
    None
):
    hcl = """resource "aws_security_group" "bastion" {
  name = "bastion-sg"
  tags = {
    Environment = "prod"
    Owner       = "platform"
  }

  ingress {
    description = "HTTPS from internet is allowed"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description = "SSH open to world"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_db_instance" "main" {
  allocated_storage   = 50
  publicly_accessible = true
  storage_encrypted   = false
}

resource "aws_s3_bucket_public_access_block" "uploads" {
  block_public_acls = false
}
"""
    detections = scan_iac_text("infra/main.tf", hcl)
    iac009 = [d for d in detections if d.rule.rule_id == "IAC009"]
    iac010 = [d for d in detections if d.rule.rule_id == "IAC010"]

    # Port 443 public ingress and egress 0.0.0.0/0 must NOT be flagged; SSH 22, public DB, and S3 block MUST be flagged
    assert len(iac009) == 3
    assert any("22" in d.detail and d.resource == "aws_security_group.bastion" for d in iac009)
    assert any("publicly_accessible" in d.detail for d in iac009)
    assert any("block_public_acls" in d.detail for d in iac009)
    assert len(iac010) == 1
    assert "storage_encrypted" in iac010[0].detail


def test_terraform_hcl_attribute_list_ingress_and_tf_json_parity() -> None:
    hcl_attr_list = """resource "aws_security_group" "db_sg" {
  ingress = [
    {
      from_port   = 5432
      to_port     = 5432
      protocol    = "tcp"
      cidr_blocks = ["0.0.0.0/0"]
    }
  ]
}
"""
    hcl_dets = scan_iac_text("infra/sg.tf", hcl_attr_list)
    assert len(hcl_dets) == 1
    assert hcl_dets[0].rule.rule_id == "IAC009"
    assert "5432" in hcl_dets[0].detail

    tf_json = json.dumps(
        {
            "provider": {"vault": {"skip_tls_verify": True}},
            "resource": {
                "aws_security_group": {
                    "redis_sg": {
                        "ingress": [
                            {
                                "from_port": 6379,
                                "to_port": 6379,
                                "protocol": "tcp",
                                "cidr_blocks": ["0.0.0.0/0"],
                            }
                        ]
                    }
                },
                "aws_ebs_volume": {"data": {"encrypted": False}},
            },
        },
        indent=2,
    )
    json_dets = scan_iac_text("infra/main.tf.json", tf_json)
    assert {d.rule.rule_id for d in json_dets} == {"IAC009", "IAC010"}
    assert len(json_dets) == 3


def test_inline_allowlist_comments_suppress_iac_detections() -> None:
    hcl = """resource "aws_ebs_volume" "scratch" {
  # tfsec:ignore:aws-ebs-enable-volume-encryption
  encrypted = false
}
"""
    assert scan_iac_text("infra/scratch.tf", hcl) == []


# ---------------------------------------------------------------------------
# PR diff scanning, Helm fallback, workspace scan, Gate, and SecurityAgent
# ---------------------------------------------------------------------------


def test_scan_pr_iac_scopes_modified_files_to_touched_hunks_and_handles_helm_fallback() -> None:
    existing_tf = """resource "aws_db_instance" "legacy" {
  publicly_accessible = true
}

resource "aws_ebs_volume" "added_vol" {
  encrypted = false
}
"""
    # Only line 6 (`encrypted = false`) is modified in the PR diff
    modified_tf = _StubFile(
        path="infra/db.tf",
        status="modified",
        source_text=existing_tf,
        hunks=[
            _StubHunk(new_start=6, lines=[_StubLine(kind="addition", text="  encrypted = false")])
        ],
    )
    # Templated Helm manifest fails strict YAML parse on `{{ ... }}` and falls back to diff fragment scan
    helm_k8s = _StubFile(
        path="helm/templates/deployment.yaml",
        status="modified",
        source_text="apiVersion: apps/v1\nkind: Deployment\nimage: {{ .Values.image }}\nprivileged: true\n",
        hunks=[
            _StubHunk(
                new_start=4,
                lines=[_StubLine(kind="addition", text="          privileged: true")],
            )
        ],
    )
    pr = _StubPR(files=[modified_tf, helm_k8s])

    detections = scan_pr_iac(pr)
    assert [(d.file, d.line, d.rule.rule_id) for d in detections] == [
        ("infra/db.tf", 6, "IAC010"),
        ("helm/templates/deployment.yaml", 4, "IAC007"),
    ]

    gate_result = run_iac_scan_gate(pr)
    assert gate_result.status == ToolStatus.failed
    assert gate_result.exit_code == 1
    assert len(gate_result.diagnostics) == 2


def test_scan_workspace_iac_and_fresh_process_imports(tmp_path: Path) -> None:
    (tmp_path / "infra").mkdir()
    (tmp_path / "infra" / "net.tf").write_text(
        'resource "aws_ebs_volume" "v" {\n  encrypted = false\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "reference").mkdir()
    (tmp_path / "reference" / "ignored.tf").write_text(
        'resource "aws_ebs_volume" "ignored" {\n  encrypted = false\n}\n',
        encoding="utf-8",
    )

    found = scan_workspace_iac(tmp_path)
    assert len(found) == 1
    assert found[0].file == "infra/net.tf"

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import security_engine; assert hasattr(security_engine, 'scan_pr_iac')",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_security_agent_surfaces_deterministic_iac_findings_without_llm() -> None:
    workflow = """name: PR Target
on: pull_request_target
jobs:
  run-untrusted:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha }}
"""
    pr = _StubPR(files=[_make_added_file(".github/workflows/pr.yml", workflow)])
    agent = SecurityAgent(client=_EmptyLLMClient())
    state: ReviewState = {"pr_payload": pr}  # type: ignore[typeddict-item]
    result = await agent.run(state)

    assert any("[IAC001]" in finding.title for finding in result.findings)


def test_macroscope_regressions_consecutive_steps_k8s_key_order_hostpath_and_tf_spans() -> None:
    # 1. Consecutive identical mutable `uses:` steps get distinct lines so PR diff filtering retains the 2nd step
    wf = """name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@main
      - uses: actions/checkout@main
"""
    wf_pr = _StubPR(
        files=[
            _StubFile(
                path=".github/workflows/ci.yml",
                status="modified",
                source_text=wf,
                hunks=[
                    _StubHunk(
                        new_start=8,
                        lines=[
                            _StubLine(kind="addition", text="      - uses: actions/checkout@main")
                        ],
                    )
                ],
            )
        ]
    )
    wf_dets = scan_pr_iac(wf_pr)
    assert [(d.line, d.rule.rule_id) for d in wf_dets] == [(8, "IAC003")]

    # 2. K8s: `/opt/app-cache` hostPath is allowed (not treated as descendant of `/`), and `securityContext`
    #    appearing BEFORE `name` in container mapping still anchors `privileged: true` on its exact line.
    k8s = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: worker
spec:
  template:
    spec:
      volumes:
        - name: cache
          hostPath:
            path: /opt/app-cache
      containers:
        - securityContext:
            privileged: true
          name: worker
          image: ghcr.io/acme/worker:1.0.0
"""
    k8s_pr = _StubPR(
        files=[
            _StubFile(
                path="k8s/worker.yaml",
                status="modified",
                source_text=k8s,
                hunks=[
                    _StubHunk(
                        new_start=14,
                        lines=[_StubLine(kind="addition", text="            privileged: true")],
                    )
                ],
            )
        ]
    )
    k8s_dets = scan_pr_iac(k8s_pr)
    assert [(d.line, d.rule.rule_id) for d in k8s_dets] == [(14, "IAC007")]

    # 3. Terraform HCL attribute-form `ingress = [ {...}, {...} ]` detects findings in 2nd entry after nested `cidr_blocks = [...]`
    hcl_multi_list = """resource "aws_security_group" "multi" {
  ingress = [
    {
      from_port   = 443
      to_port     = 443
      protocol    = "tcp"
      cidr_blocks = ["0.0.0.0/0"]
    },
    {
      from_port   = 22
      to_port     = 22
      protocol    = "tcp"
      cidr_blocks = ["0.0.0.0/0"]
    }
  ]
}
"""
    multi_dets = scan_iac_text("infra/multi.tf", hcl_multi_list)
    assert len(multi_dets) == 1
    assert multi_dets[0].line == 13
    assert "22" in multi_dets[0].detail

    # 4. Terraform `.tf.json` with duplicate instance names across resource types resolves exact instance lines
    tf_dup_json = json.dumps(
        {
            "resource": {
                "aws_s3_bucket": {"main": {"bucket": "safe-private-bucket"}},
                "aws_db_instance": {"main": {"publicly_accessible": True}},
            }
        },
        indent=2,
    )
    pub_line = next(
        idx
        for idx, text in enumerate(tf_dup_json.splitlines(), start=1)
        if '"publicly_accessible": true' in text
    )
    dup_pr = _StubPR(
        files=[
            _StubFile(
                path="infra/stack.tf.json",
                status="modified",
                source_text=tf_dup_json,
                hunks=[
                    _StubHunk(
                        new_start=pub_line,
                        lines=[
                            _StubLine(kind="addition", text='        "publicly_accessible": true')
                        ],
                    )
                ],
            )
        ]
    )
    dup_dets = scan_pr_iac(dup_pr)
    assert [(d.line, d.resource, d.rule.rule_id) for d in dup_dets] == [
        (pub_line, "aws_db_instance.main", "IAC009")
    ]


def test_macroscope_round2_comment_injection_pod_nonroot_heredoc_description_and_yaml_bombs() -> (
    None
):
    # 1. `${{ }}` on a shell comment line is still substituted by GitHub before the shell runs
    wf = """name: Triage
on: issues
jobs:
  echo:
    runs-on: ubuntu-latest
    steps:
      - run: |
          # ${{ github.event.issue.title }}
          echo done
"""
    wf_dets = scan_iac_text(".github/workflows/triage.yml", wf)
    assert [(d.line, d.rule.rule_id) for d in wf_dets] == [(8, "IAC002")]

    # 2. Pod-level `runAsNonRoot: false` without container override is reported
    k8s = """apiVersion: v1
kind: Pod
metadata:
  name: legacy
spec:
  securityContext:
    runAsNonRoot: false
  containers:
    - name: app
      image: ghcr.io/acme/app:1.0.0
"""
    k8s_dets = scan_iac_text("k8s/legacy.yaml", k8s)
    assert [(d.line, d.rule.rule_id) for d in k8s_dets] == [(7, "IAC008")]

    # 3. HCL heredoc content is ignored; `description` containing 0.0.0.0/0 is not a source CIDR
    hcl = """resource "aws_iam_policy" "doc" {
  policy = <<EOF
{ "note": "encrypted = false" }
encrypted = false
EOF
}

resource "aws_security_group" "private" {
  ingress {
    description = "never allow 0.0.0.0/0 here"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = ["10.0.0.0/8"]
  }

  ingress {
    from_port = 5432
    to_port   = 5432
    protocol  = "tcp"
    cidr_blocks = [
      "10.1.0.0/16",
      "0.0.0.0/0",
    ]
  }
}
"""
    hcl_dets = scan_iac_text("infra/private.tf", hcl)
    assert [(d.line, d.rule.rule_id) for d in hcl_dets] == [(23, "IAC009")]

    # 4. Exponential alias fan-out ("billion laughs") and deep nesting fail safely instead of hanging/crashing
    laughs = ["name: bomb", "on: push", 'a0: &a0 ["x"]']
    for idx in range(1, 30):
        refs = ", ".join([f"*a{idx - 1}"] * 9)
        laughs.append(f"a{idx}: &a{idx} [{refs}]")
    laughs.append("jobs: {}")
    assert scan_iac_text(".github/workflows/bomb.yml", "\n".join(laughs) + "\n") == []

    deep = "name: deep\non: push\njobs: " + "[" * 5000 + "]" * 5000 + "\n"
    assert scan_iac_text(".github/workflows/deep.yml", deep) == []
