import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  CornerDownRight,
  Eye,
  GitBranch,
  GitPullRequest,
  Layers,
  List,
  RefreshCw,
  Search,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiHttpError, apiRequest } from "../../lib/apiClient";
import { useAuth } from "../../stores/authStore";
import type {
  InboxPullRequestItem,
  InboxQueryResponse,
  InboxStackGroup,
  QualityGateGrade,
  StackReadiness,
  TriageBucket,
} from "../../types/inbox";
import { Badge, Button, StatusDot, SurfaceCard, type BadgeTone } from "../ui/Primitives";

export const SEED_INBOX_PRS: InboxPullRequestItem[] = [
  {
    repository: "Sohail-Shaikh-07/openrabbit",
    pr_number: 401,
    title: "feat(auth): add session-bound HMAC CSRF token derivation",
    author_login: "sohail-shaikh-07",
    state: "open",
    head_ref: "stack/auth-csrf-root",
    head_sha: "a1b2c3d4e5f601",
    base_ref: "main",
    default_branch: "main",
    html_url: "https://github.com/Sohail-Shaikh-07/openrabbit/pull/401",
    additions: 245,
    deletions: 18,
    changed_files_count: 4,
    labels: ["security", "stack-1"],
    quality_gate_grade: "A",
    quality_gate_passed: true,
    confidence_score: 5,
    effort_score: 2,
    approvability_verdict: "approved",
    findings: { critical: 0, high: 0, medium: 0, low: 0, total: 0 },
    unresolved_threads: 0,
    ci_state: "passing",
    review_status: "reviewed",
    detection_mode: "precise",
    triage_bucket: "ready_to_merge",
    stack: {
      is_stacked: true,
      readiness: "ready_in_stack",
      position_in_chain: 1,
      chain_depth: 3,
      root_pr_number: 401,
      parent_pr_number: null,
      child_numbers: [402],
      blocking_ancestors: [],
    },
    created_at: "2026-12-30T14:00:00Z",
    updated_at: "2026-12-30T18:20:00Z",
  },
  {
    repository: "Sohail-Shaikh-07/openrabbit",
    pr_number: 402,
    title: "feat(api): add /api/v1/repos bulk governance endpoints",
    author_login: "sohail-shaikh-07",
    state: "open",
    head_ref: "stack/repos-bulk-api",
    head_sha: "b2c3d4e5f60102",
    base_ref: "stack/auth-csrf-root",
    default_branch: "main",
    html_url: "https://github.com/Sohail-Shaikh-07/openrabbit/pull/402",
    additions: 410,
    deletions: 22,
    changed_files_count: 6,
    labels: ["api", "stack-2"],
    quality_gate_grade: "A",
    quality_gate_passed: true,
    confidence_score: 4,
    effort_score: 3,
    approvability_verdict: "would_approve",
    findings: { critical: 0, high: 0, medium: 1, low: 0, total: 1 },
    unresolved_threads: 0,
    ci_state: "passing",
    review_status: "reviewed",
    detection_mode: "precise",
    triage_bucket: "waiting_on_author_or_stack",
    stack: {
      is_stacked: true,
      readiness: "blocked_by_parent",
      position_in_chain: 2,
      chain_depth: 3,
      root_pr_number: 401,
      parent_pr_number: 401,
      child_numbers: [403],
      blocking_ancestors: [401],
    },
    created_at: "2026-12-30T15:10:00Z",
    updated_at: "2026-12-30T18:45:00Z",
  },
  {
    repository: "Sohail-Shaikh-07/openrabbit",
    pr_number: 403,
    title: "feat(web): wire Multi-Repo Mixed toggle UI slice",
    author_login: "sohail-shaikh-07",
    state: "open",
    head_ref: "stack/web-mixed-ui",
    head_sha: "c3d4e5f6010203",
    base_ref: "stack/repos-bulk-api",
    default_branch: "main",
    html_url: "https://github.com/Sohail-Shaikh-07/openrabbit/pull/403",
    additions: 320,
    deletions: 12,
    changed_files_count: 5,
    labels: ["web", "stack-3"],
    quality_gate_grade: "B",
    quality_gate_passed: true,
    confidence_score: 4,
    effort_score: 3,
    approvability_verdict: "needs_human",
    findings: { critical: 0, high: 0, medium: 0, low: 1, total: 1 },
    unresolved_threads: 1,
    ci_state: "passing",
    review_status: "reviewed",
    detection_mode: "balanced",
    triage_bucket: "waiting_on_author_or_stack",
    stack: {
      is_stacked: true,
      readiness: "blocked_by_parent",
      position_in_chain: 3,
      chain_depth: 3,
      root_pr_number: 401,
      parent_pr_number: 402,
      child_numbers: [],
      blocking_ancestors: [401, 402],
    },
    created_at: "2026-12-30T16:05:00Z",
    updated_at: "2026-12-30T19:05:00Z",
  },
  {
    repository: "Sohail-Shaikh-07/ml-copilot",
    pr_number: 88,
    title: "chore(docker): update inference container runtime image",
    author_login: "alex-sec",
    state: "open",
    head_ref: "chore/docker-runtime",
    head_sha: "d4e5f601020304",
    base_ref: "main",
    default_branch: "main",
    html_url: "https://github.com/Sohail-Shaikh-07/ml-copilot/pull/88",
    additions: 62,
    deletions: 14,
    changed_files_count: 2,
    labels: ["infra"],
    quality_gate_grade: "D",
    quality_gate_passed: false,
    confidence_score: 2,
    effort_score: 3,
    approvability_verdict: "blocked",
    findings: { critical: 0, high: 2, medium: 1, low: 0, total: 3 },
    unresolved_threads: 2,
    ci_state: "failing",
    review_status: "reviewed",
    detection_mode: "precise",
    triage_bucket: "blocked_or_failing",
    stack: {
      is_stacked: false,
      readiness: "standalone",
      position_in_chain: 1,
      chain_depth: 1,
      root_pr_number: 88,
      parent_pr_number: null,
      child_numbers: [],
      blocking_ancestors: [],
    },
    created_at: "2026-12-30T12:00:00Z",
    updated_at: "2026-12-30T19:15:00Z",
  },
  {
    repository: "Sohail-Shaikh-07/openrabbit",
    pr_number: 405,
    title: "refactor(rag): batch Qdrant symbol embeddings by file digest",
    author_login: "alex-sec",
    state: "open",
    head_ref: "refactor/qdrant-batch",
    head_sha: "e5f60102030405",
    base_ref: "main",
    default_branch: "main",
    html_url: "https://github.com/Sohail-Shaikh-07/openrabbit/pull/405",
    additions: 180,
    deletions: 95,
    changed_files_count: 3,
    labels: ["rag", "performance"],
    quality_gate_grade: "A",
    quality_gate_passed: true,
    confidence_score: 4,
    effort_score: 3,
    approvability_verdict: "needs_human",
    findings: { critical: 0, high: 0, medium: 1, low: 0, total: 1 },
    unresolved_threads: 0,
    ci_state: "passing",
    review_status: "reviewed",
    detection_mode: "balanced",
    triage_bucket: "needs_review",
    stack: {
      is_stacked: false,
      readiness: "standalone",
      position_in_chain: 1,
      chain_depth: 1,
      root_pr_number: 405,
      parent_pr_number: null,
      child_numbers: [],
      blocking_ancestors: [],
    },
    created_at: "2026-12-30T17:30:00Z",
    updated_at: "2026-12-30T19:30:00Z",
  },
  {
    repository: "Sohail-Shaikh-07/testing-openrabbit",
    pr_number: 19,
    title: "wip(eval): draft SWE-PRBench precision harness",
    author_login: "sohail-shaikh-07",
    state: "draft",
    head_ref: "wip/swe-prbench",
    head_sha: "f6010203040506",
    base_ref: "main",
    default_branch: "main",
    html_url: "https://github.com/Sohail-Shaikh-07/testing-openrabbit/pull/19",
    additions: 140,
    deletions: 0,
    changed_files_count: 2,
    labels: ["benchmarks"],
    quality_gate_grade: "B",
    quality_gate_passed: true,
    confidence_score: 4,
    effort_score: 2,
    approvability_verdict: "pending",
    findings: { critical: 0, high: 0, medium: 0, low: 0, total: 0 },
    unresolved_threads: 0,
    ci_state: "pending",
    review_status: "reviewed",
    detection_mode: "budget",
    triage_bucket: "drafts_and_merged",
    stack: {
      is_stacked: false,
      readiness: "standalone",
      position_in_chain: 1,
      chain_depth: 1,
      root_pr_number: 19,
      parent_pr_number: null,
      child_numbers: [],
      blocking_ancestors: [],
    },
    created_at: "2026-12-30T11:00:00Z",
    updated_at: "2026-12-30T16:00:00Z",
  },
];

const BUCKET_TABS: readonly { id: "all" | TriageBucket; label: string }[] = [
  { id: "all", label: "All PRs" },
  { id: "needs_review", label: "Needs Review" },
  { id: "blocked_or_failing", label: "Blocked / Failing Gate" },
  { id: "ready_to_merge", label: "Ready to Merge" },
  { id: "waiting_on_author_or_stack", label: "Waiting on Stack" },
  { id: "drafts_and_merged", label: "Drafts & Merged" },
];

function gradeTone(grade: QualityGateGrade, passed: boolean): BadgeTone {
  if (!passed || grade === "D" || grade === "E" || grade === "F") {
    return "danger";
  }
  if (grade === "C") {
    return "warning";
  }
  return "success";
}

function readinessLabel(readiness: StackReadiness, blocking: number[]): {
  text: string;
  tone: BadgeTone;
} {
  switch (readiness) {
    case "ready_in_stack":
      return { text: "Ready in stack", tone: "success" };
    case "blocked_by_parent":
      return {
        text:
          blocking.length > 0
            ? `Blocked by #${blocking[blocking.length - 1]}`
            : "Blocked by parent",
        tone: "warning",
      };
    case "parent_draft":
      return { text: "Parent is draft", tone: "warning" };
    case "parent_merged_retarget_needed":
      return { text: "Retarget to trunk", tone: "accent" };
    case "cycle_detected":
      return { text: "Stack cycle", tone: "danger" };
    default:
      return { text: "Standalone", tone: "neutral" };
  }
}

function buildClientStackGroups(items: InboxPullRequestItem[]): InboxStackGroup[] {
  const map = new Map<string, InboxPullRequestItem[]>();
  for (const item of items) {
    const key = `${item.repository}#${item.stack.root_pr_number}`;
    const existing = map.get(key) ?? [];
    existing.push(item);
    map.set(key, existing);
  }
  const groups: InboxStackGroup[] = [];
  for (const [groupId, prs] of map.entries()) {
    const ordered = [...prs].sort(
      (a, b) =>
        a.stack.position_in_chain - b.stack.position_in_chain ||
        a.pr_number - b.pr_number,
    );
    const first = ordered[0]!;
    groups.push({
      group_id: groupId,
      repository: first.repository,
      root_pr_number: first.stack.root_pr_number,
      trunk_branch: first.base_ref,
      is_stacked: ordered.length > 1 || first.stack.is_stacked,
      chain_depth: Math.max(...ordered.map((p) => p.stack.chain_depth)),
      prs: ordered,
    });
  }
  return groups;
}

function PrRowCard({
  item,
  indentLevel = 0,
  onTriggerReview,
  onInspect,
}: {
  item: InboxPullRequestItem;
  indentLevel?: number;
  onTriggerReview: (item: InboxPullRequestItem) => void;
  onInspect: (item: InboxPullRequestItem) => void;
}) {
  const ciTone: "live" | "warning" | "offline" =
    item.ci_state === "passing"
      ? "live"
      : item.ci_state === "pending"
        ? "warning"
        : "offline";
  const stackBadge = readinessLabel(
    item.stack.readiness,
    item.stack.blocking_ancestors,
  );

  return (
    <div
      className="flex flex-col md:flex-row md:items-center justify-between gap-3 px-4 py-3.5 or-transition"
      style={{
        marginLeft: `${Math.min(3, indentLevel) * 24}px`,
        borderRadius: "10px",
        backgroundColor: "var(--or-bg-surface)",
        border: "1px solid var(--or-border-subtle)",
      }}
    >
      <div className="space-y-1.5 min-w-0">
        {/* Top line: Repo + PR number + Title */}
        <div className="flex flex-wrap items-center gap-2">
          {indentLevel > 0 ? (
            <CornerDownRight
              size={14}
              style={{ color: "var(--or-accent-hover)" }}
              aria-hidden="true"
            />
          ) : (
            <GitPullRequest
              size={15}
              style={{
                color:
                  item.state === "draft"
                    ? "var(--or-text-muted)"
                    : "var(--or-status-ok)",
              }}
              aria-hidden="true"
            />
          )}
          <span
            className="text-xs or-mono"
            style={{ color: "var(--or-text-secondary)" }}
          >
            {item.repository}#{item.pr_number}
          </span>
          <span className="text-sm font-semibold truncate">{item.title}</span>
          {item.state === "draft" ? <Badge tone="neutral">Draft</Badge> : null}
          {item.review_status === "queued" ? (
            <Badge tone="accent">Review Queued</Badge>
          ) : null}
        </div>

        {/* Second line: Branch flow + Stack position + Author + Churn */}
        <div
          className="flex flex-wrap items-center gap-2.5 text-xs"
          style={{ color: "var(--or-text-muted)" }}
        >
          <span className="inline-flex items-center gap-1 or-mono">
            <GitBranch size={12} />
            {item.base_ref}
            <ArrowRight size={11} />
            {item.head_ref}
          </span>
          {item.stack.is_stacked ? (
            <>
              <Badge tone="accent">
                Slice {item.stack.position_in_chain}/{item.stack.chain_depth}
              </Badge>
              <Badge tone={stackBadge.tone}>{stackBadge.text}</Badge>
            </>
          ) : null}
          <span>by @{item.author_login}</span>
          <span className="or-mono" style={{ color: "var(--or-status-ok)" }}>
            +{item.additions}
          </span>
          <span className="or-mono" style={{ color: "var(--or-status-danger)" }}>
            -{item.deletions}
          </span>
          <span className="or-tabular">{item.changed_files_count} files</span>
        </div>
      </div>

      {/* Right telemetry & quick actions */}
      <div className="flex flex-wrap items-center gap-2 shrink-0">
        <Badge tone={gradeTone(item.quality_gate_grade, item.quality_gate_passed)}>
          Gate {item.quality_gate_grade}
        </Badge>

        <Badge tone={item.confidence_score >= 4 ? "success" : "warning"}>
          Conf {item.confidence_score}/5
        </Badge>

        <Badge tone="neutral">Effort {item.effort_score}/5</Badge>

        {item.findings.total > 0 ? (
          <Badge
            tone={
              item.findings.critical > 0 || item.findings.high > 0
                ? "danger"
                : "warning"
            }
          >
            <AlertTriangle size={11} />
            {item.findings.total} finding{item.findings.total === 1 ? "" : "s"}
          </Badge>
        ) : (
          <Badge tone="success">
            <CheckCircle2 size={11} />0 findings
          </Badge>
        )}

        <span
          className="inline-flex items-center gap-1.5 px-2 py-0.5 text-xs"
          style={{ color: "var(--or-text-secondary)" }}
          title={`CI: ${item.ci_state}`}
        >
          <StatusDot tone={ciTone} />
          <span className="capitalize">{item.ci_state}</span>
        </span>

        <Button
          variant="ghost"
          size="sm"
          aria-label={`Re-run review on #${item.pr_number}`}
          onClick={() => onTriggerReview(item)}
        >
          <RefreshCw size={13} />
          Re-run
        </Button>

        <Button
          variant="secondary"
          size="sm"
          aria-label={`Inspect PR #${item.pr_number}`}
          onClick={() => onInspect(item)}
        >
          <Eye size={13} />
          Inspect
        </Button>
      </div>
    </div>
  );
}

export function UnifiedPrInboxView({
  onOpenPrInspector,
}: {
  onOpenPrInspector?: (item: InboxPullRequestItem) => void;
}) {
  const { demoMode } = useAuth();
  const [allItems, setAllItems] = useState<InboxPullRequestItem[]>(SEED_INBOX_PRS);
  const [activeBucket, setActiveBucket] = useState<"all" | TriageBucket>("all");
  const [repoFilter, setRepoFilter] = useState<string>("all");
  const [gradeFilter, setGradeFilter] = useState<string>("all");
  const [stackedOnly, setStackedOnly] = useState<boolean>(false);
  const [viewMode, setViewMode] = useState<"stacks" | "flat">("stacks");
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [selectedPreviewPr, setSelectedPreviewPr] =
    useState<InboxPullRequestItem | null>(null);
  const [banner, setBanner] = useState<string | null>(null);

  const loadInboxFromApi = useCallback(async () => {
    if (demoMode) {
      return;
    }
    try {
      const data = await apiRequest<InboxQueryResponse>("/api/v1/inbox/prs");
      if (data.items.length > 0) {
        setAllItems(data.items);
      }
    } catch {
      // keep preview items if offline
    }
  }, [demoMode]);

  useEffect(() => {
    void loadInboxFromApi();
  }, [loadInboxFromApi]);

  const repositories = useMemo(
    () => Array.from(new Set(allItems.map((i) => i.repository))).sort(),
    [allItems],
  );

  // Filter before bucket tabs so bucket tab counts stay accurate to current search/repo/grade
  const preBucketItems = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return allItems.filter((item) => {
      if (repoFilter !== "all" && item.repository !== repoFilter) {
        return false;
      }
      if (gradeFilter !== "all" && item.quality_gate_grade !== gradeFilter) {
        return false;
      }
      if (stackedOnly && !item.stack.is_stacked) {
        return false;
      }
      if (q) {
        const hay =
          `#${item.pr_number} ${item.title} ${item.repository} ${item.author_login} ${item.head_ref} ${item.base_ref}`.toLowerCase();
        if (!hay.includes(q)) {
          return false;
        }
      }
      return true;
    });
  }, [allItems, gradeFilter, repoFilter, searchQuery, stackedOnly]);

  const bucketCounts = useMemo(() => {
    const counts: Record<string, number> = { all: preBucketItems.length };
    for (const tab of BUCKET_TABS) {
      if (tab.id !== "all") {
        counts[tab.id] = preBucketItems.filter(
          (i) => i.triage_bucket === tab.id,
        ).length;
      }
    }
    return counts;
  }, [preBucketItems]);

  const visibleItems = useMemo(
    () =>
      activeBucket === "all"
        ? preBucketItems
        : preBucketItems.filter((i) => i.triage_bucket === activeBucket),
    [activeBucket, preBucketItems],
  );

  const stackGroups = useMemo(
    () => buildClientStackGroups(visibleItems),
    [visibleItems],
  );

  const handleTriggerReview = async (target: InboxPullRequestItem) => {
    setBanner(null);
    if (!demoMode) {
      try {
        const [owner, repo] = target.repository.split("/");
        const res = await apiRequest<{ pull_request: InboxPullRequestItem }>(
          `/api/v1/inbox/prs/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}/${target.pr_number}/trigger-review`,
          {
            method: "POST",
            body: JSON.stringify({ detection_mode: target.detection_mode }),
          },
        );
        setAllItems((prev) =>
          prev.map((p) =>
            p.repository === target.repository && p.pr_number === target.pr_number
              ? res.pull_request
              : p,
          ),
        );
        setBanner(
          `Queued AI review for ${target.repository}#${target.pr_number} (${target.detection_mode} mode).`,
        );
        return;
      } catch (err) {
        setBanner(
          err instanceof ApiHttpError ? err.detail : "Failed to enqueue review.",
        );
        return;
      }
    }
    setAllItems((prev) =>
      prev.map((p) =>
        p.repository === target.repository && p.pr_number === target.pr_number
          ? { ...p, review_status: "queued" }
          : p,
      ),
    );
    setBanner(
      `Queued AI review for ${target.repository}#${target.pr_number} (${target.detection_mode} mode).`,
    );
  };

  const handleInspect = (target: InboxPullRequestItem) => {
    if (onOpenPrInspector) {
      onOpenPrInspector(target);
      return;
    }
    setSelectedPreviewPr(target);
  };

  return (
    <div className="mx-auto max-w-7xl space-y-5">
      {banner ? (
        <div
          role="status"
          className="px-4 py-2.5 text-xs font-medium"
          style={{
            borderRadius: "8px",
            backgroundColor: "var(--or-accent-soft)",
            color: "var(--or-accent-hover)",
            border: "1px solid rgba(99, 102, 241, 0.35)",
          }}
        >
          {banner}
        </div>
      ) : null}

      {/* Triage Bucket Tabs */}
      <div
        role="tablist"
        aria-label="PR triage buckets"
        className="flex flex-wrap items-center gap-1.5"
      >
        {BUCKET_TABS.map((tab) => {
          const active = activeBucket === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setActiveBucket(tab.id)}
              className="inline-flex items-center gap-2 px-3 py-1.5 text-xs font-medium cursor-pointer or-tabular or-transition or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: active
                  ? "var(--or-bg-elevated)"
                  : "var(--or-bg-surface)",
                color: active ? "var(--or-text-primary)" : "var(--or-text-secondary)",
                border: active
                  ? "1px solid var(--or-border-strong)"
                  : "1px solid var(--or-border-subtle)",
              }}
            >
              <span>{tab.label}</span>
              <Badge tone={active ? "accent" : "neutral"}>
                {bucketCounts[tab.id] ?? 0}
              </Badge>
            </button>
          );
        })}
      </div>

      {/* Filter & View Mode Toolbar */}
      <SurfaceCard className="p-3.5 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2.5 flex-1 min-w-[240px]">
          <div className="relative flex-1 min-w-[200px] max-w-sm">
            <Search
              size={14}
              className="absolute left-3 top-1/2 -translate-y-1/2"
              style={{ color: "var(--or-text-muted)" }}
            />
            <input
              type="text"
              value={searchQuery}
              onChange={(ev) => setSearchQuery(ev.target.value)}
              placeholder="Filter by title, #PR, @author, or branch..."
              aria-label="Search pull requests"
              className="w-full pl-8 pr-3 py-1.5 text-xs or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />
          </div>

          <select
            aria-label="Filter by repository"
            value={repoFilter}
            onChange={(ev) => setRepoFilter(ev.target.value)}
            className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-canvas)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          >
            <option value="all">All repositories</option>
            {repositories.map((repo) => (
              <option key={repo} value={repo}>
                {repo}
              </option>
            ))}
          </select>

          <select
            aria-label="Filter by Quality Gate grade"
            value={gradeFilter}
            onChange={(ev) => setGradeFilter(ev.target.value)}
            className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-canvas)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          >
            <option value="all">All Gate Grades</option>
            <option value="A">Grade A</option>
            <option value="B">Grade B</option>
            <option value="C">Grade C</option>
            <option value="D">Grade D</option>
            <option value="E">Grade E</option>
            <option value="F">Grade F</option>
          </select>

          <button
            type="button"
            role="checkbox"
            aria-checked={stackedOnly}
            onClick={() => setStackedOnly((prev) => !prev)}
            className="px-2.5 py-1.5 text-xs font-medium cursor-pointer or-transition or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: stackedOnly
                ? "var(--or-accent-soft)"
                : "var(--or-bg-canvas)",
              color: stackedOnly
                ? "var(--or-accent-hover)"
                : "var(--or-text-secondary)",
              border: stackedOnly
                ? "1px solid rgba(99, 102, 241, 0.45)"
                : "1px solid var(--or-border-subtle)",
            }}
          >
            Stacked Only
          </button>
        </div>

        {/* Stacked PR Trees vs Flat Queue Mode Switch */}
        <div className="flex items-center gap-1.5">
          <Button
            variant={viewMode === "stacks" ? "primary" : "secondary"}
            size="sm"
            onClick={() => setViewMode("stacks")}
          >
            <Layers size={13} />
            Stacked Trees
          </Button>
          <Button
            variant={viewMode === "flat" ? "primary" : "secondary"}
            size="sm"
            onClick={() => setViewMode("flat")}
          >
            <List size={13} />
            Flat Queue
          </Button>
        </div>
      </SurfaceCard>

      {/* Selected PR Quick Preview Banner (when inspector callback not overridden) */}
      {selectedPreviewPr ? (
        <SurfaceCard className="flex flex-wrap items-center justify-between gap-3">
          <div className="space-y-1">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <span>
                Selected: {selectedPreviewPr.repository}#
                {selectedPreviewPr.pr_number}
              </span>
              <Badge tone="accent">{selectedPreviewPr.approvability_verdict}</Badge>
            </div>
            <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
              {selectedPreviewPr.title} | Head SHA{" "}
              <code className="or-mono">
                {selectedPreviewPr.head_sha.slice(0, 7)}
              </code>{" "}
              | Detection Mode: <code>{selectedPreviewPr.detection_mode}</code>
            </div>
          </div>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setSelectedPreviewPr(null)}
          >
            Close Preview
          </Button>
        </SurfaceCard>
      ) : null}

      {/* PR Queue Viewport */}
      {visibleItems.length === 0 ? (
        <SurfaceCard className="py-12 text-center text-sm">
          No pull requests match the selected triage bucket and filters.
        </SurfaceCard>
      ) : viewMode === "flat" ? (
        <div className="space-y-2.5">
          {visibleItems.map((item) => (
            <PrRowCard
              key={`${item.repository}#${item.pr_number}`}
              item={item}
              onTriggerReview={(pr) => void handleTriggerReview(pr)}
              onInspect={handleInspect}
            />
          ))}
        </div>
      ) : (
        <div className="space-y-4">
          {stackGroups.map((group) => (
            <div key={group.group_id} className="space-y-2">
              {group.is_stacked ? (
                <div className="flex items-center gap-2 px-1 text-xs font-medium">
                  <Layers size={13} style={{ color: "var(--or-accent-hover)" }} />
                  <span>
                    Stack Root #{group.root_pr_number} ({group.repository})
                  </span>
                  <Badge tone="accent">{group.chain_depth}-PR chain</Badge>
                </div>
              ) : null}
              {group.prs.map((item) => (
                <PrRowCard
                  key={`${item.repository}#${item.pr_number}`}
                  item={item}
                  indentLevel={
                    group.is_stacked
                      ? Math.max(0, item.stack.position_in_chain - 1)
                      : 0
                  }
                  onTriggerReview={(pr) => void handleTriggerReview(pr)}
                  onInspect={handleInspect}
                />
              ))}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
