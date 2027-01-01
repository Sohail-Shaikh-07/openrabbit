/**
 * Secure local OpenRabbit CLI and remote Server execution client (OP-225).
 *
 * Uses `child_process.execFile` with `shell: false` exclusively and validates
 * Git references and server URLs before execution.
 */

import { execFile } from "node:child_process";
import {
  AgentHandoffReportPayload,
  ExtensionFinding,
  FindingSeverity,
  LocalReviewMode,
  RemoteInspectorReportPayload,
  ReviewReportState,
} from "./types";

const MAX_CLI_STDOUT_BYTES = 8 * 1024 * 1024;
const DEFAULT_CLI_TIMEOUT_MS = 180_000;
const ENV_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]{0,127}$/;
const REPO_SLUG_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const RULE_ID_RE = /\[((?:SEC|SCA|IAC|HLTH)\d{3})\]/;

export interface LocalCliReviewOptions {
  readonly cliPath: string;
  readonly workspaceRoot: string;
  readonly mode: LocalReviewMode;
  readonly baseBranch?: string;
  readonly minSeverity?: FindingSeverity;
  readonly includeUntracked?: boolean;
  readonly timeoutMs?: number;
}

export interface ExecFileResult {
  readonly exitCode: number;
  readonly stdout: string;
  readonly stderr: string;
}

export type ExecFileExecutor = (
  command: string,
  args: readonly string[],
  cwd: string,
  timeoutMs: number
) => Promise<ExecFileResult>;

export interface RemotePrFetchOptions {
  readonly serverUrl: string;
  readonly repository: string;
  readonly prNumber: number;
  readonly apiKeyEnv: string;
  readonly env?: Readonly<Record<string, string | undefined>>;
}

export function validateSafeGitRef(rawRef: string): string {
  const cleaned = rawRef.trim();
  if (!cleaned || cleaned.length > 256) {
    throw new Error("Git base reference must be between 1 and 256 characters.");
  }
  if (cleaned.startsWith("-")) {
    throw new Error(`Unsafe Git base reference '${rawRef}': leading '-' is forbidden.`);
  }
  if (
    cleaned.includes("..") ||
    cleaned.includes("@{") ||
    cleaned.includes("\\") ||
    cleaned.includes(":")
  ) {
    throw new Error(
      `Unsafe Git base reference '${rawRef}': range, reflog, and pathspec syntax are forbidden.`
    );
  }
  for (let i = 0; i < cleaned.length; i += 1) {
    const code = cleaned.charCodeAt(i);
    if (code <= 32 || code === 127) {
      throw new Error("Git base reference cannot contain whitespace or control characters.");
    }
  }
  return cleaned;
}

export function validateServerBaseUrl(rawUrl: string): string {
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    throw new Error("OpenRabbit serverUrl is empty.");
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(`Invalid OpenRabbit serverUrl: '${rawUrl}'.`);
  }
  if (parsed.username || parsed.password) {
    throw new Error("OpenRabbit serverUrl must not embed credentials.");
  }
  const host = parsed.hostname.toLowerCase();
  const isLocalLoopback = host === "127.0.0.1" || host === "localhost" || host === "::1";
  if (parsed.protocol !== "https:" && !(parsed.protocol === "http:" && isLocalLoopback)) {
    throw new Error(
      "OpenRabbit serverUrl must use https:// (http:// is permitted only for localhost)."
    );
  }
  return trimmed.replace(/\/+$/, "");
}

export function buildCliReviewArgs(options: LocalCliReviewOptions): string[] {
  const args: string[] = ["review"];
  if (options.mode === "staged") {
    args.push("--staged");
  } else if (options.mode === "branch") {
    const safeBase = validateSafeGitRef(options.baseBranch ?? "main");
    args.push("--branch", safeBase);
  } else {
    args.push("--local");
    if (options.includeUntracked === false) {
      args.push("--no-include-untracked");
    }
  }
  args.push("--agent", "--format", "json", "--workspace", options.workspaceRoot);
  if (options.minSeverity) {
    args.push("--min-severity", options.minSeverity);
  }
  return args;
}

export const defaultExecFileExecutor: ExecFileExecutor = (
  command: string,
  args: readonly string[],
  cwd: string,
  timeoutMs: number
): Promise<ExecFileResult> =>
  new Promise((resolve, reject) => {
    execFile(
      command,
      [...args],
      {
        cwd,
        shell: false,
        windowsHide: true,
        maxBuffer: MAX_CLI_STDOUT_BYTES,
        timeout: timeoutMs,
      },
      (error, stdout, stderr) => {
        if (!error) {
          resolve({ exitCode: 0, stdout, stderr });
          return;
        }
        const numericCode =
          typeof (error as NodeJS.ErrnoException & { code?: unknown }).code === "number"
            ? Number((error as { code?: number }).code)
            : null;
        if (numericCode === 4 && stdout.trim().startsWith("{")) {
          // Exit code 4 = FINDINGS_DETECTED; JSON report is valid on stdout.
          resolve({ exitCode: 4, stdout, stderr });
          return;
        }
        const detail = stderr.trim() || error.message;
        reject(new Error(`OpenRabbit CLI failed: ${detail}`));
      }
    );
  });

function extractReplacementPatch(suggestion: string, explicitFix?: string): string | null {
  if (explicitFix && explicitFix.trim().length > 0) {
    return explicitFix.replace(/\r\n/g, "\n");
  }
  const fenceMatch = /```(?:suggestion|[a-zA-Z0-9_-]*)\r?\n([\s\S]*?)\r?\n```/.exec(suggestion);
  if (fenceMatch && fenceMatch[1].trim().length > 0) {
    return fenceMatch[1].replace(/\r\n/g, "\n");
  }
  return null;
}

export function normalizeCliHandoffReport(report: AgentHandoffReportPayload): ReviewReportState {
  const findings: ExtensionFinding[] = report.tasks.map((task) => ({
    id: task.task_id,
    file: task.file,
    line: Math.max(0, task.line),
    startLine: task.start_line ?? null,
    severity: task.severity,
    category: task.category,
    ruleId: task.rule_id,
    title: task.title,
    reason: task.reason,
    suggestion: task.suggestion,
    replacementPatch: extractReplacementPatch(task.suggestion, task.fix),
    blocking: task.blocking,
    aiPrompt: task.ai_prompt,
  }));

  const targetLabel =
    report.target_kind === "pull_request"
      ? `PR #${report.pr_number}`
      : `${report.target_kind}${report.branch ? ` (${report.branch})` : ""}`;

  return {
    source: "cli",
    targetLabel,
    repository: report.repo,
    overallGrade: report.overall_grade || "A",
    qualityGatePassed: report.quality_gate_passed,
    qualityGateStatus: report.quality_gate_status || "passed",
    confidenceDisplay: report.confidence_display || "5/5",
    mergeRisk: report.merge_risk || "minimal",
    failedConditions: report.failed_gate_conditions ?? [],
    findings,
    toolFailures: report.tool_failures ?? [],
    combinedPrompt: report.combined_prompt || "",
  };
}

export async function runLocalCliReview(
  options: LocalCliReviewOptions,
  executor: ExecFileExecutor = defaultExecFileExecutor
): Promise<ReviewReportState> {
  const cliCommand = options.cliPath.trim() || "openrabbit";
  const args = buildCliReviewArgs(options);
  const result = await executor(
    cliCommand,
    args,
    options.workspaceRoot,
    options.timeoutMs ?? DEFAULT_CLI_TIMEOUT_MS
  );
  let parsed: AgentHandoffReportPayload;
  try {
    parsed = JSON.parse(result.stdout) as AgentHandoffReportPayload;
  } catch {
    throw new Error("OpenRabbit CLI returned malformed JSON output.");
  }
  if (!parsed || typeof parsed !== "object" || !Array.isArray(parsed.tasks)) {
    throw new Error("OpenRabbit CLI output did not match AgentHandoffReport schema.");
  }
  return normalizeCliHandoffReport(parsed);
}

export async function fetchRemotePrFindings(
  options: RemotePrFetchOptions,
  fetchImpl: typeof fetch = fetch
): Promise<ReviewReportState> {
  const baseUrl = validateServerBaseUrl(options.serverUrl);
  const slug = options.repository.trim();
  if (!REPO_SLUG_RE.test(slug)) {
    throw new Error("Repository must be in 'owner/repo' format.");
  }
  if (!Number.isInteger(options.prNumber) || options.prNumber < 1) {
    throw new Error("Pull request number must be a positive integer.");
  }
  const envName = options.apiKeyEnv.trim();
  if (!ENV_NAME_RE.test(envName)) {
    throw new Error(
      "openrabbit.apiKeyEnv must be an environment variable identifier (e.g. OPENRABBIT_API_KEY)."
    );
  }
  const envSource = options.env ?? process.env;
  const apiKey = (envSource[envName] ?? "").trim();
  if (!apiKey) {
    throw new Error(`Environment variable ${envName} is not set.`);
  }

  const [owner, repo] = slug.split("/", 2);
  const endpoint = `${baseUrl}/api/v1/inspector/prs/${encodeURIComponent(
    owner
  )}/${encodeURIComponent(repo)}/${options.prNumber}`;

  const response = await fetchImpl(endpoint, {
    method: "GET",
    headers: {
      Accept: "application/json",
      Authorization: `Bearer ${apiKey}`,
    },
    redirect: "error",
  });
  if (!response.ok) {
    throw new Error(`OpenRabbit Server returned HTTP ${response.status}.`);
  }
  const payload = (await response.json()) as RemoteInspectorReportPayload;
  const unresolved = (payload.findings ?? []).filter((item) => !item.resolved);
  const findings: ExtensionFinding[] = unresolved.map((item) => {
    const ruleMatch = RULE_ID_RE.exec(item.title);
    const blocking = item.severity === "critical" || item.severity === "high";
    return {
      id: item.finding_id,
      file: item.file,
      line: Math.max(0, item.line),
      startLine: item.start_line ?? null,
      severity: item.severity,
      category: item.category,
      ruleId: ruleMatch ? ruleMatch[1] : null,
      title: item.title,
      reason: item.reason,
      suggestion: item.suggestion,
      replacementPatch: extractReplacementPatch(item.suggestion, item.fix),
      blocking,
      aiPrompt:
        item.ai_prompt ??
        `In file @${item.file} around line ${item.line}:\n\n${item.title}: ${item.reason}\n\nSuggested fix: ${item.suggestion}`,
    };
  });

  const hasBlocking = findings.some((f) => f.blocking);
  const grade = hasBlocking ? "D" : findings.length > 0 ? "B" : "A";
  return {
    source: "server",
    targetLabel: `PR #${payload.pr_number}`,
    repository: payload.repository,
    overallGrade: grade,
    qualityGatePassed: !hasBlocking,
    qualityGateStatus: hasBlocking ? "failed" : "passed",
    confidenceDisplay: `${payload.confidence_score ?? 5}/5`,
    mergeRisk: hasBlocking ? "high" : findings.length > 0 ? "low" : "minimal",
    failedConditions: [],
    findings,
    toolFailures: [],
    combinedPrompt: findings.map((f) => f.aiPrompt).join("\n\n---\n\n"),
  };
}
