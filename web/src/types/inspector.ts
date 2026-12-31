export type FindingSeverity = "low" | "medium" | "high" | "critical";
export type CheckConclusion =
  | "success"
  | "failure"
  | "neutral"
  | "skipped"
  | "action_required"
  | "pending";
export type InspectorActionKind =
  | "queue_fix_pr"
  | "generate_tests"
  | "generate_docstrings"
  | "fix_ci"
  | "rerun_review";

export interface WalkthroughFileChange {
  path: string;
  change_type: "added" | "modified" | "removed" | "renamed";
  summary: string;
  additions: number;
  deletions: number;
}

export interface InspectorWalkthrough {
  summary: string;
  effort_score: number;
  effort_label: string;
  estimated_minutes: string;
  changes: WalkthroughFileChange[];
}

export interface TicketRequirement {
  text: string;
  status: "met" | "partial" | "unverified";
}

export interface LinkedTicket {
  ticket_id: string;
  title: string;
  url: string;
  requirements: TicketRequirement[];
}

export interface FindingFeedback {
  up: number;
  down: number;
  viewer_vote: "up" | "down" | null;
}

export interface InspectorFinding {
  finding_id: string;
  file: string;
  line: number;
  start_line: number | null;
  severity: FindingSeverity;
  category: string;
  title: string;
  reason: string;
  suggestion: string;
  fix: string;
  confidence: number;
  comment_id: number | null;
  committable: boolean;
  ai_prompt: string;
  protected_security: boolean;
  feedback: FindingFeedback;
  resolved: boolean;
  resolved_by: string | null;
}

export interface InspectorCheckRun {
  name: string;
  conclusion: CheckConclusion;
  title: string;
  summary: string;
  annotations_count: number;
}

export interface InspectorAction {
  action_id: number;
  action: InspectorActionKind;
  label: string;
  status: string;
  requested_by: string;
  finding_ids: string[];
  created_at: string;
}

export interface InspectorReport {
  repository: string;
  pr_number: number;
  title: string;
  head_sha: string;
  confidence_score: number;
  walkthrough: InspectorWalkthrough;
  sequence_diagram: string | null;
  ticket_compliance: {
    status: "compliant" | "partial" | "unverified" | "no_ticket";
    tickets: LinkedTicket[];
  };
  findings: InspectorFinding[];
  open_findings: Record<FindingSeverity, number>;
  check_runs: InspectorCheckRun[];
  actions: InspectorAction[];
  created_at: string;
  updated_at: string;
}
