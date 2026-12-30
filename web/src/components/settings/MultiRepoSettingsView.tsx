import { Check, Plus, RotateCcw, Save, Search, Sliders, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import { ApiHttpError, apiRequest } from "../../lib/apiClient";
import { useAuth } from "../../stores/authStore";
import type {
  ApprovabilityConclusion,
  ApprovabilityInvocation,
  ApprovabilityMode,
  BulkPatchDraft,
  CheckRunAgentsInvocation,
  CorrectnessInvocation,
  DetectionMode,
  GovernedRepoFields,
  ManagedRepositoryRecord,
  MinCommentSeverity,
  WorkspaceDefaultsRecord,
} from "../../types/governance";
import { Badge, Button, SurfaceCard, ToggleSwitch } from "../ui/Primitives";

const PREVIEW_REPOSITORIES: ManagedRepositoryRecord[] = [
  {
    full_name: "Sohail-Shaikh-07/openrabbit",
    default_branch: "main",
    updated_at: "2026-12-30T19:00:00Z",
    policy_inheritance_cleared: false,
    provenance: { "review.detection_mode": "local_repo" },
    effective: {
      correctness_invocation: "automatic",
      check_run_agents_invocation: "automatic_with_files",
      approvability_invocation: "automatic_with_file",
      status_summaries_enabled: true,
      detection_mode: "precise",
      min_comment_severity: "off",
      max_automatic_reviews_per_pr: 5,
      max_file_size_kb: 512,
      review_draft_prs: false,
      auto_merge_fix_prs: true,
      summarize_prs_on_github: true,
      auto_assign_reviewer: true,
      skip_dependabot: true,
      review_cross_repo_prs: false,
      skip_authors: ["dependabot[bot]"],
      skip_labels: ["skip-review"],
      skip_target_branches: ["gh-pages"],
      always_review_labels: ["always-review"],
      release_ref_patterns: ["v[0-9]*", "release/*"],
      approvability_min_blocking_severity: "medium",
      approvability_auto_rerun: true,
      approvability_conclusion: "neutral",
      approvability_mode: "permissive",
      approvability_preview: true,
      policy_repo: "Sohail-Shaikh-07/org-policies",
    },
  },
  {
    full_name: "Sohail-Shaikh-07/testing-openrabbit",
    default_branch: "main",
    updated_at: "2026-12-30T18:30:00Z",
    policy_inheritance_cleared: false,
    provenance: {},
    effective: {
      correctness_invocation: "manual",
      check_run_agents_invocation: "manual",
      approvability_invocation: "off",
      status_summaries_enabled: false,
      detection_mode: "budget",
      min_comment_severity: "medium",
      max_automatic_reviews_per_pr: 3,
      max_file_size_kb: 256,
      review_draft_prs: true,
      auto_merge_fix_prs: false,
      summarize_prs_on_github: false,
      auto_assign_reviewer: false,
      skip_dependabot: true,
      review_cross_repo_prs: false,
      skip_authors: [],
      skip_labels: [],
      skip_target_branches: [],
      always_review_labels: [],
      release_ref_patterns: ["v[0-9]*"],
      approvability_min_blocking_severity: "high",
      approvability_auto_rerun: false,
      approvability_conclusion: "neutral",
      approvability_mode: "strict",
      approvability_preview: true,
      policy_repo: null,
    },
  },
  {
    full_name: "Sohail-Shaikh-07/ml-copilot",
    default_branch: "main",
    updated_at: "2026-12-30T17:00:00Z",
    policy_inheritance_cleared: false,
    provenance: {},
    effective: {
      correctness_invocation: "automatic",
      check_run_agents_invocation: "automatic_with_files",
      approvability_invocation: "automatic_with_file",
      status_summaries_enabled: true,
      detection_mode: "balanced",
      min_comment_severity: "low",
      max_automatic_reviews_per_pr: null,
      max_file_size_kb: null,
      review_draft_prs: false,
      auto_merge_fix_prs: false,
      summarize_prs_on_github: true,
      auto_assign_reviewer: false,
      skip_dependabot: true,
      review_cross_repo_prs: false,
      skip_authors: [],
      skip_labels: ["wip"],
      skip_target_branches: [],
      always_review_labels: ["always-review"],
      release_ref_patterns: ["v[0-9]*", "release/*"],
      approvability_min_blocking_severity: "medium",
      approvability_auto_rerun: true,
      approvability_conclusion: "failure",
      approvability_mode: "permissive",
      approvability_preview: false,
      policy_repo: "Sohail-Shaikh-07/org-policies",
    },
  },
];

const PREVIEW_DEFAULTS: WorkspaceDefaultsRecord = {
  policy_repo: "Sohail-Shaikh-07/org-policies",
  policy_ref: "main",
  correctness_invocation: "automatic",
  check_run_agents_invocation: "automatic_with_files",
  approvability_invocation: "automatic_with_file",
  status_summaries_enabled: true,
  detection_mode: "balanced",
  min_comment_severity: "off",
  review_draft_prs: false,
  auto_merge_fix_prs: false,
  summarize_prs_on_github: true,
  auto_assign_reviewer: false,
  skip_dependabot: true,
  review_cross_repo_prs: false,
  approvability_min_blocking_severity: "medium",
  approvability_auto_rerun: true,
  approvability_conclusion: "neutral",
  approvability_mode: "permissive",
  approvability_preview: false,
};

interface FieldResolution<T> {
  isMixed: boolean;
  value: T | undefined;
}

function summarizeField<K extends keyof GovernedRepoFields>(
  repos: ManagedRepositoryRecord[],
  draft: BulkPatchDraft,
  key: K,
): FieldResolution<GovernedRepoFields[K]> {
  if (key in draft && draft[key] !== undefined) {
    return { isMixed: false, value: draft[key] as GovernedRepoFields[K] };
  }
  if (
    key === "policy_repo" &&
    (draft.clear_policy_inheritance || ("policy_repo" in draft && draft.policy_repo === null))
  ) {
    return { isMixed: false, value: null as GovernedRepoFields[K] };
  }
  if (repos.length === 0) {
    return { isMixed: false, value: undefined };
  }
  const first = repos[0]!.effective[key];
  const serializedFirst = JSON.stringify(first);
  for (let i = 1; i < repos.length; i += 1) {
    if (JSON.stringify(repos[i]!.effective[key]) !== serializedFirst) {
      return { isMixed: true, value: undefined };
    }
  }
  return { isMixed: false, value: first };
}

function ChipListEditor({
  title,
  description,
  addButtonLabel,
  placeholder,
  isMixed,
  items,
  onChange,
}: {
  title: string;
  description: string;
  addButtonLabel: string;
  placeholder: string;
  isMixed: boolean;
  items: string[];
  onChange: (next: string[]) => void;
}) {
  const [inputValue, setInputValue] = useState("");

  const handleAdd = () => {
    const trimmed = inputValue.trim();
    if (!trimmed) {
      return;
    }
    const base = isMixed ? [] : items;
    if (!base.includes(trimmed)) {
      onChange([...base, trimmed]);
    } else if (isMixed) {
      onChange([trimmed]);
    }
    setInputValue("");
  };

  return (
    <div
      className="pt-4 space-y-2"
      style={{ borderTop: "1px solid var(--or-border-subtle)" }}
    >
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <span className="text-sm font-medium">{title}</span>
          {isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
        </div>
        <Button
          variant="secondary"
          size="sm"
          onClick={handleAdd}
          disabled={!inputValue.trim()}
        >
          <Plus size={12} />
          {addButtonLabel}
        </Button>
      </div>
      <div className="flex gap-2">
        <input
          type="text"
          value={inputValue}
          onChange={(ev) => setInputValue(ev.target.value)}
          onKeyDown={(ev) => {
            if (ev.key === "Enter") {
              ev.preventDefault();
              handleAdd();
            }
          }}
          placeholder={placeholder}
          aria-label={title}
          className="w-full px-3 py-1.5 text-xs or-mono or-focus-ring"
          style={{
            borderRadius: "8px",
            backgroundColor: "var(--or-bg-canvas)",
            color: "var(--or-text-primary)",
            border: "1px solid var(--or-border-subtle)",
          }}
        />
      </div>
      {!isMixed && items.length > 0 ? (
        <div className="flex flex-wrap gap-1.5 pt-1">
          {items.map((chip) => (
            <span
              key={chip}
              className="inline-flex items-center gap-1 px-2 py-0.5 text-xs or-mono"
              style={{
                borderRadius: "6px",
                backgroundColor: "var(--or-bg-elevated)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              {chip}
              <button
                type="button"
                aria-label={`Remove ${chip}`}
                onClick={() => onChange(items.filter((x) => x !== chip))}
                className="p-0.5 cursor-pointer"
                style={{
                  color: "var(--or-text-muted)",
                  backgroundColor: "transparent",
                  border: "none",
                }}
              >
                <X size={11} />
              </button>
            </span>
          ))}
        </div>
      ) : null}
      <p className="text-xs m-0" style={{ color: "var(--or-text-muted)" }}>
        {description}
      </p>
    </div>
  );
}

export function MultiRepoSettingsView() {
  const { demoMode } = useAuth();
  const [repositories, setRepositories] = useState<ManagedRepositoryRecord[]>(
    PREVIEW_REPOSITORIES,
  );
  const [selectedNames, setSelectedNames] = useState<string[]>(() =>
    PREVIEW_REPOSITORIES.map((r) => r.full_name),
  );
  const [workspaceDefaults, setWorkspaceDefaults] =
    useState<WorkspaceDefaultsRecord>(PREVIEW_DEFAULTS);
  const [editingDefaults, setEditingDefaults] = useState<boolean>(false);
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [showAddRepo, setShowAddRepo] = useState<boolean>(false);
  const [newRepoInput, setNewRepoInput] = useState<string>("");
  const [draft, setDraft] = useState<BulkPatchDraft>({});
  const [policyInput, setPolicyInput] = useState<string>("");
  const [saving, setSaving] = useState<boolean>(false);
  const [banner, setBanner] = useState<{ tone: "ok" | "err"; text: string } | null>(null);

  const loadFromApi = useCallback(async () => {
    if (demoMode) {
      return;
    }
    try {
      const data = await apiRequest<{
        repositories: ManagedRepositoryRecord[];
        workspace_defaults: WorkspaceDefaultsRecord;
      }>("/api/v1/repos");
      if (data.repositories.length > 0) {
        setRepositories(data.repositories);
        setSelectedNames(data.repositories.map((r) => r.full_name));
      }
      setWorkspaceDefaults(data.workspace_defaults);
    } catch {
      // keep preview records if offline
    }
  }, [demoMode]);

  useEffect(() => {
    void loadFromApi();
  }, [loadFromApi]);

  const filteredRepos = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) {
      return repositories;
    }
    return repositories.filter((r) => r.full_name.toLowerCase().includes(q));
  }, [repositories, searchQuery]);

  const selectedRepos = useMemo(() => {
    const set = new Set(selectedNames);
    return repositories.filter((r) => set.has(r.full_name));
  }, [repositories, selectedNames]);

  const allFilteredSelected =
    filteredRepos.length > 0 &&
    filteredRepos.every((r) => selectedNames.includes(r.full_name));

  const toggleSelectAllFiltered = () => {
    if (allFilteredSelected) {
      const filteredSet = new Set(filteredRepos.map((r) => r.full_name));
      setSelectedNames((prev) => prev.filter((name) => !filteredSet.has(name)));
    } else {
      const union = new Set([...selectedNames, ...filteredRepos.map((r) => r.full_name)]);
      setSelectedNames(Array.from(union));
    }
    setDraft({});
  };

  const toggleSingleRepo = (fullName: string) => {
    setSelectedNames((prev) =>
      prev.includes(fullName) ? prev.filter((n) => n !== fullName) : [...prev, fullName],
    );
    setDraft({});
  };

  const stageField = <K extends keyof BulkPatchDraft>(
    key: K,
    value: BulkPatchDraft[K],
  ) => {
    setBanner(null);
    setDraft((prev) => ({ ...prev, [key]: value }));
  };

  const dirtyKeys = Object.keys(draft);

  const handleAddRepository = async (ev: FormEvent) => {
    ev.preventDefault();
    const trimmed = newRepoInput.trim();
    if (!trimmed.includes("/")) {
      setBanner({ tone: "err", text: "Repository must use owner/repo format." });
      return;
    }
    setBanner(null);
    if (!demoMode) {
      try {
        const res = await apiRequest<{ repository: ManagedRepositoryRecord }>(
          "/api/v1/repos",
          {
            method: "POST",
            body: JSON.stringify({ full_name: trimmed }),
          },
        );
        setRepositories((prev) => {
          const filtered = prev.filter(
            (r) => r.full_name.toLowerCase() !== res.repository.full_name.toLowerCase(),
          );
          return [...filtered, res.repository];
        });
        setSelectedNames((prev) =>
          prev.includes(res.repository.full_name)
            ? prev
            : [...prev, res.repository.full_name],
        );
      } catch (err) {
        setBanner({
          tone: "err",
          text: err instanceof ApiHttpError ? err.detail : "Failed to add repository.",
        });
        return;
      }
    } else {
      const baseTemplate = PREVIEW_REPOSITORIES[0]!;
      const added: ManagedRepositoryRecord = {
        ...baseTemplate,
        full_name: trimmed,
        updated_at: new Date().toISOString(),
      };
      setRepositories((prev) => [...prev, added]);
      setSelectedNames((prev) => [...prev, trimmed]);
    }
    setNewRepoInput("");
    setShowAddRepo(false);
  };

  const handleSaveBulkPatch = async () => {
    if (selectedRepos.length === 0 || dirtyKeys.length === 0) {
      return;
    }
    setSaving(true);
    setBanner(null);
    try {
      if (!demoMode) {
        const res = await apiRequest<{ updated_repositories: ManagedRepositoryRecord[] }>(
          "/api/v1/repos/bulk-settings",
          {
            method: "PATCH",
            body: JSON.stringify({
              repositories: selectedRepos.map((r) => r.full_name),
              ...draft,
            }),
          },
        );
        const updatedMap = new Map(
          res.updated_repositories.map((item) => [item.full_name, item]),
        );
        setRepositories((prev) =>
          prev.map((item) => updatedMap.get(item.full_name) ?? item),
        );
      } else {
        // Apply ONLY dirty keys to selected repositories in preview mode, preserving untouched Mixed fields!
        const selectedSet = new Set(selectedRepos.map((r) => r.full_name));
        setRepositories((prev) =>
          prev.map((repo) => {
            if (!selectedSet.has(repo.full_name)) {
              return repo;
            }
            const nextEffective: GovernedRepoFields = { ...repo.effective };
            let cleared = repo.policy_inheritance_cleared;
            for (const [k, v] of Object.entries(draft)) {
              if (k === "clear_policy_inheritance" && v === true) {
                nextEffective.policy_repo = null;
                cleared = true;
              } else if (k === "inherit_workspace_policy_repo" && v === true) {
                nextEffective.policy_repo = workspaceDefaults.policy_repo;
                cleared = false;
              } else if (k in nextEffective && v !== undefined) {
                (nextEffective as unknown as Record<string, unknown>)[k] = v;
                if (k === "policy_repo") {
                  cleared = v === null;
                }
              }
            }
            return {
              ...repo,
              policy_inheritance_cleared: cleared,
              effective: nextEffective,
              updated_at: new Date().toISOString(),
            };
          }),
        );
      }
      setDraft({});
      setBanner({
        tone: "ok",
        text: `Applied ${dirtyKeys.length} setting(s) across ${selectedRepos.length} repository(ies).`,
      });
    } catch (err) {
      setBanner({
        tone: "err",
        text: err instanceof ApiHttpError ? err.detail : "Failed to save bulk settings.",
      });
    } finally {
      setSaving(false);
    }
  };

  const handleSaveWorkspaceDefaults = async () => {
    setSaving(true);
    setBanner(null);
    try {
      if (!demoMode) {
        const res = await apiRequest<{ workspace_defaults: WorkspaceDefaultsRecord }>(
          "/api/v1/repos/defaults",
          {
            method: "PUT",
            body: JSON.stringify(workspaceDefaults),
          },
        );
        setWorkspaceDefaults(res.workspace_defaults);
        await loadFromApi();
      }
      setBanner({ tone: "ok", text: "Updated workspace-wide governance defaults." });
    } catch (err) {
      setBanner({
        tone: "err",
        text:
          err instanceof ApiHttpError ? err.detail : "Failed to save workspace defaults.",
      });
    } finally {
      setSaving(false);
    }
  };

  // Resolved field states across selectedRepos + staged draft
  const correctnessField = summarizeField(selectedRepos, draft, "correctness_invocation");
  const craField = summarizeField(selectedRepos, draft, "check_run_agents_invocation");
  const approvabilityInvField = summarizeField(
    selectedRepos,
    draft,
    "approvability_invocation",
  );
  const statusField = summarizeField(selectedRepos, draft, "status_summaries_enabled");
  const detectionField = summarizeField(selectedRepos, draft, "detection_mode");
  const minSeverityField = summarizeField(selectedRepos, draft, "min_comment_severity");
  const maxReviewsField = summarizeField(
    selectedRepos,
    draft,
    "max_automatic_reviews_per_pr",
  );
  const maxFileSizeField = summarizeField(selectedRepos, draft, "max_file_size_kb");
  const draftPrsField = summarizeField(selectedRepos, draft, "review_draft_prs");
  const autoMergeFixField = summarizeField(selectedRepos, draft, "auto_merge_fix_prs");
  const summarizePrsField = summarizeField(
    selectedRepos,
    draft,
    "summarize_prs_on_github",
  );
  const autoAssignField = summarizeField(selectedRepos, draft, "auto_assign_reviewer");
  const skipDependabotField = summarizeField(selectedRepos, draft, "skip_dependabot");
  const crossRepoField = summarizeField(selectedRepos, draft, "review_cross_repo_prs");
  const skipAuthorsField = summarizeField(selectedRepos, draft, "skip_authors");
  const skipLabelsField = summarizeField(selectedRepos, draft, "skip_labels");
  const skipBranchesField = summarizeField(selectedRepos, draft, "skip_target_branches");
  const alwaysLabelsField = summarizeField(selectedRepos, draft, "always_review_labels");
  const releaseRefsField = summarizeField(selectedRepos, draft, "release_ref_patterns");
  const appMinSevField = summarizeField(
    selectedRepos,
    draft,
    "approvability_min_blocking_severity",
  );
  const appAutoRerunField = summarizeField(
    selectedRepos,
    draft,
    "approvability_auto_rerun",
  );
  const appConclusionField = summarizeField(
    selectedRepos,
    draft,
    "approvability_conclusion",
  );
  const appModeField = summarizeField(selectedRepos, draft, "approvability_mode");
  const appPreviewField = summarizeField(selectedRepos, draft, "approvability_preview");
  const policyRepoField = summarizeField(selectedRepos, draft, "policy_repo");

  return (
    <div className="mx-auto max-w-7xl space-y-4">
      {/* Top Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="relative flex-1 min-w-[240px] max-w-md">
          <Search
            size={15}
            className="absolute left-3 top-1/2 -translate-y-1/2"
            style={{ color: "var(--or-text-muted)" }}
          />
          <input
            type="text"
            value={searchQuery}
            onChange={(ev) => setSearchQuery(ev.target.value)}
            placeholder="Search repositories..."
            aria-label="Search repositories"
            className="w-full pl-9 pr-3 py-2 text-sm or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-surface)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          />
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant={editingDefaults ? "primary" : "secondary"}
            size="sm"
            onClick={() => setEditingDefaults((prev) => !prev)}
          >
            <Sliders size={14} />
            Defaults
          </Button>
          <Button
            variant="secondary"
            size="sm"
            onClick={() => setShowAddRepo((prev) => !prev)}
          >
            <Plus size={14} />
            Add Repos
          </Button>
        </div>
      </div>

      {showAddRepo ? (
        <form
          onSubmit={(ev) => void handleAddRepository(ev)}
          className="flex items-center gap-2 max-w-md"
        >
          <input
            type="text"
            value={newRepoInput}
            onChange={(ev) => setNewRepoInput(ev.target.value)}
            placeholder="owner/repository"
            aria-label="New repository owner/repo"
            className="flex-1 px-3 py-1.5 text-sm or-mono or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-surface)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          />
          <Button type="submit" variant="primary" size="sm">
            Register
          </Button>
        </form>
      ) : null}

      {banner ? (
        <div
          role="status"
          className="px-4 py-2.5 text-xs font-medium"
          style={{
            borderRadius: "8px",
            backgroundColor:
              banner.tone === "ok"
                ? "var(--or-status-ok-soft)"
                : "var(--or-status-danger-soft)",
            color:
              banner.tone === "ok" ? "var(--or-status-ok)" : "var(--or-status-danger)",
            border: `1px solid ${
              banner.tone === "ok"
                ? "rgba(16, 185, 129, 0.35)"
                : "rgba(239, 68, 68, 0.35)"
            }`,
          }}
        >
          {banner.text}
        </div>
      ) : null}

      {/* Staged Bulk Edit Bar */}
      {!editingDefaults && dirtyKeys.length > 0 ? (
        <div
          className="flex flex-wrap items-center justify-between gap-3 px-4 py-3"
          style={{
            borderRadius: "10px",
            backgroundColor: "var(--or-status-mixed-soft)",
            border: "1px solid rgba(124, 92, 255, 0.45)",
          }}
        >
          <div className="text-xs font-medium or-tabular">
            Staged {dirtyKeys.length} modified field(s) across{" "}
            <strong>{selectedRepos.length}</strong> selected repository(ies). Untouched{" "}
            <code>Mixed</code> settings remain unchanged.
          </div>
          <div className="flex items-center gap-2">
            <Button variant="secondary" size="sm" onClick={() => setDraft({})}>
              <RotateCcw size={13} />
              Discard
            </Button>
            <Button
              variant="primary"
              size="sm"
              disabled={saving || selectedRepos.length === 0}
              onClick={() => void handleSaveBulkPatch()}
            >
              <Save size={13} />
              {saving
                ? "Applying..."
                : `Apply to ${selectedRepos.length} Repo${selectedRepos.length === 1 ? "" : "s"}`}
            </Button>
          </div>
        </div>
      ) : null}

      {/* Two-Column Split Layout matching Macroscope Settings */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
        {/* Left Repository Selection Pill Column */}
        <div className="lg:col-span-4 space-y-3">
          <div className="flex items-center justify-between text-xs px-1">
            <button
              type="button"
              onClick={toggleSelectAllFiltered}
              className="inline-flex items-center gap-2 font-medium cursor-pointer or-focus-ring"
              style={{
                color: "var(--or-text-primary)",
                backgroundColor: "transparent",
                border: "none",
              }}
            >
              <span
                className="flex h-4 w-4 items-center justify-center rounded-full"
                style={{
                  backgroundColor: allFilteredSelected
                    ? "var(--or-status-mixed)"
                    : "var(--or-bg-elevated)",
                  border: "1px solid var(--or-border-strong)",
                  color: "#ffffff",
                }}
              >
                {allFilteredSelected ? <Check size={10} /> : null}
              </span>
              All
            </button>
            <span className="or-tabular" style={{ color: "var(--or-text-secondary)" }}>
              {selectedRepos.length} of {repositories.length} selected
            </span>
          </div>

          <div className="space-y-2 max-h-[680px] overflow-y-auto pr-1">
            {filteredRepos.map((repo) => {
              const checked = selectedNames.includes(repo.full_name);
              const shortRepoName = repo.full_name.split("/")[1] ?? repo.full_name;
              return (
                <button
                  key={repo.full_name}
                  type="button"
                  role="checkbox"
                  aria-checked={checked}
                  onClick={() => toggleSingleRepo(repo.full_name)}
                  className="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left text-sm font-medium cursor-pointer or-transition or-focus-ring"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: checked
                      ? "var(--or-status-mixed)"
                      : "var(--or-bg-surface)",
                    color: checked ? "#ffffff" : "var(--or-text-primary)",
                    border: checked
                      ? "1px solid rgba(255, 255, 255, 0.22)"
                      : "1px solid var(--or-border-subtle)",
                  }}
                >
                  <span className="flex items-center gap-2.5 min-w-0">
                    <span
                      className="flex h-4 w-4 shrink-0 items-center justify-center rounded-full"
                      style={{
                        backgroundColor: checked
                          ? "rgba(255, 255, 255, 0.92)"
                          : "var(--or-bg-elevated)",
                        color: checked ? "var(--or-status-mixed)" : "transparent",
                      }}
                    >
                      <Check size={10} />
                    </span>
                    <span className="truncate">{shortRepoName}</span>
                  </span>
                  {repo.effective.policy_repo ? (
                    <span className="text-[11px] opacity-85 truncate or-mono">
                      policy
                    </span>
                  ) : repo.policy_inheritance_cleared ? (
                    <span className="text-[11px] opacity-75 or-mono">none</span>
                  ) : null}
                </button>
              );
            })}
          </div>
        </div>

        {/* Right Governance Editor Panel */}
        <div className="lg:col-span-8 space-y-5">
          {editingDefaults ? (
            <SurfaceCard className="space-y-4">
              <div className="flex items-center justify-between gap-3">
                <div>
                  <h2 className="text-base font-semibold m-0">Workspace Defaults</h2>
                  <p
                    className="text-xs m-0 mt-1"
                    style={{ color: "var(--or-text-secondary)" }}
                  >
                    Inherited by newly connected repositories unless overridden locally or
                    explicitly cleared.
                  </p>
                </div>
                <Button
                  variant="primary"
                  size="sm"
                  disabled={saving}
                  onClick={() => void handleSaveWorkspaceDefaults()}
                >
                  <Save size={13} />
                  Save Defaults
                </Button>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div>
                  <label
                    htmlFor="ws-default-policy-repo"
                    className="block text-xs font-medium mb-1"
                    style={{ color: "var(--or-text-secondary)" }}
                  >
                    Default Policy Repo (owner/repo)
                  </label>
                  <input
                    id="ws-default-policy-repo"
                    type="text"
                    value={workspaceDefaults.policy_repo ?? ""}
                    onChange={(ev) =>
                      setWorkspaceDefaults((prev) => ({
                        ...prev,
                        policy_repo: ev.target.value.trim() || null,
                      }))
                    }
                    placeholder="org/central-policies"
                    className="w-full px-3 py-2 text-sm or-mono or-focus-ring"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: "var(--or-bg-canvas)",
                      color: "var(--or-text-primary)",
                      border: "1px solid var(--or-border-subtle)",
                    }}
                  />
                </div>

                <div>
                  <label
                    htmlFor="ws-default-detection"
                    className="block text-xs font-medium mb-1"
                    style={{ color: "var(--or-text-secondary)" }}
                  >
                    Default Detection Mode
                  </label>
                  <select
                    id="ws-default-detection"
                    value={workspaceDefaults.detection_mode}
                    onChange={(ev) =>
                      setWorkspaceDefaults((prev) => ({
                        ...prev,
                        detection_mode: ev.target.value as DetectionMode,
                      }))
                    }
                    className="w-full px-3 py-2 text-sm or-focus-ring"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: "var(--or-bg-canvas)",
                      color: "var(--or-text-primary)",
                      border: "1px solid var(--or-border-subtle)",
                    }}
                  >
                    <option value="budget">Budget</option>
                    <option value="balanced">Balanced</option>
                    <option value="precise">Precise</option>
                    <option value="ultra">Ultra</option>
                  </select>
                </div>
              </div>
            </SurfaceCard>
          ) : selectedRepos.length === 0 ? (
            <SurfaceCard className="py-12 text-center text-sm">
              Select at least one repository on the left to inspect or bulk-edit governance
              settings.
            </SurfaceCard>
          ) : (
            <>
              <div
                className="text-xs font-medium text-center py-1.5 or-tabular"
                style={{ color: "var(--or-text-secondary)" }}
              >
                Edit settings for {selectedRepos.length} repo
                {selectedRepos.length === 1 ? "" : "s"}
              </div>

              {/* Section 1: Top-Level Features */}
              <SurfaceCard className="space-y-4">
                <div>
                  <h2 className="text-sm font-semibold m-0">Features</h2>
                  <p
                    className="text-xs m-0 mt-1"
                    style={{ color: "var(--or-text-secondary)" }}
                  >
                    Configure OpenRabbit&apos;s top-level features. Manual invocation modes
                    trigger on <code>@openrabbit</code> or an Always Review PR Label.
                  </p>
                </div>

                {/* Correctness */}
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <div className="flex items-center gap-2 text-sm font-medium">
                      Correctness
                      {correctnessField.isMixed ? (
                        <Badge tone="mixed">Mixed</Badge>
                      ) : null}
                    </div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      Parallel multi-agent + Self-Reflection Critic review for bugs.
                    </div>
                  </div>
                  <select
                    aria-label="Correctness mode"
                    value={
                      correctnessField.isMixed
                        ? "__mixed__"
                        : (correctnessField.value ?? "automatic")
                    }
                    onChange={(ev) => {
                      if (ev.target.value !== "__mixed__") {
                        stageField(
                          "correctness_invocation",
                          ev.target.value as CorrectnessInvocation,
                        );
                      }
                    }}
                    className="px-3 py-1.5 text-xs font-medium or-focus-ring"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: "var(--or-bg-canvas)",
                      color: "var(--or-text-primary)",
                      border: "1px solid var(--or-border-subtle)",
                    }}
                  >
                    {correctnessField.isMixed ? (
                      <option value="__mixed__">Mixed</option>
                    ) : null}
                    <option value="automatic">Automatic</option>
                    <option value="manual">Manual invocation only</option>
                    <option value="off">Off</option>
                  </select>
                </div>

                {/* Check Run Agents */}
                <div
                  className="pt-3 flex flex-wrap items-center justify-between gap-3"
                  style={{ borderTop: "1px solid var(--or-border-subtle)" }}
                >
                  <div>
                    <div className="flex items-center gap-2 text-sm font-medium">
                      Check Run Agents
                      {craField.isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
                    </div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      Runs Markdown agents defined in <code>.openrabbit/check-run-agents/</code>.
                    </div>
                  </div>
                  <select
                    aria-label="Check Run Agents mode"
                    value={
                      craField.isMixed
                        ? "__mixed__"
                        : (craField.value ?? "automatic_with_files")
                    }
                    onChange={(ev) => {
                      if (ev.target.value !== "__mixed__") {
                        stageField(
                          "check_run_agents_invocation",
                          ev.target.value as CheckRunAgentsInvocation,
                        );
                      }
                    }}
                    className="px-3 py-1.5 text-xs font-medium or-focus-ring"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: "var(--or-bg-canvas)",
                      color: "var(--or-text-primary)",
                      border: "1px solid var(--or-border-subtle)",
                    }}
                  >
                    {craField.isMixed ? <option value="__mixed__">Mixed</option> : null}
                    <option value="automatic_with_files">
                      Automatic (once .openrabbit/check-run-agents/*.md exist)
                    </option>
                    <option value="always">Always</option>
                    <option value="manual">Manual invocation only</option>
                    <option value="off">Off</option>
                  </select>
                </div>

                {/* Approvability */}
                <div
                  className="pt-3 flex flex-wrap items-center justify-between gap-3"
                  style={{ borderTop: "1px solid var(--or-border-subtle)" }}
                >
                  <div>
                    <div className="flex items-center gap-2 text-sm font-medium">
                      Approvability
                      {approvabilityInvField.isMixed ? (
                        <Badge tone="mixed">Mixed</Badge>
                      ) : null}
                    </div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      Approves low-risk pull requests governed by{" "}
                      <code>.openrabbit/approvability.md</code>.
                    </div>
                  </div>
                  <select
                    aria-label="Approvability invocation mode"
                    value={
                      approvabilityInvField.isMixed
                        ? "__mixed__"
                        : (approvabilityInvField.value ?? "automatic_with_file")
                    }
                    onChange={(ev) => {
                      if (ev.target.value !== "__mixed__") {
                        stageField(
                          "approvability_invocation",
                          ev.target.value as ApprovabilityInvocation,
                        );
                      }
                    }}
                    className="px-3 py-1.5 text-xs font-medium or-focus-ring"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: "var(--or-bg-canvas)",
                      color: "var(--or-text-primary)",
                      border: "1px solid var(--or-border-subtle)",
                    }}
                  >
                    {approvabilityInvField.isMixed ? (
                      <option value="__mixed__">Mixed</option>
                    ) : null}
                    <option value="automatic_with_file">
                      Automatic (once .openrabbit/approvability.md exists)
                    </option>
                    <option value="always">Always</option>
                    <option value="manual">Manual invocation only</option>
                    <option value="off">Off</option>
                  </select>
                </div>

                {/* Status */}
                <div
                  className="pt-3 flex items-center justify-between gap-3"
                  style={{ borderTop: "1px solid var(--or-border-subtle)" }}
                >
                  <div>
                    <div className="flex items-center gap-2 text-sm font-medium">
                      Status
                      {statusField.isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
                    </div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      Generates executive summaries of codebase workstreams, productivity
                      statistics, and commit summaries.
                    </div>
                  </div>
                  <ToggleSwitch
                    checked={
                      statusField.isMixed ? "mixed" : Boolean(statusField.value)
                    }
                    onChange={(next) => stageField("status_summaries_enabled", next)}
                    label="Enable Executive Status summaries"
                  />
                </div>
              </SurfaceCard>

              {/* Section 2: Pull Requests */}
              <SurfaceCard className="space-y-4">
                <div>
                  <h2 className="text-sm font-semibold m-0">Pull requests</h2>
                  <p
                    className="text-xs m-0 mt-1"
                    style={{ color: "var(--or-text-secondary)" }}
                  >
                    Balance review coverage, precision, speed, cost, and author/label/branch
                    skip rules.
                  </p>
                </div>

                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  <div>
                    <label
                      htmlFor="bulk-detection-mode"
                      className="flex items-center gap-2 text-xs font-medium mb-1"
                    >
                      Detection mode
                      {detectionField.isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
                    </label>
                    <select
                      id="bulk-detection-mode"
                      aria-label="Detection mode"
                      value={
                        detectionField.isMixed
                          ? "__mixed__"
                          : (detectionField.value ?? "balanced")
                      }
                      onChange={(ev) => {
                        if (ev.target.value !== "__mixed__") {
                          stageField("detection_mode", ev.target.value as DetectionMode);
                        }
                      }}
                      className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
                      style={{
                        borderRadius: "8px",
                        backgroundColor: "var(--or-bg-canvas)",
                        color: "var(--or-text-primary)",
                        border: "1px solid var(--or-border-subtle)",
                      }}
                    >
                      {detectionField.isMixed ? (
                        <option value="__mixed__">Mixed</option>
                      ) : null}
                      <option value="budget">Budget (fast single-pass)</option>
                      <option value="balanced">Balanced (default)</option>
                      <option value="precise">Precise (deep call-graph + critic)</option>
                      <option value="ultra">Ultra (maximum multi-hop verification)</option>
                    </select>
                  </div>

                  <div>
                    <label
                      htmlFor="bulk-min-severity"
                      className="flex items-center gap-2 text-xs font-medium mb-1"
                    >
                      Minimum Severity to Comment
                      {minSeverityField.isMixed ? (
                        <Badge tone="mixed">Mixed</Badge>
                      ) : null}
                    </label>
                    <select
                      id="bulk-min-severity"
                      aria-label="Minimum Severity to Comment"
                      value={
                        minSeverityField.isMixed
                          ? "__mixed__"
                          : (minSeverityField.value ?? "off")
                      }
                      onChange={(ev) => {
                        if (ev.target.value !== "__mixed__") {
                          stageField(
                            "min_comment_severity",
                            ev.target.value as MinCommentSeverity,
                          );
                        }
                      }}
                      className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
                      style={{
                        borderRadius: "8px",
                        backgroundColor: "var(--or-bg-canvas)",
                        color: "var(--or-text-primary)",
                        border: "1px solid var(--or-border-subtle)",
                      }}
                    >
                      {minSeverityField.isMixed ? (
                        <option value="__mixed__">Mixed</option>
                      ) : null}
                      <option value="off">Off (post all severities)</option>
                      <option value="low">Low</option>
                      <option value="medium">Medium</option>
                      <option value="high">High</option>
                      <option value="critical">Critical</option>
                    </select>
                  </div>

                  <div>
                    <label
                      htmlFor="bulk-max-reviews"
                      className="flex items-center gap-2 text-xs font-medium mb-1"
                    >
                      Max Automatic Reviews (per PR)
                      {maxReviewsField.isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
                    </label>
                    <input
                      id="bulk-max-reviews"
                      type="number"
                      min={1}
                      max={100}
                      value={
                        maxReviewsField.isMixed
                          ? ""
                          : (maxReviewsField.value?.toString() ?? "")
                      }
                      placeholder={maxReviewsField.isMixed ? "Mixed" : "Unlimited"}
                      onChange={(ev) => {
                        const raw = ev.target.value.trim();
                        stageField(
                          "max_automatic_reviews_per_pr",
                          raw ? Math.max(1, Number(raw)) : null,
                        );
                      }}
                      className="w-full px-3 py-1.5 text-xs or-tabular or-focus-ring"
                      style={{
                        borderRadius: "8px",
                        backgroundColor: "var(--or-bg-canvas)",
                        color: "var(--or-text-primary)",
                        border: "1px solid var(--or-border-subtle)",
                      }}
                    />
                  </div>

                  <div>
                    <label
                      htmlFor="bulk-max-filesize"
                      className="flex items-center gap-2 text-xs font-medium mb-1"
                    >
                      Max File Size (KB)
                      {maxFileSizeField.isMixed ? (
                        <Badge tone="mixed">Mixed</Badge>
                      ) : null}
                    </label>
                    <input
                      id="bulk-max-filesize"
                      type="number"
                      min={1}
                      max={102400}
                      value={
                        maxFileSizeField.isMixed
                          ? ""
                          : (maxFileSizeField.value?.toString() ?? "")
                      }
                      placeholder={maxFileSizeField.isMixed ? "Mixed" : "No cap"}
                      onChange={(ev) => {
                        const raw = ev.target.value.trim();
                        stageField(
                          "max_file_size_kb",
                          raw ? Math.max(1, Number(raw)) : null,
                        );
                      }}
                      className="w-full px-3 py-1.5 text-xs or-tabular or-focus-ring"
                      style={{
                        borderRadius: "8px",
                        backgroundColor: "var(--or-bg-canvas)",
                        color: "var(--or-text-primary)",
                        border: "1px solid var(--or-border-subtle)",
                      }}
                    />
                  </div>
                </div>

                {/* Boolean / Tri-State PR Toggles */}
                {(
                  [
                    [
                      "Summarize PRs on GitHub",
                      "Automatically summarize pull requests inside PR description HTML markers.",
                      summarizePrsField,
                      "summarize_prs_on_github",
                    ],
                    [
                      "Auto-assign Reviewer",
                      "Assign a CODEOWNERS or commit-history reviewer when a PR opens without one.",
                      autoAssignField,
                      "auto_assign_reviewer",
                    ],
                    [
                      "Skip Dependabot",
                      "Ignore pull requests authored by Dependabot.",
                      skipDependabotField,
                      "skip_dependabot",
                    ],
                    [
                      "Review Cross-Repo PRs",
                      "Review pull requests from forked or external repositories.",
                      crossRepoField,
                      "review_cross_repo_prs",
                    ],
                    [
                      "Review Draft PRs",
                      "Review draft pull requests before they are marked ready for review.",
                      draftPrsField,
                      "review_draft_prs",
                    ],
                    [
                      "Automatically Merge Fix PRs",
                      "Auto-merge stacked Fix PRs back into the original PR after checks pass.",
                      autoMergeFixField,
                      "auto_merge_fix_prs",
                    ],
                  ] as const
                ).map(([title, desc, fieldState, fieldKey]) => (
                  <div
                    key={fieldKey}
                    className="pt-3 flex items-center justify-between gap-3"
                    style={{ borderTop: "1px solid var(--or-border-subtle)" }}
                  >
                    <div>
                      <div className="flex items-center gap-2 text-sm font-medium">
                        {title}
                        {fieldState.isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
                      </div>
                      <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                        {desc}
                      </div>
                    </div>
                    <ToggleSwitch
                      checked={fieldState.isMixed ? "mixed" : Boolean(fieldState.value)}
                      onChange={(next) => stageField(fieldKey, next)}
                      label={title}
                    />
                  </div>
                ))}

                {/* Filter Lists */}
                <ChipListEditor
                  title="Skip PRs by Author"
                  description="Automatic checks are skipped for PRs by these GitHub logins (overrides Personal settings and Always Review labels)."
                  addButtonLabel="Author"
                  placeholder="GitHub login (e.g. my-bot[bot])"
                  isMixed={skipAuthorsField.isMixed}
                  items={skipAuthorsField.value ?? []}
                  onChange={(next) => stageField("skip_authors", next)}
                />
                <ChipListEditor
                  title="Skip PRs by Labels"
                  description="Skip code review and Check Run Agents without their own label filter when a PR carries any of these labels."
                  addButtonLabel="Label"
                  placeholder="e.g. skip-review"
                  isMixed={skipLabelsField.isMixed}
                  items={skipLabelsField.value ?? []}
                  onChange={(next) => stageField("skip_labels", next)}
                />
                <ChipListEditor
                  title="Skip PRs by Target Branches"
                  description="Skip automatic reviews when a PR targets one of these branches."
                  addButtonLabel="Branch"
                  placeholder="e.g. gh-pages"
                  isMixed={skipBranchesField.isMixed}
                  items={skipBranchesField.value ?? []}
                  onChange={(next) => stageField("skip_target_branches", next)}
                />
                <ChipListEditor
                  title="Always Review PR Labels"
                  description="Adding any of these labels triggers a Correctness review and eligible Check Run Agents."
                  addButtonLabel="Label"
                  placeholder="e.g. always-review"
                  isMixed={alwaysLabelsField.isMixed}
                  items={alwaysLabelsField.value ?? []}
                  onChange={(next) => stageField("always_review_labels", next)}
                />
              </SurfaceCard>

              {/* Section 3: Approvability */}
              <SurfaceCard className="space-y-4">
                <div>
                  <h2 className="text-sm font-semibold m-0">Approvability</h2>
                  <p
                    className="text-xs m-0 mt-1"
                    style={{ color: "var(--or-text-secondary)" }}
                  >
                    Configure automatic approval thresholds. Explicit frontmatter in{" "}
                    <code>.openrabbit/approvability.md</code> always takes priority.
                  </p>
                </div>

                <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
                  <div>
                    <label
                      htmlFor="bulk-app-min-sev"
                      className="flex items-center gap-2 text-xs font-medium mb-1"
                    >
                      Minimum Blocking Severity
                      {appMinSevField.isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
                    </label>
                    <select
                      id="bulk-app-min-sev"
                      aria-label="Minimum Blocking Severity"
                      value={
                        appMinSevField.isMixed
                          ? "__mixed__"
                          : (appMinSevField.value ?? "medium")
                      }
                      onChange={(ev) => {
                        if (ev.target.value !== "__mixed__") {
                          stageField(
                            "approvability_min_blocking_severity",
                            ev.target.value as MinCommentSeverity,
                          );
                        }
                      }}
                      className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
                      style={{
                        borderRadius: "8px",
                        backgroundColor: "var(--or-bg-canvas)",
                        color: "var(--or-text-primary)",
                        border: "1px solid var(--or-border-subtle)",
                      }}
                    >
                      {appMinSevField.isMixed ? (
                        <option value="__mixed__">Mixed</option>
                      ) : null}
                      <option value="off">Off</option>
                      <option value="low">Low</option>
                      <option value="medium">Medium</option>
                      <option value="high">High</option>
                      <option value="critical">Critical</option>
                    </select>
                  </div>

                  <div>
                    <label
                      htmlFor="bulk-app-conclusion"
                      className="flex items-center gap-2 text-xs font-medium mb-1"
                    >
                      Check Run Conclusion
                      {appConclusionField.isMixed ? (
                        <Badge tone="mixed">Mixed</Badge>
                      ) : null}
                    </label>
                    <select
                      id="bulk-app-conclusion"
                      aria-label="Check Run Conclusion"
                      value={
                        appConclusionField.isMixed
                          ? "__mixed__"
                          : (appConclusionField.value ?? "neutral")
                      }
                      onChange={(ev) => {
                        if (ev.target.value !== "__mixed__") {
                          stageField(
                            "approvability_conclusion",
                            ev.target.value as ApprovabilityConclusion,
                          );
                        }
                      }}
                      className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
                      style={{
                        borderRadius: "8px",
                        backgroundColor: "var(--or-bg-canvas)",
                        color: "var(--or-text-primary)",
                        border: "1px solid var(--or-border-subtle)",
                      }}
                    >
                      {appConclusionField.isMixed ? (
                        <option value="__mixed__">Mixed</option>
                      ) : null}
                      <option value="neutral">Neutral (non-blocking)</option>
                      <option value="failure">Failure (blocks required check)</option>
                    </select>
                  </div>

                  <div>
                    <label
                      htmlFor="bulk-app-mode"
                      className="flex items-center gap-2 text-xs font-medium mb-1"
                    >
                      Approvability Mode
                      {appModeField.isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
                    </label>
                    <select
                      id="bulk-app-mode"
                      aria-label="Approvability Mode"
                      value={
                        appModeField.isMixed
                          ? "__mixed__"
                          : (appModeField.value ?? "permissive")
                      }
                      onChange={(ev) => {
                        if (ev.target.value !== "__mixed__") {
                          stageField(
                            "approvability_mode",
                            ev.target.value as ApprovabilityMode,
                          );
                        }
                      }}
                      className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
                      style={{
                        borderRadius: "8px",
                        backgroundColor: "var(--or-bg-canvas)",
                        color: "var(--or-text-primary)",
                        border: "1px solid var(--or-border-subtle)",
                      }}
                    >
                      {appModeField.isMixed ? (
                        <option value="__mixed__">Mixed</option>
                      ) : null}
                      <option value="permissive">Permissive</option>
                      <option value="strict">Strict</option>
                    </select>
                  </div>
                </div>

                <div
                  className="pt-3 flex items-center justify-between gap-3"
                  style={{ borderTop: "1px solid var(--or-border-subtle)" }}
                >
                  <div>
                    <div className="flex items-center gap-2 text-sm font-medium">
                      Auto Rerun
                      {appAutoRerunField.isMixed ? (
                        <Badge tone="mixed">Mixed</Badge>
                      ) : null}
                    </div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      Rerun Approvability automatically when the final review thread on a PR
                      is resolved.
                    </div>
                  </div>
                  <ToggleSwitch
                    checked={
                      appAutoRerunField.isMixed ? "mixed" : Boolean(appAutoRerunField.value)
                    }
                    onChange={(next) => stageField("approvability_auto_rerun", next)}
                    label="Approvability Auto Rerun"
                  />
                </div>

                <div
                  className="pt-3 flex items-center justify-between gap-3"
                  style={{ borderTop: "1px solid var(--or-border-subtle)" }}
                >
                  <div>
                    <div className="flex items-center gap-2 text-sm font-medium">
                      Preview Mode
                      {appPreviewField.isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
                    </div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      See which pull requests OpenRabbit would approve without submitting a
                      GitHub APPROVE review.
                    </div>
                  </div>
                  <ToggleSwitch
                    checked={
                      appPreviewField.isMixed ? "mixed" : Boolean(appPreviewField.value)
                    }
                    onChange={(next) => stageField("approvability_preview", next)}
                    label="Approvability Preview Mode"
                  />
                </div>
              </SurfaceCard>

              {/* Section 4: Policy Inheritance & Section 5: Release Ref Patterns */}
              <SurfaceCard className="space-y-4">
                <div>
                  <div className="flex items-center gap-2">
                    <h2 className="text-sm font-semibold m-0">Policy Inheritance</h2>
                    {policyRepoField.isMixed ? <Badge tone="mixed">Mixed</Badge> : null}
                  </div>
                  <p
                    className="text-xs m-0 mt-1"
                    style={{ color: "var(--or-text-secondary)" }}
                  >
                    Inherit central <code>.openrabbit/</code> policies. Clearing removes
                    policy inheritance per repo and does not restore the workspace default.
                  </p>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <input
                    type="text"
                    value={policyInput}
                    onChange={(ev) => setPolicyInput(ev.target.value)}
                    placeholder={
                      policyRepoField.isMixed
                        ? "Mixed (enter owner/repo to unify)"
                        : (policyRepoField.value ?? "None")
                    }
                    aria-label="Policy Repo"
                    className="flex-1 min-w-[200px] px-3 py-1.5 text-xs or-mono or-focus-ring"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: "var(--or-bg-canvas)",
                      color: "var(--or-text-primary)",
                      border: "1px solid var(--or-border-subtle)",
                    }}
                  />
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={!policyInput.trim()}
                    onClick={() => {
                      setDraft((prev) => {
                        const next = { ...prev, policy_repo: policyInput.trim() };
                        delete next.clear_policy_inheritance;
                        delete next.inherit_workspace_policy_repo;
                        return next;
                      });
                      setPolicyInput("");
                    }}
                  >
                    Set Policy Repo
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => {
                      setDraft((prev) => {
                        const next: BulkPatchDraft = {
                          ...prev,
                          clear_policy_inheritance: true,
                        };
                        delete next.policy_repo;
                        delete next.inherit_workspace_policy_repo;
                        return next;
                      });
                    }}
                  >
                    Clear Inheritance (None)
                  </Button>
                </div>

                <ChipListEditor
                  title="Release Ref Patterns"
                  description="Tell OpenRabbit which Git tags and branches count as releases for Executive Status and DORA Deployment Frequency."
                  addButtonLabel="Ref pattern"
                  placeholder="e.g. v[0-9]* or release/*"
                  isMixed={releaseRefsField.isMixed}
                  items={releaseRefsField.value ?? []}
                  onChange={(next) => stageField("release_ref_patterns", next)}
                />
              </SurfaceCard>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
