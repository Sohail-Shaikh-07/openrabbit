/**
 * Unit tests for OpenRabbit VS Code / Cursor / Windsurf Extension core (OP-225).
 */

import assert from "node:assert/strict";
import * as path from "node:path";
import test from "node:test";
import {
  groupFindingsIntoDiagnostics,
  resolveContainedWorkspacePath,
  severityToDiagnosticLevel,
} from "../diagnostics_core";
import {
  buildCliReviewArgs,
  fetchRemotePrFindings,
  runLocalCliReview,
  validateSafeGitRef,
  validateServerBaseUrl,
} from "../runner";
import { buildSidebarTreeModel, buildStatusBarText } from "../sidebar_core";
import { AgentHandoffReportPayload } from "../types";

function sampleHandoffPayload(): AgentHandoffReportPayload {
  return {
    schema_version: "1.0",
    status: "action_required",
    should_continue_loop: true,
    target_kind: "local",
    repo: "Sohail-Shaikh-07/openrabbit",
    pr_number: 0,
    branch: "feature/ide",
    base_ref: "HEAD",
    head_sha: "abcdef123456",
    verification_command: "openrabbit review --local --agent",
    overall_grade: "D",
    quality_gate_passed: false,
    quality_gate_status: "failed",
    failed_gate_conditions: [
      {
        metric: "min_security_grade",
        expected: ">= B",
        actual: "D",
        message: "Security grade D is below required B.",
      },
    ],
    confidence_display: "2/5",
    merge_risk: "high",
    total_tasks: 2,
    blocking_tasks: 1,
    severity_counts: { critical: 1, high: 0, medium: 0, low: 1 },
    tasks: [
      {
        task_id: "OR-FIX-001",
        file: "src/auth.py",
        line: 18,
        severity: "critical",
        category: "security",
        rule_id: "SEC001",
        title: "[SEC001] Hardcoded credential",
        reason: "Detected inline credential in source.",
        suggestion: "```suggestion\ntoken = os.environ['API_TOKEN']\n```",
        confidence: 0.99,
        blocking: true,
        ai_prompt: "In file @src/auth.py around line 18: replace hardcoded credential.",
      },
      {
        task_id: "OR-FIX-002",
        file: "../../etc/passwd",
        line: 1,
        severity: "low",
        category: "style",
        rule_id: null,
        title: "Traversal path test",
        reason: "Should be filtered by workspace containment.",
        suggestion: "Ignore external path.",
        confidence: 0.7,
        blocking: false,
        ai_prompt: "Ignore",
      },
    ],
    tool_failures: [
      {
        tool: "ruff",
        status: "failed",
        file: "src/auth.py",
        line: 2,
        code: "F401",
        message: "unused import",
      },
    ],
    combined_prompt: "# OpenRabbit Agent Handoff (ACTION_REQUIRED)",
  };
}

test("validateSafeGitRef and buildCliReviewArgs block option/range injection", () => {
  assert.equal(validateSafeGitRef("main"), "main");
  assert.equal(validateSafeGitRef("origin/release-2.5"), "origin/release-2.5");
  assert.throws(() => validateSafeGitRef("--upload-pack=evil"), /leading '-'/);
  assert.throws(() => validateSafeGitRef("main..HEAD"), /range, reflog/);
  assert.throws(() => validateSafeGitRef("main branch"), /whitespace/);

  const args = buildCliReviewArgs({
    cliPath: "openrabbit",
    workspaceRoot: "/repo",
    mode: "branch",
    baseBranch: "main",
    minSeverity: "medium",
  });
  assert.deepEqual(args, [
    "review",
    "--branch",
    "main",
    "--agent",
    "--format",
    "json",
    "--workspace",
    "/repo",
    "--min-severity",
    "medium",
  ]);
});

test("runLocalCliReview parses exit-code-4 AgentHandoffReport JSON and extracts patches", async () => {
  const state = await runLocalCliReview(
    {
      cliPath: "openrabbit",
      workspaceRoot: "/workspace/demo",
      mode: "local",
      includeUntracked: false,
    },
    async (_cmd, args) => {
      assert.ok(args.includes("--no-include-untracked"));
      return {
        exitCode: 4,
        stdout: JSON.stringify(sampleHandoffPayload()),
        stderr: "",
      };
    }
  );

  assert.equal(state.overallGrade, "D");
  assert.equal(state.qualityGatePassed, false);
  assert.equal(state.findings.length, 2);
  assert.equal(state.findings[0].replacementPatch, "token = os.environ['API_TOKEN']");
});

test("diagnostics_core enforces workspace root containment and maps severities", async () => {
  const wsRoot = path.resolve("/tmp/openrabbit-ws");
  assert.equal(resolveContainedWorkspacePath(wsRoot, "../../etc/passwd"), null);
  assert.equal(resolveContainedWorkspacePath(wsRoot, "/etc/passwd"), path.join(wsRoot, "etc", "passwd"));
  assert.equal(severityToDiagnosticLevel("critical"), "error");
  assert.equal(severityToDiagnosticLevel("medium"), "warning");
  assert.equal(severityToDiagnosticLevel("low"), "info");

  const state = await runLocalCliReview(
    { cliPath: "openrabbit", workspaceRoot: wsRoot, mode: "local" },
    async () => ({ exitCode: 4, stdout: JSON.stringify(sampleHandoffPayload()), stderr: "" })
  );
  const grouped = groupFindingsIntoDiagnostics(wsRoot, state.findings);
  assert.equal(grouped.size, 1);
  const authPath = path.join(wsRoot, "src", "auth.py");
  const entries = grouped.get(authPath);
  assert.ok(entries);
  assert.equal(entries.length, 1);
  assert.equal(entries[0].zeroBasedStartLine, 17);
  assert.equal(entries[0].code, "SEC001");
});

test("sidebar_core builds Quality Gate summary, file groups, and status bar text", async () => {
  assert.equal(buildStatusBarText(null), "$(shield) OpenRabbit: Ready");
  const placeholder = buildSidebarTreeModel(null);
  assert.equal(placeholder[0].kind, "placeholder");

  const state = await runLocalCliReview(
    { cliPath: "openrabbit", workspaceRoot: "/repo", mode: "local" },
    async () => ({ exitCode: 4, stdout: JSON.stringify(sampleHandoffPayload()), stderr: "" })
  );
  assert.equal(buildStatusBarText(state), "$(error) OpenRabbit: Grade D (2)");
  const nodes = buildSidebarTreeModel(state);
  assert.equal(nodes[0].kind, "summary");
  assert.equal(nodes[1].kind, "conditions-group");
  assert.equal(nodes[1].children.length, 1);
  assert.equal(nodes[2].kind, "file-group");
  assert.equal(nodes[nodes.length - 1].kind, "tools-group");
});

test("validateServerBaseUrl and fetchRemotePrFindings enforce HTTPS and env-only API keys", async () => {
  assert.equal(validateServerBaseUrl("https://review.acme.com/"), "https://review.acme.com");
  assert.equal(validateServerBaseUrl("http://127.0.0.1:8000/"), "http://127.0.0.1:8000");
  assert.throws(() => validateServerBaseUrl("http://review.acme.com"), /must use https/);
  assert.throws(() => validateServerBaseUrl("https://user:pass@review.acme.com"), /credentials/);

  await assert.rejects(
    () =>
      fetchRemotePrFindings({
        serverUrl: "https://review.acme.com",
        repository: "acme/app",
        prNumber: 12,
        apiKeyEnv: "OPENRABBIT_API_KEY",
        env: {},
      }),
    /OPENRABBIT_API_KEY is not set/
  );

  const remoteState = await fetchRemotePrFindings(
    {
      serverUrl: "https://review.acme.com",
      repository: "acme/app",
      prNumber: 12,
      apiKeyEnv: "OPENRABBIT_API_KEY",
      env: { OPENRABBIT_API_KEY: "or_live_test_token" },
    },
    (async (input: string | URL | Request, init?: RequestInit) => {
      assert.equal(String(input), "https://review.acme.com/api/v1/inspector/prs/acme/app/12");
      assert.equal(
        (init?.headers as Record<string, string>).Authorization,
        "Bearer or_live_test_token"
      );
      return new Response(
        JSON.stringify({
          repository: "acme/app",
          pr_number: 12,
          title: "Add feature",
          head_sha: "123456",
          confidence_score: 4,
          findings: [
            {
              finding_id: "f-1",
              file: "src/index.ts",
              line: 9,
              severity: "medium",
              category: "bug",
              title: "Check null return",
              reason: "Possible null dereference.",
              suggestion: "Guard against null.",
              confidence: 0.85,
              resolved: false,
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }) as typeof fetch
  );
  assert.equal(remoteState.source, "server");
  assert.equal(remoteState.overallGrade, "B");
  assert.equal(remoteState.findings.length, 1);
});
