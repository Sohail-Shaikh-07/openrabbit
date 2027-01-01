/**
 * Shared typed contracts between OpenRabbit CLI (`--agent --format json`),
 * OpenRabbit Server (`/api/v1/inspector`), and the VS Code / Cursor Extension (OP-225).
 */

export type FindingSeverity = "critical" | "high" | "medium" | "low";
export type LocalReviewMode = "local" | "staged" | "branch";

export interface QualityGateCondition {
  readonly metric: string;
  readonly expected: string;
  readonly actual: string;
  readonly passed?: boolean;
  readonly message: string;
}

export interface AgentHandoffTaskPayload {
  readonly task_id: string;
  readonly file: string;
  readonly line: number;
  readonly start_line?: number | null;
  readonly severity: FindingSeverity;
  readonly category: string;
  readonly rule_id: string | null;
  readonly title: string;
  readonly reason: string;
  readonly suggestion: string;
  readonly fix?: string;
  readonly confidence: number;
  readonly blocking: boolean;
  readonly ai_prompt: string;
}

export interface AgentToolFailurePayload {
  readonly tool: string;
  readonly status: string;
  readonly file: string;
  readonly line: number;
  readonly code: string;
  readonly message: string;
}

export interface AgentHandoffReportPayload {
  readonly schema_version: string;
  readonly status: "clean" | "action_required" | "budget_skipped";
  readonly should_continue_loop: boolean;
  readonly target_kind: string;
  readonly repo: string;
  readonly pr_number: number;
  readonly branch: string;
  readonly base_ref: string;
  readonly head_sha: string;
  readonly verification_command: string;
  readonly overall_grade: string;
  readonly quality_gate_passed: boolean;
  readonly quality_gate_status: string;
  readonly failed_gate_conditions: readonly QualityGateCondition[];
  readonly confidence_display: string;
  readonly merge_risk: string;
  readonly total_tasks: number;
  readonly blocking_tasks: number;
  readonly severity_counts: Readonly<Record<string, number>>;
  readonly tasks: readonly AgentHandoffTaskPayload[];
  readonly tool_failures: readonly AgentToolFailurePayload[];
  readonly combined_prompt: string;
}

export interface RemoteInspectorFindingPayload {
  readonly finding_id: string;
  readonly file: string;
  readonly line: number;
  readonly start_line?: number | null;
  readonly severity: FindingSeverity;
  readonly category: string;
  readonly title: string;
  readonly reason: string;
  readonly suggestion: string;
  readonly fix?: string;
  readonly committable?: boolean;
  readonly confidence: number;
  readonly ai_prompt?: string;
  readonly resolved?: boolean;
}

export interface RemoteInspectorReportPayload {
  readonly repository: string;
  readonly pr_number: number;
  readonly title: string;
  readonly head_sha: string;
  readonly confidence_score: number;
  readonly findings: readonly RemoteInspectorFindingPayload[];
}

export interface ExtensionFinding {
  readonly id: string;
  readonly file: string;
  readonly line: number;
  readonly startLine: number | null;
  readonly severity: FindingSeverity;
  readonly category: string;
  readonly ruleId: string | null;
  readonly title: string;
  readonly reason: string;
  readonly suggestion: string;
  readonly replacementPatch: string | null;
  readonly blocking: boolean;
  readonly aiPrompt: string;
}

export interface ReviewReportState {
  readonly source: "cli" | "server";
  readonly targetLabel: string;
  readonly repository: string;
  readonly overallGrade: string;
  readonly qualityGatePassed: boolean;
  readonly qualityGateStatus: string;
  readonly confidenceDisplay: string;
  readonly mergeRisk: string;
  readonly failedConditions: readonly QualityGateCondition[];
  readonly findings: readonly ExtensionFinding[];
  readonly toolFailures: readonly AgentToolFailurePayload[];
  readonly combinedPrompt: string;
}
