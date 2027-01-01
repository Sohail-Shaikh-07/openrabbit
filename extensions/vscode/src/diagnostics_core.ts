/**
 * Pure workspace-contained diagnostic mapping logic (OP-225).
 */

import * as path from "node:path";
import { ExtensionFinding, FindingSeverity } from "./types";

export type DiagnosticLevel = "error" | "warning" | "info";

export interface NormalizedDiagnosticEntry {
  readonly absoluteFilePath: string;
  readonly relativeFilePath: string;
  readonly zeroBasedStartLine: number;
  readonly zeroBasedEndLine: number;
  readonly level: DiagnosticLevel;
  readonly code: string;
  readonly message: string;
  readonly finding: ExtensionFinding;
}

export function severityToDiagnosticLevel(severity: FindingSeverity): DiagnosticLevel {
  if (severity === "critical" || severity === "high") {
    return "error";
  }
  if (severity === "medium") {
    return "warning";
  }
  return "info";
}

export function resolveContainedWorkspacePath(
  workspaceRoot: string,
  repoRelativePath: string
): string | null {
  const cleaned = repoRelativePath.trim().replace(/\\/g, "/").replace(/^\/+/, "");
  if (!cleaned) {
    return null;
  }
  const segments = cleaned.split("/");
  if (segments.some((seg) => seg === "" || seg === "." || seg === "..")) {
    return null;
  }
  const canonicalRoot = path.resolve(workspaceRoot);
  const candidate = path.resolve(canonicalRoot, ...segments);
  const relative = path.relative(canonicalRoot, candidate);
  if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) {
    return null;
  }
  return candidate;
}

export function groupFindingsIntoDiagnostics(
  workspaceRoot: string,
  findings: readonly ExtensionFinding[]
): ReadonlyMap<string, readonly NormalizedDiagnosticEntry[]> {
  const grouped = new Map<string, NormalizedDiagnosticEntry[]>();
  for (const finding of findings) {
    const absPath = resolveContainedWorkspacePath(workspaceRoot, finding.file);
    if (!absPath) {
      continue;
    }
    const endOneBased = finding.line >= 1 ? finding.line : 1;
    const startOneBased =
      finding.startLine && finding.startLine >= 1 && finding.startLine <= endOneBased
        ? finding.startLine
        : endOneBased;

    const code = finding.ruleId ?? finding.id;
    const message = `[${finding.severity.toUpperCase()}] ${finding.title}\n${finding.reason}${
      finding.suggestion ? `\nSuggested fix: ${finding.suggestion}` : ""
    }`;

    const entry: NormalizedDiagnosticEntry = {
      absoluteFilePath: absPath,
      relativeFilePath: finding.file.replace(/\\/g, "/"),
      zeroBasedStartLine: startOneBased - 1,
      zeroBasedEndLine: endOneBased - 1,
      level: severityToDiagnosticLevel(finding.severity),
      code,
      message,
      finding,
    };
    const bucket = grouped.get(absPath) ?? [];
    bucket.push(entry);
    grouped.set(absPath, bucket);
  }
  return grouped;
}
