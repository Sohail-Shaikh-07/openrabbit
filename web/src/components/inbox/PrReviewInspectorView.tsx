import {
  ArrowLeft,
  CheckCircle2,
  ClipboardCopy,
  FileCode2,
  GitBranch,
  ListChecks,
  PlayCircle,
  ThumbsDown,
  ThumbsUp,
  Wrench,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiHttpError, apiRequest } from "../../lib/apiClient";
import { useAuth } from "../../stores/authStore";
import type { InboxPullRequestItem } from "../../types/inbox";
import type {
  CheckConclusion,
  FindingSeverity,
  InspectorAction,
  InspectorActionKind,
  InspectorFinding,
  InspectorReport,
} from "../../types/inspector";
import { Badge, Button, SurfaceCard, type BadgeTone } from "../ui/Primitives";

type InspectorTab = "walkthrough" | "findings" | "checks" | "actions";

const ACTION_LABELS: Record<InspectorActionKind, string> = {
  queue_fix_pr: "Queue Fix PR",
  generate_tests: "/openrabbit test",
  generate_docstrings: "/openrabbit docstrings",
  fix_ci: "/openrabbit fix-ci",
  rerun_review: "Re-run review",
};

const SEVERITY_TONE: Record<FindingSeverity, BadgeTone> = {
  critical: "danger",
  high: "danger",
  medium: "warning",
  low: "neutral",
};

const CONCLUSION_TONE: Record<CheckConclusion, BadgeTone> = {
  success: "success",
  failure: "danger",
  action_required: "danger",
  neutral: "neutral",
  skipped: "neutral",
  pending: "warning",
};

function emptyFeedback() {
  return { up: 0, down: 0, viewer_vote: null } as const;
}

export function buildDemoInspectorReport(item: InboxPullRequestItem): InspectorReport {
  const findings: InspectorFinding[] = [
    {
      finding_id: "f-compare",
      file: "src/api/auth.py",
      line: 42,
      start_line: null,
      severity: "high",
      category: "security",
      title: "Use constant-time comparison for CSRF tokens",
      reason:
        "Plain string equality returns early on the first mismatched byte, which leaks timing information an attacker can use to recover the token.",
      suggestion: "Compare with hmac.compare_digest.",
      fix: "    return hmac.compare_digest(expected, provided)",
      confidence: 0.92,
      comment_id: 9001,
      committable: true,
      ai_prompt:
        "In file @src/api/auth.py around line 42:\n\nUse constant-time comparison for CSRF tokens: Plain string equality leaks timing information.\n\nSuggested fix: Compare with hmac.compare_digest.",
      protected_security: false,
      feedback: { ...emptyFeedback() },
      resolved: false,
      resolved_by: null,
    },
    {
      finding_id: "f-rotation",
      file: "src/api/v1/auth_routes.py",
      line: 118,
      start_line: 114,
      severity: "medium",
      category: "bug",
      title: "CSRF token is not rotated after login",
      reason:
        "The pre-login token stays valid after authentication, so a fixated token survives the privilege change.",
      suggestion: "Issue a fresh CSRF token when the session is created.",
      fix: "",
      confidence: 0.81,
      comment_id: 9002,
      committable: false,
      ai_prompt:
        "In file @src/api/v1/auth_routes.py around lines 114-118:\n\nCSRF token is not rotated after login: The pre-login token stays valid after authentication.\n\nSuggested fix: Issue a fresh CSRF token when the session is created.",
      protected_security: false,
      feedback: { ...emptyFeedback() },
      resolved: false,
      resolved_by: null,
    },
  ];
  return {
    repository: item.repository,
    pr_number: item.pr_number,
    title: item.title,
    head_sha: item.head_sha,
    confidence_score: item.confidence_score,
    walkthrough: {
      summary:
        "Derives CSRF tokens from the session secret with HMAC-SHA256 so a token is only valid for the session that minted it. The auth router now checks the header on every mutating request.",
      effort_score: item.effort_score,
      effort_label: item.effort_score >= 4 ? "Complex" : "Moderate",
      estimated_minutes: item.effort_score >= 4 ? "30-60" : "15-30",
      changes: [
        {
          path: "src/api/auth.py",
          change_type: "modified",
          summary: "HMAC CSRF derivation and verification helpers",
          additions: 168,
          deletions: 12,
        },
        {
          path: "src/api/v1/auth_routes.py",
          change_type: "modified",
          summary: "Enforce CSRF header on mutating routes",
          additions: 54,
          deletions: 6,
        },
        {
          path: "tests/api/test_platform_auth.py",
          change_type: "added",
          summary: "CSRF mismatch, missing header, and replay tests",
          additions: 23,
          deletions: 0,
        },
      ],
    },
    sequence_diagram:
      "sequenceDiagram\n    participant Browser as Browser\n    participant API as HTTP API\n    participant Store as Auth Store\n    Browser->>API: POST with X-OpenRabbit-CSRF\n    API->>Store: load session secret\n    Store-->>API: secret\n    API->>API: compare HMAC digest\n    API-->>Browser: 200 or 403",
    ticket_compliance: {
      status: "partial",
      tickets: [
        {
          ticket_id: "#120",
          title: "Harden Web Platform CSRF",
          url: "https://github.com/Sohail-Shaikh-07/openrabbit/issues/120",
          requirements: [
            { text: "Bind CSRF tokens to the session", status: "met" },
            { text: "Reject requests without the header", status: "met" },
            { text: "Rotate the token on login", status: "unverified" },
          ],
        },
      ],
    },
    findings,
    open_findings: { critical: 0, high: 1, medium: 1, low: 0 },
    check_runs: [
      {
        name: "OpenRabbit - Correctness",
        conclusion: "success",
        title: "1 medium finding",
        summary: "",
        annotations_count: 1,
      },
      {
        name: "OpenRabbit - Security & Quality Gate",
        conclusion: item.quality_gate_passed ? "success" : "failure",
        title: `Gate ${item.quality_gate_grade}`,
        summary: "",
        annotations_count: 1,
      },
      {
        name: "OpenRabbit - Approvability",
        conclusion: "neutral",
        title: "Preview: Needs human approval",
        summary: "",
        annotations_count: 0,
      },
    ],
    actions: [],
    created_at: item.created_at,
    updated_at: item.updated_at,
  };
}

interface SequenceStep {
  from: string;
  to: string;
  label: string;
  reply: boolean;
}

function parseSequenceDiagram(source: string): {
  participants: { id: string; label: string }[];
  steps: SequenceStep[];
} {
  const participants: { id: string; label: string }[] = [];
  const steps: SequenceStep[] = [];
  const ensure = (id: string) => {
    if (!participants.some((p) => p.id === id)) {
      participants.push({ id, label: id });
    }
  };
  for (const raw of source.split("\n")) {
    const line = raw.trim();
    const decl = /^(?:participant|actor)\s+(\S+)(?:\s+as\s+(.+))?$/.exec(line);
    if (decl) {
      const id = decl[1]!;
      const label = (decl[2] ?? id).trim();
      const existing = participants.find((p) => p.id === id);
      if (existing) {
        existing.label = label;
      } else {
        participants.push({ id, label });
      }
      continue;
    }
    const msg = /^(\S+?)\s*(-->>|->>|-->|->|--x|-x)\s*(\S+?)\s*:\s*(.+)$/.exec(line);
    if (msg) {
      const from = msg[1]!;
      const to = msg[3]!;
      ensure(from);
      ensure(to);
      steps.push({ from, to, label: msg[4]!.trim(), reply: msg[2]!.startsWith("--") });
    }
  }
  return { participants, steps };
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <Button
      variant="ghost"
      size="sm"
      aria-label={label}
      onClick={() => {
        void navigator.clipboard?.writeText(text).catch(() => undefined);
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1500);
      }}
    >
      <ClipboardCopy size={13} />
      {copied ? "Copied" : "Copy"}
    </Button>
  );
}

function SequenceDiagramCard({ source }: { source: string }) {
  const [showSource, setShowSource] = useState(false);
  const parsed = useMemo(() => parseSequenceDiagram(source), [source]);
  const labelFor = (id: string) =>
    parsed.participants.find((p) => p.id === id)?.label ?? id;
  return (
    <SurfaceCard className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">Sequence diagram</h3>
        <div className="flex items-center gap-1.5">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setShowSource((prev) => !prev)}
          >
            {showSource ? "Show diagram" : "Show Mermaid source"}
          </Button>
          <CopyButton text={source} label="Copy Mermaid source" />
        </div>
      </div>
      {showSource ? (
        <pre
          aria-label="Mermaid source"
          className="or-mono text-xs overflow-x-auto p-3"
          style={{
            borderRadius: "8px",
            backgroundColor: "var(--or-bg-canvas)",
            border: "1px solid var(--or-border-subtle)",
          }}
        >
          {source}
        </pre>
      ) : (
        <div className="space-y-2">
          <div className="flex flex-wrap gap-1.5" aria-label="Participants">
            {parsed.participants.map((p) => (
              <Badge key={p.id} tone="accent">
                {p.label}
              </Badge>
            ))}
          </div>
          <ol className="space-y-1.5">
            {parsed.steps.map((step, idx) => (
              <li
                key={`${idx}-${step.from}-${step.to}`}
                className="flex flex-wrap items-center gap-2 text-xs"
              >
                <span
                  className="or-tabular or-mono"
                  style={{ color: "var(--or-text-muted)" }}
                >
                  {idx + 1}.
                </span>
                <span className="font-medium">{labelFor(step.from)}</span>
                <span style={{ color: "var(--or-text-muted)" }}>
                  {step.reply ? "returns to" : "calls"}
                </span>
                <span className="font-medium">{labelFor(step.to)}</span>
                <span style={{ color: "var(--or-text-secondary)" }}>{step.label}</span>
              </li>
            ))}
          </ol>
        </div>
      )}
    </SurfaceCard>
  );
}

function StackChainCard({ item }: { item: InboxPullRequestItem }) {
  if (!item.stack.is_stacked) {
    return null;
  }
  const chain = [...item.stack.blocking_ancestors, item.pr_number, ...item.stack.child_numbers];
  return (
    <SurfaceCard className="space-y-2">
      <h3 className="text-sm font-semibold">Stack</h3>
      <div className="flex flex-wrap items-center gap-2 text-xs" aria-label="Stack chain">
        <span className="or-mono inline-flex items-center gap-1">
          <GitBranch size={12} />
          {item.default_branch}
        </span>
        {chain.map((num) => (
          <Badge key={num} tone={num === item.pr_number ? "accent" : "neutral"}>
            #{num}
          </Badge>
        ))}
      </div>
    </SurfaceCard>
  );
}

function FindingCard({
  finding,
  onVote,
  onResolve,
  onQueueFix,
}: {
  finding: InspectorFinding;
  onVote: (finding: InspectorFinding, vote: "up" | "down" | "clear") => void;
  onResolve: (finding: InspectorFinding, resolved: boolean) => void;
  onQueueFix: (finding: InspectorFinding) => void;
}) {
  const location =
    finding.line > 0
      ? finding.start_line && finding.start_line < finding.line
        ? `${finding.file}:${finding.start_line}-${finding.line}`
        : `${finding.file}:${finding.line}`
      : finding.file;
  const vote = finding.feedback.viewer_vote;
  return (
    <SurfaceCard className={`space-y-3 ${finding.resolved ? "opacity-60" : ""}`}>
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={SEVERITY_TONE[finding.severity]}>
          <span className="capitalize">{finding.severity}</span>
        </Badge>
        <code className="or-mono text-xs" style={{ color: "var(--or-text-secondary)" }}>
          {location}
        </code>
        <span className="text-sm font-semibold">{finding.title}</span>
        {finding.resolved ? <Badge tone="success">Resolved</Badge> : null}
      </div>
      {finding.reason ? (
        <p className="text-sm" style={{ color: "var(--or-text-secondary)" }}>
          {finding.reason}
        </p>
      ) : null}
      {finding.suggestion ? (
        <p className="text-sm">
          <strong>Fix:</strong> {finding.suggestion}
        </p>
      ) : null}
      {finding.fix ? (
        <div className="space-y-1">
          <div className="flex items-center justify-between text-xs">
            <span style={{ color: "var(--or-text-muted)" }}>
              {finding.committable ? "Committable suggestion" : "Suggested code"}
            </span>
            <CopyButton text={finding.fix} label={`Copy fix for ${finding.finding_id}`} />
          </div>
          <pre
            className="or-mono text-xs overflow-x-auto p-3"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-canvas)",
              border: "1px solid var(--or-border-subtle)",
              color: "var(--or-status-ok)",
            }}
          >
            {finding.fix}
          </pre>
        </div>
      ) : null}
      <details className="text-xs">
        <summary className="cursor-pointer" style={{ color: "var(--or-text-secondary)" }}>
          AI Prompt for your coding agent
        </summary>
        <div className="mt-2 space-y-1">
          <pre
            className="or-mono whitespace-pre-wrap p-3"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-canvas)",
              border: "1px solid var(--or-border-subtle)",
            }}
          >
            {finding.ai_prompt}
          </pre>
          <CopyButton text={finding.ai_prompt} label={`Copy AI prompt for ${finding.finding_id}`} />
        </div>
      </details>
      <div className="flex flex-wrap items-center gap-1.5">
        <Button
          variant={vote === "up" ? "primary" : "ghost"}
          size="sm"
          aria-pressed={vote === "up"}
          aria-label={`Helpful ${finding.finding_id}`}
          onClick={() => onVote(finding, vote === "up" ? "clear" : "up")}
        >
          <ThumbsUp size={13} />
          <span className="or-tabular">{finding.feedback.up}</span>
        </Button>
        <Button
          variant={vote === "down" ? "danger" : "ghost"}
          size="sm"
          aria-pressed={vote === "down"}
          aria-label={`Not helpful ${finding.finding_id}`}
          onClick={() => onVote(finding, vote === "down" ? "clear" : "down")}
        >
          <ThumbsDown size={13} />
          <span className="or-tabular">{finding.feedback.down}</span>
        </Button>
        <Button
          variant="secondary"
          size="sm"
          aria-label={`${finding.resolved ? "Reopen" : "Resolve"} ${finding.finding_id}`}
          onClick={() => onResolve(finding, !finding.resolved)}
        >
          <CheckCircle2 size={13} />
          {finding.resolved ? "Reopen" : "Resolve"}
        </Button>
        {!finding.resolved ? (
          <Button
            variant="secondary"
            size="sm"
            aria-label={`Queue Fix PR for ${finding.finding_id}`}
            onClick={() => onQueueFix(finding)}
          >
            <Wrench size={13} />
            Fix it for me
          </Button>
        ) : null}
        {finding.protected_security ? (
          <Badge tone="warning">Protected: never auto-suppressed</Badge>
        ) : null}
      </div>
    </SurfaceCard>
  );
}

function recomputeOpenCounts(findings: InspectorFinding[]): Record<FindingSeverity, number> {
  const counts: Record<FindingSeverity, number> = { critical: 0, high: 0, medium: 0, low: 0 };
  for (const f of findings) {
    if (!f.resolved) {
      counts[f.severity] += 1;
    }
  }
  return counts;
}

export function PrReviewInspectorView({
  item,
  onBack,
}: {
  item: InboxPullRequestItem;
  onBack: () => void;
}) {
  const { demoMode, principal } = useAuth();
  const [report, setReport] = useState<InspectorReport>(() => buildDemoInspectorReport(item));
  const [tab, setTab] = useState<InspectorTab>("walkthrough");
  const [banner, setBanner] = useState<string | null>(null);
  const [owner, repo] = item.repository.split("/");
  const basePath = `/api/v1/inspector/prs/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}/${item.pr_number}`;
  const viewerLogin = principal?.user.login ?? "you";

  const load = useCallback(async () => {
    if (demoMode) {
      return;
    }
    try {
      const data = await apiRequest<{ report: InspectorReport }>(basePath);
      setReport(data.report);
    } catch (err) {
      if (err instanceof ApiHttpError && err.status === 404) {
        setBanner("No review report has been published for this pull request yet.");
      }
    }
  }, [basePath, demoMode]);

  useEffect(() => {
    void load();
  }, [load]);

  const replaceFinding = (updated: InspectorFinding) => {
    setReport((prev) => {
      const findings = prev.findings.map((f) =>
        f.finding_id === updated.finding_id ? updated : f,
      );
      return { ...prev, findings, open_findings: recomputeOpenCounts(findings) };
    });
  };

  const handleVote = async (finding: InspectorFinding, vote: "up" | "down" | "clear") => {
    if (!demoMode) {
      try {
        const res = await apiRequest<{ finding: InspectorFinding }>(
          `${basePath}/findings/${encodeURIComponent(finding.finding_id)}/feedback`,
          { method: "POST", body: JSON.stringify({ vote }) },
        );
        replaceFinding(res.finding);
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Could not record feedback.");
      }
      return;
    }
    const prevVote = finding.feedback.viewer_vote;
    const up = finding.feedback.up - (prevVote === "up" ? 1 : 0) + (vote === "up" ? 1 : 0);
    const down =
      finding.feedback.down - (prevVote === "down" ? 1 : 0) + (vote === "down" ? 1 : 0);
    replaceFinding({
      ...finding,
      feedback: { up, down, viewer_vote: vote === "clear" ? null : vote },
    });
  };

  const handleResolve = async (finding: InspectorFinding, resolved: boolean) => {
    if (!demoMode) {
      try {
        const res = await apiRequest<{ finding: InspectorFinding }>(
          `${basePath}/findings/${encodeURIComponent(finding.finding_id)}/resolve`,
          { method: "POST", body: JSON.stringify({ resolved }) },
        );
        replaceFinding(res.finding);
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Could not update the thread.");
      }
      return;
    }
    replaceFinding({ ...finding, resolved, resolved_by: resolved ? viewerLogin : null });
  };

  const queueAction = async (action: InspectorActionKind, findingIds: string[] = []) => {
    setBanner(null);
    if (!demoMode) {
      try {
        const res = await apiRequest<{ action: InspectorAction; deduplicated: boolean }>(
          `${basePath}/actions`,
          { method: "POST", body: JSON.stringify({ action, finding_ids: findingIds }) },
        );
        setReport((prev) =>
          res.deduplicated
            ? prev
            : { ...prev, actions: [res.action, ...prev.actions] },
        );
        setBanner(
          res.deduplicated
            ? `${res.action.label} is already queued.`
            : `Queued ${res.action.label}.`,
        );
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Could not queue the action.");
      }
      return;
    }
    const key = [...findingIds].sort().join(",");
    const duplicate = report.actions.find(
      (a) => a.action === action && a.status === "queued" && a.finding_ids.join(",") === key,
    );
    if (duplicate) {
      setBanner(`${duplicate.label} is already queued.`);
      return;
    }
    const next: InspectorAction = {
      action_id: report.actions.length + 1,
      action,
      label: ACTION_LABELS[action],
      status: "queued",
      requested_by: viewerLogin,
      finding_ids: [...findingIds].sort(),
      created_at: new Date().toISOString(),
    };
    setReport((prev) => ({ ...prev, actions: [next, ...prev.actions] }));
    setBanner(`Queued ${next.label}.`);
  };

  const openCount = Object.values(report.open_findings).reduce((a, b) => a + b, 0);
  const tabs: { id: InspectorTab; label: string }[] = [
    { id: "walkthrough", label: "Walkthrough" },
    { id: "findings", label: `Findings (${openCount})` },
    { id: "checks", label: `Check Runs (${report.check_runs.length})` },
    { id: "actions", label: "Finishing Touches" },
  ];

  return (
    <div className="mx-auto max-w-6xl space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="space-y-1 min-w-0">
          <Button variant="ghost" size="sm" onClick={onBack}>
            <ArrowLeft size={13} />
            Back to inbox
          </Button>
          <h2 className="text-lg font-semibold truncate">
            {report.title || item.title}
          </h2>
          <div
            className="flex flex-wrap items-center gap-2 text-xs"
            style={{ color: "var(--or-text-secondary)" }}
          >
            <span className="or-mono">
              {report.repository}#{report.pr_number}
            </span>
            <code className="or-mono">{report.head_sha.slice(0, 7)}</code>
            <Badge tone={report.confidence_score >= 4 ? "success" : "warning"}>
              Confidence {report.confidence_score}/5
            </Badge>
            <Badge tone="neutral">Effort {report.walkthrough.effort_score}/5</Badge>
          </div>
        </div>
        {item.html_url ? (
          <a
            href={item.html_url}
            target="_blank"
            rel="noreferrer noopener"
            className="text-xs or-focus-ring"
            style={{ color: "var(--or-accent-hover)" }}
          >
            Open on GitHub
          </a>
        ) : null}
      </div>

      {banner ? (
        <div
          role="status"
          className="px-4 py-2.5 text-xs font-medium"
          style={{
            borderRadius: "8px",
            backgroundColor: "var(--or-accent-soft)",
            color: "var(--or-accent-hover)",
            border: "1px solid var(--or-border-strong)",
          }}
        >
          {banner}
        </div>
      ) : null}

      <div role="tablist" aria-label="Inspector sections" className="flex flex-wrap gap-1.5">
        {tabs.map((t) => {
          const active = tab === t.id;
          return (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setTab(t.id)}
              className="px-3 py-1.5 text-xs font-medium cursor-pointer or-tabular or-transition or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: active ? "var(--or-bg-elevated)" : "var(--or-bg-surface)",
                color: active ? "var(--or-text-primary)" : "var(--or-text-secondary)",
                border: active
                  ? "1px solid var(--or-border-strong)"
                  : "1px solid var(--or-border-subtle)",
              }}
            >
              {t.label}
            </button>
          );
        })}
      </div>

      {tab === "walkthrough" ? (
        <div className="grid gap-4 lg:grid-cols-[2fr_1fr]">
          <div className="space-y-4">
            <SurfaceCard className="space-y-2">
              <h3 className="text-sm font-semibold">Summary</h3>
              <p className="text-sm" style={{ color: "var(--or-text-secondary)" }}>
                {report.walkthrough.summary}
              </p>
              <p className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                {report.walkthrough.effort_label} review, about{" "}
                {report.walkthrough.estimated_minutes} minutes
              </p>
            </SurfaceCard>
            {report.sequence_diagram ? (
              <SequenceDiagramCard source={report.sequence_diagram} />
            ) : null}
            <SurfaceCard className="space-y-2">
              <h3 className="text-sm font-semibold">Changes</h3>
              <table className="w-full text-xs">
                <thead>
                  <tr style={{ color: "var(--or-text-muted)" }}>
                    <th className="text-left font-medium py-1">File</th>
                    <th className="text-left font-medium py-1">Summary</th>
                    <th className="text-right font-medium py-1">Lines</th>
                  </tr>
                </thead>
                <tbody>
                  {report.walkthrough.changes.map((c) => (
                    <tr
                      key={c.path}
                      style={{ borderTop: "1px solid var(--or-border-subtle)" }}
                    >
                      <td className="py-1.5 pr-2">
                        <span className="or-mono inline-flex items-center gap-1">
                          <FileCode2 size={12} />
                          {c.path}
                        </span>
                      </td>
                      <td className="py-1.5 pr-2" style={{ color: "var(--or-text-secondary)" }}>
                        {c.summary}
                      </td>
                      <td className="py-1.5 text-right or-mono or-tabular">
                        <span style={{ color: "var(--or-status-ok)" }}>+{c.additions}</span>{" "}
                        <span style={{ color: "var(--or-status-danger)" }}>-{c.deletions}</span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </SurfaceCard>
          </div>
          <div className="space-y-4">
            <StackChainCard item={item} />
            <SurfaceCard className="space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-semibold inline-flex items-center gap-1.5">
                  <ListChecks size={14} />
                  Ticket compliance
                </h3>
                <Badge
                  tone={
                    report.ticket_compliance.status === "compliant"
                      ? "success"
                      : report.ticket_compliance.status === "partial"
                        ? "warning"
                        : "neutral"
                  }
                >
                  {report.ticket_compliance.status.replace("_", " ")}
                </Badge>
              </div>
              {report.ticket_compliance.tickets.length === 0 ? (
                <p className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                  No linked ticket.
                </p>
              ) : (
                report.ticket_compliance.tickets.map((t) => (
                  <div key={t.ticket_id} className="space-y-1.5">
                    <div className="text-xs font-medium">
                      {t.ticket_id} {t.title}
                    </div>
                    <ul className="space-y-1">
                      {t.requirements.map((r) => (
                        <li key={r.text} className="flex items-center gap-2 text-xs">
                          <Badge
                            tone={
                              r.status === "met"
                                ? "success"
                                : r.status === "partial"
                                  ? "warning"
                                  : "neutral"
                            }
                          >
                            {r.status}
                          </Badge>
                          <span>{r.text}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                ))
              )}
            </SurfaceCard>
          </div>
        </div>
      ) : null}

      {tab === "findings" ? (
        <div className="space-y-3">
          {report.findings.length === 0 ? (
            <SurfaceCard className="py-10 text-center text-sm">
              No findings on this pull request.
            </SurfaceCard>
          ) : (
            report.findings.map((f) => (
              <FindingCard
                key={f.finding_id}
                finding={f}
                onVote={(fd, v) => void handleVote(fd, v)}
                onResolve={(fd, r) => void handleResolve(fd, r)}
                onQueueFix={(fd) => void queueAction("queue_fix_pr", [fd.finding_id])}
              />
            ))
          )}
        </div>
      ) : null}

      {tab === "checks" ? (
        <div className="space-y-2.5">
          {report.check_runs.map((c) => (
            <SurfaceCard key={c.name} className="flex flex-wrap items-center justify-between gap-2">
              <div className="space-y-0.5">
                <div className="text-sm font-semibold">{c.name}</div>
                <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
                  {c.title}
                </div>
              </div>
              <div className="flex items-center gap-2">
                <span className="text-xs or-tabular" style={{ color: "var(--or-text-muted)" }}>
                  {c.annotations_count} annotation{c.annotations_count === 1 ? "" : "s"}
                </span>
                <Badge tone={CONCLUSION_TONE[c.conclusion]}>{c.conclusion.replace("_", " ")}</Badge>
              </div>
            </SurfaceCard>
          ))}
        </div>
      ) : null}

      {tab === "actions" ? (
        <div className="space-y-4">
          <SurfaceCard className="flex flex-wrap gap-2">
            {(["generate_tests", "generate_docstrings", "fix_ci", "rerun_review"] as const).map(
              (a) => (
                <Button key={a} variant="secondary" size="sm" onClick={() => void queueAction(a)}>
                  <PlayCircle size={13} />
                  {ACTION_LABELS[a]}
                </Button>
              ),
            )}
          </SurfaceCard>
          <SurfaceCard className="space-y-2">
            <h3 className="text-sm font-semibold">Action history</h3>
            {report.actions.length === 0 ? (
              <p className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                Nothing queued yet.
              </p>
            ) : (
              <ul className="space-y-1.5" aria-label="Action history">
                {report.actions.map((a) => (
                  <li key={a.action_id} className="flex flex-wrap items-center gap-2 text-xs">
                    <Badge tone="accent">{a.status}</Badge>
                    <span className="font-medium">{a.label}</span>
                    {a.finding_ids.length > 0 ? (
                      <code className="or-mono">{a.finding_ids.join(", ")}</code>
                    ) : null}
                    <span style={{ color: "var(--or-text-muted)" }}>by @{a.requested_by}</span>
                  </li>
                ))}
              </ul>
            )}
          </SurfaceCard>
        </div>
      ) : null}
    </div>
  );
}
