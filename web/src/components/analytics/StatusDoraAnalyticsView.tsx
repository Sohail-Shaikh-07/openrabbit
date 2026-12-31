import {
  Activity,
  BarChart3,
  ClipboardCopy,
  GitMerge,
  Layers,
  Send,
  Tag,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiHttpError, apiRequest } from "../../lib/apiClient";
import { useAuth } from "../../stores/authStore";
import type {
  DigestCadenceKind,
  DigestPreviewResponse,
  DoraPerformanceTier,
  EffortMode,
  FocusCategory,
  PrSizeBucket,
  RepositoryAnalyticsResponse,
} from "../../types/analytics";
import { Badge, Button, SurfaceCard, type BadgeTone } from "../ui/Primitives";

type AnalyticsTab = "status" | "releases" | "dora" | "digests";

const FOCUS_ORDER: readonly FocusCategory[] = [
  "feature",
  "security",
  "bugfix",
  "refactor",
  "testing",
  "docs",
  "infra",
];

const SIZE_ORDER: readonly PrSizeBucket[] = ["xs", "s", "m", "l", "xl"];

function buildDemoAnalytics(effortMode: EffortMode): RepositoryAnalyticsResponse {
  const isShipped = effortMode === "shipped";
  const estMinutes = isShipped ? 465 : 540;
  return {
    repository: "Sohail-Shaikh-07/openrabbit",
    is_default: true,
    executive_status: {
      repository: "Sohail-Shaikh-07/openrabbit",
      enabled: true,
      effort_mode: effortMode,
      period_start: "2026-12-17T00:00:00Z",
      period_end: "2026-12-31T23:59:59Z",
      release_ref_patterns: ["v[0-9]*", "release/*", "hotfix/*"],
      matched_release_refs: ["v2.3.0"],
      executive_summary: isShipped
        ? "Shipped 3 squash-deduplicated pull requests across Analytics and Web Platform Auth (7.8 person-hours landed), anchored by the v2.3.0 Security & Engineering Intelligence release."
        : "Tracked 4 commits and 3 merged pull requests across Analytics, Web Platform Auth, and E2E prototyping (9.0 person-hours tracked across main and active feature branches).",
      total_commits: isShipped ? 3 : 4,
      shipped_units: 3,
      merged_pr_count: 3,
      active_contributors: 2,
      total_additions: isShipped ? 2520 : 2605,
      total_deletions: isShipped ? 38 : 42,
      estimated_person_minutes: estMinutes,
      tracked_person_minutes: 540,
      shipped_person_minutes: 465,
      focus: {
        total_minutes: estMinutes,
        total_commits: isShipped ? 3 : 4,
        dominant_category: "feature",
        minutes_by_category: {
          feature: isShipped ? 300 : 345,
          security: 135,
          bugfix: 0,
          refactor: 0,
          testing: isShipped ? 30 : 60,
          docs: 0,
          infra: 0,
        },
        commits_by_category: {
          feature: 2,
          security: 1,
          bugfix: 0,
          refactor: 0,
          testing: isShipped ? 0 : 1,
          docs: 0,
          infra: 0,
        },
        percentage_by_category: {
          feature: isShipped ? 64.5 : 63.9,
          security: isShipped ? 29.0 : 25.0,
          bugfix: 0,
          refactor: 0,
          testing: isShipped ? 6.5 : 11.1,
          docs: 0,
          infra: 0,
        },
      },
      areas: [
        {
          area_id: "area-analytics",
          name: "analytics",
          commit_count: 2,
          shipped_commit_count: 2,
          pull_request_numbers: [377, 379],
          contributors: ["sohail-shaikh-07"],
          changed_files_count: 4,
          additions: 1800,
          deletions: 30,
          estimated_person_minutes: 330,
          shipped_person_minutes: 330,
          focus: {
            total_minutes: 330,
            total_commits: 2,
            dominant_category: "feature",
            minutes_by_category: { feature: 300, security: 0, bugfix: 0, refactor: 0, testing: 30, docs: 0, infra: 0 },
            commits_by_category: { feature: 2, security: 0, bugfix: 0, refactor: 0, testing: 0, docs: 0, infra: 0 },
            percentage_by_category: { feature: 90.9, security: 0, bugfix: 0, refactor: 0, testing: 9.1, docs: 0, infra: 0 },
          },
          highlights: [
            "Shipped Executive Status workstream clustering and Release Ref Pattern slicer (#377).",
            "Added 4-key DORA scorecard and scheduled Slack/Discord digest engine (#379).",
          ],
          summary: "Delivered Executive Status workstream clustering, Release Ref timelines, and 4-key DORA digest delivery.",
        },
        {
          area_id: "area-api-auth",
          name: "api-auth",
          commit_count: 1,
          shipped_commit_count: 1,
          pull_request_numbers: [383],
          contributors: ["alex-sec"],
          changed_files_count: 2,
          additions: 720,
          deletions: 8,
          estimated_person_minutes: 135,
          shipped_person_minutes: 135,
          focus: {
            total_minutes: 135,
            total_commits: 1,
            dominant_category: "security",
            minutes_by_category: { feature: 0, security: 135, bugfix: 0, refactor: 0, testing: 0, docs: 0, infra: 0 },
            commits_by_category: { feature: 0, security: 1, bugfix: 0, refactor: 0, testing: 0, docs: 0, infra: 0 },
            percentage_by_category: { feature: 0, security: 100, bugfix: 0, refactor: 0, testing: 0, docs: 0, infra: 0 },
          },
          highlights: [
            "Hardened Web Platform GitHub OAuth 2.0 + PKCE and session-bound HMAC CSRF tokens (#383).",
          ],
          summary: "Implemented GitHub OAuth PKCE login, 4-tier RBAC, and session-bound CSRF validation.",
        },
      ],
      contributors: [
        {
          author_login: "sohail-shaikh-07",
          display_name: "Sohail Shaikh",
          commit_count: 2,
          shipped_unit_count: 2,
          merged_pr_count: 2,
          additions: 1800,
          deletions: 30,
          estimated_person_minutes: 330,
          shipped_person_minutes: 330,
          areas_touched: ["analytics"],
          dominant_focus: "feature",
          productivity_score: 92.4,
        },
        {
          author_login: "alex-sec",
          display_name: "Alex Security",
          commit_count: isShipped ? 1 : 2,
          shipped_unit_count: 1,
          merged_pr_count: 1,
          additions: isShipped ? 720 : 805,
          deletions: isShipped ? 8 : 12,
          estimated_person_minutes: isShipped ? 135 : 210,
          shipped_person_minutes: 135,
          areas_touched: ["api-auth"],
          dominant_focus: "security",
          productivity_score: 78.6,
        },
      ],
      release_windows: [
        {
          release_ref: "Unreleased",
          short_ref: "Unreleased",
          ref_kind: "unknown",
          window_start: "2026-12-30T08:00:00Z",
          released_at: null,
          is_unreleased: true,
          commit_shas: ["1da8f6dc3d4e5f"],
          pull_request_numbers: [383],
          contributors: ["alex-sec"],
          estimated_person_minutes: 135,
          focus: {
            total_minutes: 135,
            total_commits: 1,
            dominant_category: "security",
            minutes_by_category: { feature: 0, security: 135, bugfix: 0, refactor: 0, testing: 0, docs: 0, infra: 0 },
            commits_by_category: { feature: 0, security: 1, bugfix: 0, refactor: 0, testing: 0, docs: 0, infra: 0 },
            percentage_by_category: { feature: 0, security: 100, bugfix: 0, refactor: 0, testing: 0, docs: 0, infra: 0 },
          },
          highlights: ["Web Platform GitHub OAuth PKCE, RBAC, and Active Sessions API (#383)."],
          summary: "1 merged pull request queued toward v2.4.0.",
        },
        {
          release_ref: "refs/tags/v2.3.0",
          short_ref: "v2.3.0",
          ref_kind: "tag",
          window_start: "2026-12-17T00:00:00Z",
          released_at: "2026-12-30T08:00:00Z",
          is_unreleased: false,
          commit_shas: ["10f1869a1b2c3d", "69b2f09b2c3d4e"],
          pull_request_numbers: [377, 379],
          contributors: ["sohail-shaikh-07"],
          estimated_person_minutes: 330,
          focus: {
            total_minutes: 330,
            total_commits: 2,
            dominant_category: "feature",
            minutes_by_category: { feature: 300, security: 0, bugfix: 0, refactor: 0, testing: 30, docs: 0, infra: 0 },
            commits_by_category: { feature: 2, security: 0, bugfix: 0, refactor: 0, testing: 0, docs: 0, infra: 0 },
            percentage_by_category: { feature: 90.9, security: 0, bugfix: 0, refactor: 0, testing: 9.1, docs: 0, infra: 0 },
          },
          highlights: [
            "Executive Status workstream & Release Ref Pattern generator (#377).",
            "DORA metrics and Slack/Discord scheduled digests (#379).",
          ],
          summary: "2 merged pull requests shipped in tag v2.3.0.",
        },
      ],
    },
    status_markdown:
      "## Executive Status: Sohail-Shaikh-07/openrabbit\n\n- Overall DORA Tier: Elite\n- Shipped PRs: 3 (#377, #379, #383)",
    dora: {
      repository: "Sohail-Shaikh-07/openrabbit",
      deployment_source: "events",
      total_deployments: 3,
      successful_deployments: 3,
      failed_deployments: 0,
      deployments_per_day: 1.2,
      deployments_per_week: 8.4,
      deployment_frequency_tier: "elite",
      lead_time_changes_count: 3,
      lead_time_hours_median: 14.5,
      lead_time_hours_p90: 21.0,
      lead_time_tier: "elite",
      change_failure_rate_pct: 0.0,
      change_failure_rate_tier: "elite",
      resolved_incidents_count: 0,
      open_incidents_count: 0,
      mttr_hours_mean: 0.4,
      mttr_hours_median: 0.4,
      mttr_tier: "elite",
      overall_tier: "elite",
    },
    velocity: {
      opened_prs: 3,
      merged_prs: 3,
      closed_unmerged_prs: 0,
      reviews_per_day: 1.8,
      time_to_first_review_hours_median: 0.03,
      time_to_first_ai_review_minutes_median: 1.8,
      merge_turnaround_hours_median: 2.8,
      merge_turnaround_hours_p90: 3.0,
      average_review_cycles: 1.2,
      pr_size_distribution: { xs: 0, s: 0, m: 1, l: 2, xl: 0 },
      ai_findings_detected: 5,
      ai_findings_fixed: 5,
      ai_fix_resolution_rate_pct: 100.0,
      auto_approved_prs: 1,
      auto_approval_rate_pct: 33.3,
    },
  };
}

function tierBadgeTone(tier: DoraPerformanceTier): BadgeTone {
  switch (tier) {
    case "elite":
      return "success";
    case "high":
      return "accent";
    case "medium":
      return "warning";
    case "low":
      return "danger";
    default:
      return "neutral";
  }
}

function formatHoursFromMinutes(mins: number): string {
  return `${(mins / 60).toFixed(1)}h`;
}

export function StatusDoraAnalyticsView() {
  const { demoMode } = useAuth();
  const [selectedRepo, setSelectedRepo] = useState<string>("Sohail-Shaikh-07/openrabbit");
  const [effortMode, setEffortMode] = useState<EffortMode>("shipped");
  const [activeTab, setActiveTab] = useState<AnalyticsTab>("status");
  const [analytics, setAnalytics] = useState<RepositoryAnalyticsResponse>(() =>
    buildDemoAnalytics("shipped"),
  );
  const [digestCadence, setDigestCadence] = useState<DigestCadenceKind>("weekly");
  const [digestChannel, setDigestChannel] = useState<"slack" | "discord">("slack");
  const [digestPreview, setDigestPreview] = useState<DigestPreviewResponse | null>(null);
  const [banner, setBanner] = useState<string | null>(null);

  const loadAnalytics = useCallback(
    async (mode: EffortMode) => {
      if (demoMode) {
        setAnalytics(buildDemoAnalytics(mode));
        return;
      }
      const [owner, repo] = selectedRepo.split("/");
      try {
        const res = await apiRequest<RepositoryAnalyticsResponse>(
          `/api/v1/analytics/repositories/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}?effort_mode=${mode}`,
        );
        setAnalytics(res);
      } catch {
        setAnalytics(buildDemoAnalytics(mode));
      }
    },
    [demoMode, selectedRepo],
  );

  useEffect(() => {
    void loadAnalytics(effortMode);
  }, [effortMode, loadAnalytics]);

  const demoDigestPayload = useMemo(() => {
    if (digestPreview) {
      return digestChannel === "slack"
        ? digestPreview.slack_payload
        : digestPreview.discord_payload;
    }
    if (digestChannel === "slack") {
      return {
        text: `OpenRabbit Engineering Digest: ${selectedRepo} (2026-W53)`,
        blocks: [
          {
            type: "header",
            text: {
              type: "plain_text",
              text: `OpenRabbit Engineering Digest: ${selectedRepo} (${digestCadence})`,
            },
          },
          {
            type: "section",
            text: {
              type: "mrkdwn",
              text: `*DORA Tier*: \`${analytics.dora.overall_tier.toUpperCase()}\` | *Merged PRs*: \`${analytics.velocity.merged_prs}\` | *AI Fix Rate*: \`${analytics.velocity.ai_fix_resolution_rate_pct ?? 100}%\``,
            },
          },
        ],
      };
    }
    return {
      allowed_mentions: { parse: [] },
      embeds: [
        {
          title: `OpenRabbit Digest: ${selectedRepo} (${digestCadence})`,
          description: analytics.executive_status.executive_summary,
          color: 1096065,
        },
      ],
    };
  }, [analytics, digestCadence, digestChannel, digestPreview, selectedRepo]);

  const handleRefreshDigestPreview = async (nextCadence = digestCadence) => {
    setBanner(null);
    if (!demoMode) {
      try {
        const res = await apiRequest<DigestPreviewResponse>(
          "/api/v1/analytics/digest-preview",
          {
            method: "POST",
            body: JSON.stringify({
              repository: selectedRepo,
              cadence: nextCadence,
              effort_mode: effortMode,
            }),
          },
        );
        setDigestPreview(res);
        setBanner(`Generated ${res.cadence} Slack & Discord digest preview.`);
        return;
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Digest preview failed.");
        return;
      }
    }
    setBanner(`Generated ${nextCadence} Slack & Discord digest preview.`);
  };

  const { executive_status: exec, dora, velocity } = analytics;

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
            border: "1px solid var(--or-border-strong)",
          }}
        >
          {banner}
        </div>
      ) : null}

      {/* Top Controls: Repo + Effort Mode Switcher */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <Activity size={18} style={{ color: "var(--or-accent-hover)" }} />
          <h2 className="text-base font-semibold">
            Engineering Status & DORA ({analytics.repository})
          </h2>
          <Badge tone={tierBadgeTone(dora.overall_tier)}>
            DORA {dora.overall_tier.toUpperCase()}
          </Badge>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-1">
            <Button
              variant={effortMode === "shipped" ? "primary" : "secondary"}
              size="sm"
              onClick={() => setEffortMode("shipped")}
            >
              Shipped Effort
            </Button>
            <Button
              variant={effortMode === "all" ? "primary" : "secondary"}
              size="sm"
              onClick={() => setEffortMode("all")}
            >
              All Tracked Effort
            </Button>
          </div>

          <select
            aria-label="Analytics repository"
            value={selectedRepo}
            onChange={(ev) => setSelectedRepo(ev.target.value)}
            className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-surface)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          >
            <option value="Sohail-Shaikh-07/openrabbit">Sohail-Shaikh-07/openrabbit</option>
            <option value="Sohail-Shaikh-07/ml-copilot">Sohail-Shaikh-07/ml-copilot</option>
          </select>
        </div>
      </div>

      {/* Top KPI Cards */}
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <SurfaceCard className="space-y-1">
          <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
            Estimated Engineering Effort ({effortMode})
          </div>
          <div className="text-2xl font-semibold or-tabular">
            {formatHoursFromMinutes(exec.estimated_person_minutes)}
          </div>
          <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
            {exec.estimated_person_minutes} person-minutes ({exec.active_contributors} contributors)
          </div>
        </SurfaceCard>

        <SurfaceCard className="space-y-1">
          <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
            Merged Pull Requests
          </div>
          <div className="text-2xl font-semibold or-tabular">{exec.merged_pr_count}</div>
          <div className="text-xs or-mono" style={{ color: "var(--or-text-secondary)" }}>
            +{exec.total_additions} / -{exec.total_deletions} lines
          </div>
        </SurfaceCard>

        <SurfaceCard className="space-y-1">
          <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
            Median First AI Review
          </div>
          <div className="text-2xl font-semibold or-tabular">
            {velocity.time_to_first_ai_review_minutes_median ?? 1.8}m
          </div>
          <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
            Merge turnaround median {velocity.merge_turnaround_hours_median ?? 2.8}h
          </div>
        </SurfaceCard>

        <SurfaceCard className="space-y-1">
          <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
            AI Finding Resolution Rate
          </div>
          <div className="text-2xl font-semibold or-tabular" style={{ color: "var(--or-status-ok)" }}>
            {velocity.ai_fix_resolution_rate_pct ?? 100}%
          </div>
          <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
            {velocity.ai_findings_fixed}/{velocity.ai_findings_detected} findings resolved pre-merge
          </div>
        </SurfaceCard>
      </div>

      {/* Section Tabs */}
      <div role="tablist" aria-label="Analytics sections" className="flex flex-wrap gap-1.5">
        {(
          [
            { id: "status", label: "Executive Status & Workstreams", icon: Layers },
            { id: "releases", label: `Release Ref Summaries (${exec.release_windows.length})`, icon: Tag },
            { id: "dora", label: "4-Key DORA & PR Velocity", icon: BarChart3 },
            { id: "digests", label: "Slack & Discord Digest Preview", icon: Send },
          ] as const
        ).map((t) => {
          const Icon = t.icon;
          const active = activeTab === t.id;
          return (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setActiveTab(t.id)}
              className="inline-flex items-center gap-2 px-3 py-1.5 text-xs font-medium cursor-pointer or-tabular or-transition or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: active ? "var(--or-bg-elevated)" : "var(--or-bg-surface)",
                color: active ? "var(--or-text-primary)" : "var(--or-text-secondary)",
                border: active
                  ? "1px solid var(--or-border-strong)"
                  : "1px solid var(--or-border-subtle)",
              }}
            >
              <Icon size={13} />
              <span>{t.label}</span>
            </button>
          );
        })}
      </div>

      {/* Tab 1: Executive Status & Workstreams */}
      {activeTab === "status" ? (
        <div className="space-y-4">
          <SurfaceCard className="space-y-2">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold">Executive Narrative</h3>
              <Badge tone="accent">mode: {exec.effort_mode}</Badge>
            </div>
            <p className="text-sm" style={{ color: "var(--or-text-secondary)" }}>
              {exec.executive_summary}
            </p>
          </SurfaceCard>

          <div className="grid gap-4 lg:grid-cols-[1.35fr_1fr]">
            <div className="space-y-3">
              <h3 className="text-sm font-semibold">Workstream Areas ({exec.areas.length})</h3>
              {exec.areas.map((area) => (
                <SurfaceCard key={area.area_id} className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-semibold or-mono">{area.name}</span>
                      {area.focus.dominant_category ? (
                        <Badge tone="accent">{area.focus.dominant_category}</Badge>
                      ) : null}
                    </div>
                    <span className="text-xs or-tabular" style={{ color: "var(--or-text-secondary)" }}>
                      {formatHoursFromMinutes(
                        effortMode === "shipped"
                          ? area.shipped_person_minutes
                          : area.estimated_person_minutes,
                      )}{" "}
                      | {area.pull_request_numbers.map((n) => `#${n}`).join(", ")}
                    </span>
                  </div>
                  <p className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
                    {area.summary}
                  </p>
                  <ul className="space-y-1 text-xs" style={{ color: "var(--or-text-muted)" }}>
                    {area.highlights.map((h) => (
                      <li key={h}>- {h}</li>
                    ))}
                  </ul>
                </SurfaceCard>
              ))}
            </div>

            <div className="space-y-4">
              <SurfaceCard className="space-y-2.5">
                <h3 className="text-sm font-semibold">7-Category Focus Breakdown</h3>
                {FOCUS_ORDER.map((cat) => {
                  const pct = exec.focus.percentage_by_category[cat] ?? 0;
                  const mins = exec.focus.minutes_by_category[cat] ?? 0;
                  return (
                    <div key={cat} className="space-y-1 text-xs">
                      <div className="flex items-center justify-between">
                        <span className="capitalize font-medium">{cat}</span>
                        <span className="or-tabular" style={{ color: "var(--or-text-secondary)" }}>
                          {pct.toFixed(1)}% ({mins}m)
                        </span>
                      </div>
                      <div
                        className="h-2 w-full overflow-hidden"
                        style={{
                          borderRadius: "6px",
                          backgroundColor: "var(--or-bg-canvas)",
                        }}
                      >
                        <div
                          className="h-full"
                          style={{
                            width: `${Math.min(100, pct)}%`,
                            backgroundColor: "var(--or-accent)",
                          }}
                        />
                      </div>
                    </div>
                  );
                })}
              </SurfaceCard>

              <SurfaceCard className="space-y-2">
                <h3 className="text-sm font-semibold">Contributor Activity</h3>
                {exec.contributors.map((c) => (
                  <div
                    key={c.author_login}
                    className="flex items-center justify-between py-1.5 text-xs"
                    style={{ borderTop: "1px solid var(--or-border-subtle)" }}
                  >
                    <div>
                      <span className="font-medium">@{c.author_login}</span>{" "}
                      <span style={{ color: "var(--or-text-muted)" }}>
                        ({c.merged_pr_count} PRs)
                      </span>
                    </div>
                    <Badge tone="neutral">
                      {formatHoursFromMinutes(
                        effortMode === "shipped"
                          ? c.shipped_person_minutes
                          : c.estimated_person_minutes,
                      )}
                    </Badge>
                  </div>
                ))}
              </SurfaceCard>
            </div>
          </div>
        </div>
      ) : null}

      {/* Tab 2: Release Ref Summaries */}
      {activeTab === "releases" ? (
        <div className="space-y-3">
          <SurfaceCard className="flex flex-wrap items-center gap-2 text-xs">
            <span className="font-medium">Configured Release Ref Patterns:</span>
            {exec.release_ref_patterns.map((pat) => (
              <Badge key={pat} tone="accent">
                {pat}
              </Badge>
            ))}
          </SurfaceCard>

          {exec.release_windows.map((win) => (
            <SurfaceCard key={win.release_ref} className="space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <GitMerge size={15} style={{ color: "var(--or-accent-hover)" }} />
                  <span className="text-sm font-semibold or-mono">{win.short_ref}</span>
                  <Badge tone={win.is_unreleased ? "warning" : "success"}>
                    {win.is_unreleased ? "Unreleased" : win.ref_kind}
                  </Badge>
                </div>
                <span className="text-xs or-tabular" style={{ color: "var(--or-text-secondary)" }}>
                  {win.pull_request_numbers.length} PRs | {formatHoursFromMinutes(win.estimated_person_minutes)}
                </span>
              </div>
              <p className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
                {win.summary}
              </p>
              <ul className="space-y-1 text-xs" style={{ color: "var(--or-text-muted)" }}>
                {win.highlights.map((h) => (
                  <li key={h}>- {h}</li>
                ))}
              </ul>
            </SurfaceCard>
          ))}
        </div>
      ) : null}

      {/* Tab 3: 4-Key DORA & PR Velocity */}
      {activeTab === "dora" ? (
        <div className="space-y-4">
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <SurfaceCard className="space-y-1.5">
              <div className="flex items-center justify-between text-xs">
                <span style={{ color: "var(--or-text-secondary)" }}>Deployment Frequency</span>
                <Badge tone={tierBadgeTone(dora.deployment_frequency_tier)}>
                  {dora.deployment_frequency_tier}
                </Badge>
              </div>
              <div className="text-xl font-semibold or-tabular">
                {dora.deployments_per_week}/wk
              </div>
              <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                {dora.successful_deployments}/{dora.total_deployments} successful deployments
              </div>
            </SurfaceCard>

            <SurfaceCard className="space-y-1.5">
              <div className="flex items-center justify-between text-xs">
                <span style={{ color: "var(--or-text-secondary)" }}>Lead Time for Changes</span>
                <Badge tone={tierBadgeTone(dora.lead_time_tier)}>{dora.lead_time_tier}</Badge>
              </div>
              <div className="text-xl font-semibold or-tabular">
                {dora.lead_time_hours_median ?? 0}h
              </div>
              <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                p90: {dora.lead_time_hours_p90 ?? 0}h across {dora.lead_time_changes_count} changes
              </div>
            </SurfaceCard>

            <SurfaceCard className="space-y-1.5">
              <div className="flex items-center justify-between text-xs">
                <span style={{ color: "var(--or-text-secondary)" }}>Change Failure Rate</span>
                <Badge tone={tierBadgeTone(dora.change_failure_rate_tier)}>
                  {dora.change_failure_rate_tier}
                </Badge>
              </div>
              <div className="text-xl font-semibold or-tabular">
                {dora.change_failure_rate_pct ?? 0}%
              </div>
              <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                {dora.failed_deployments} failed deployments
              </div>
            </SurfaceCard>

            <SurfaceCard className="space-y-1.5">
              <div className="flex items-center justify-between text-xs">
                <span style={{ color: "var(--or-text-secondary)" }}>Mean Time to Restore</span>
                <Badge tone={tierBadgeTone(dora.mttr_tier)}>{dora.mttr_tier}</Badge>
              </div>
              <div className="text-xl font-semibold or-tabular">
                {dora.mttr_hours_median ?? 0}h
              </div>
              <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                {dora.open_incidents_count} open incidents
              </div>
            </SurfaceCard>
          </div>

          <SurfaceCard className="space-y-3">
            <h3 className="text-sm font-semibold">Pull Request Size & Turnaround Velocity</h3>
            <div className="grid gap-3 sm:grid-cols-5 text-xs">
              {SIZE_ORDER.map((bucket) => (
                <div
                  key={bucket}
                  className="p-3 space-y-1"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                >
                  <div className="uppercase font-semibold">{bucket}</div>
                  <div className="text-lg font-semibold or-tabular">
                    {velocity.pr_size_distribution[bucket] ?? 0} PRs
                  </div>
                </div>
              ))}
            </div>
            <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
              Auto-approval rate: <strong className="or-tabular">{velocity.auto_approval_rate_pct ?? 0}%</strong> ({velocity.auto_approved_prs} PRs) | Average review cycles: <strong className="or-tabular">{velocity.average_review_cycles}</strong>
            </div>
          </SurfaceCard>
        </div>
      ) : null}

      {/* Tab 4: Slack & Discord Digest Preview */}
      {activeTab === "digests" ? (
        <SurfaceCard className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <select
                aria-label="Digest preview cadence"
                value={digestCadence}
                onChange={(ev) => {
                  const next = ev.target.value as DigestCadenceKind;
                  setDigestCadence(next);
                  void handleRefreshDigestPreview(next);
                }}
                className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              >
                <option value="daily">Daily Digest</option>
                <option value="weekly">Weekly Digest</option>
                <option value="biweekly">Biweekly Digest</option>
                <option value="monthly">Monthly Digest</option>
              </select>

              <Button
                variant={digestChannel === "slack" ? "primary" : "secondary"}
                size="sm"
                onClick={() => setDigestChannel("slack")}
              >
                Slack Block Kit
              </Button>
              <Button
                variant={digestChannel === "discord" ? "primary" : "secondary"}
                size="sm"
                onClick={() => setDigestChannel("discord")}
              >
                Discord Embed
              </Button>
            </div>

            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                void navigator.clipboard
                  ?.writeText(JSON.stringify(demoDigestPayload, null, 2))
                  .catch(() => undefined);
                setBanner(`Copied ${digestChannel} digest payload JSON.`);
              }}
            >
              <ClipboardCopy size={13} />
              Copy Payload JSON
            </Button>
          </div>

          <pre
            aria-label="Digest payload JSON"
            className="p-3 text-xs or-mono overflow-x-auto max-h-80"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-canvas)",
              border: "1px solid var(--or-border-subtle)",
            }}
          >
            {JSON.stringify(demoDigestPayload, null, 2)}
          </pre>
        </SurfaceCard>
      ) : null}
    </div>
  );
}
