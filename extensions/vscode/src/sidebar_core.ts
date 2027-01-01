/**
 * Pure hierarchical sidebar tree model for OpenRabbit findings & Quality Gates (OP-225).
 */

import { ExtensionFinding, ReviewReportState } from "./types";

export type SidebarNodeKind =
  | "placeholder"
  | "summary"
  | "conditions-group"
  | "condition"
  | "file-group"
  | "finding"
  | "tools-group"
  | "tool-failure";

export interface SidebarNodeModel {
  readonly id: string;
  readonly kind: SidebarNodeKind;
  readonly label: string;
  readonly description?: string;
  readonly tooltip?: string;
  readonly iconId: string;
  readonly collapsible: "none" | "collapsed" | "expanded";
  readonly children: readonly SidebarNodeModel[];
  readonly finding?: ExtensionFinding;
}

export function buildStatusBarText(state: ReviewReportState | null): string {
  if (!state) {
    return "$(shield) OpenRabbit: Ready";
  }
  const icon = state.qualityGatePassed ? "$(pass)" : "$(error)";
  return `${icon} OpenRabbit: Grade ${state.overallGrade} (${state.findings.length})`;
}

export function buildSidebarTreeModel(state: ReviewReportState | null): SidebarNodeModel[] {
  if (!state) {
    return [
      {
        id: "placeholder",
        kind: "placeholder",
        label: "Run OpenRabbit local review to inspect changes",
        description: "--local / --staged / --branch",
        iconId: "info",
        collapsible: "none",
        children: [],
      },
    ];
  }

  const rootNodes: SidebarNodeModel[] = [
    {
      id: "summary",
      kind: "summary",
      label: `Quality Gate: Grade ${state.overallGrade} (${state.qualityGateStatus})`,
      description: `${state.targetLabel} | Confidence ${state.confidenceDisplay}`,
      tooltip: `Repository: ${state.repository}\nMerge Risk: ${state.mergeRisk}`,
      iconId: state.qualityGatePassed ? "pass-filled" : "error",
      collapsible: "none",
      children: [],
    },
  ];

  if (state.failedConditions.length > 0) {
    rootNodes.push({
      id: "failed-conditions",
      kind: "conditions-group",
      label: `Failed Gate Conditions (${state.failedConditions.length})`,
      iconId: "warning",
      collapsible: "expanded",
      children: state.failedConditions.map((cond, idx) => ({
        id: `cond-${idx}`,
        kind: "condition",
        label: `${cond.metric}: ${cond.actual}`,
        description: cond.expected ? `expected ${cond.expected}` : undefined,
        tooltip: cond.message,
        iconId: "Flame",
        collapsible: "none",
        children: [],
      })),
    });
  }

  if (state.findings.length === 0) {
    rootNodes.push({
      id: "clean",
      kind: "placeholder",
      label: "No actionable findings detected",
      description: "Ready to ship",
      iconId: "check",
      collapsible: "none",
      children: [],
    });
  } else {
    const byFile = new Map<string, ExtensionFinding[]>();
    for (const finding of state.findings) {
      const key = finding.file.replace(/\\/g, "/");
      const list = byFile.get(key) ?? [];
      list.push(finding);
      byFile.set(key, list);
    }

    for (const [filePath, items] of byFile.entries()) {
      const hasBlocking = items.some((f) => f.blocking);
      rootNodes.push({
        id: `file:${filePath}`,
        kind: "file-group",
        label: filePath,
        description: `${items.length} ${items.length === 1 ? "finding" : "findings"}`,
        iconId: hasBlocking ? "error" : "file-code",
        collapsible: "expanded",
        children: items.map((finding) => ({
          id: `finding:${finding.id}`,
          kind: "finding",
          label: `[${finding.severity.toUpperCase()}] ${finding.title}`,
          description: finding.line >= 1 ? `L${finding.line}` : undefined,
          tooltip: `${finding.reason}\n\nSuggestion: ${finding.suggestion}`,
          iconId:
            finding.severity === "critical" || finding.severity === "high"
              ? "error"
              : finding.severity === "medium"
                ? "warning"
                : "info",
          collapsible: "none",
          children: [],
          finding,
        })),
      });
    }
  }

  if (state.toolFailures.length > 0) {
    rootNodes.push({
      id: "tool-failures",
      kind: "tools-group",
      label: `Failing Local Quality Tools (${state.toolFailures.length})`,
      iconId: "tools",
      collapsible: "collapsed",
      children: state.toolFailures.map((tf, idx) => ({
        id: `tool-${idx}`,
        kind: "tool-failure",
        label: `${tf.tool}: ${tf.message}`,
        description: tf.file ? `${tf.file}${tf.line >= 1 ? `:${tf.line}` : ""}` : tf.status,
        iconId: "error",
        collapsible: "none",
        children: [],
      })),
    });
  }

  return rootNodes;
}
