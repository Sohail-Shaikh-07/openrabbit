import {
  AlertTriangle,
  BookOpenCheck,
  CheckCircle2,
  FileCode2,
  FlaskConical,
  History,
  Play,
  PlusCircle,
  Save,
  ShieldAlert,
  ShieldCheck,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiHttpError, apiRequest } from "../../lib/apiClient";
import { useAuth } from "../../stores/authStore";
import type {
  ApprovabilityConclusion,
  ApprovabilityLedgerEntry,
  ApprovabilityLedgerResponse,
  ApprovabilityMinSeverity,
  ApprovabilityMode,
  ApprovabilityPolicyDocument,
  ApprovabilityPolicySummary,
  ApprovabilityValidationResult,
  ApprovabilityVerdictKind,
  SimulatedChangedFile,
  SimulatedDecision,
} from "../../types/approvability";
import { Badge, Button, SurfaceCard, ToggleSwitch, type BadgeTone } from "../ui/Primitives";

type CenterTab = "editor" | "simulator" | "ledger";

export const DEFAULT_POLICY_MARKDOWN = `---
mode: permissive
preview: true
conclusion: neutral
min_blocking_severity: medium
auto_rerun: true
always_approve:
  - "docs/**"
  - "*.md"
never_approve:
  - ".github/workflows/**"
  - "src/api/auth.py"
  - "src/security_engine/**"
max_changed_files: 12
max_changed_lines: 450
require_tests_for_code_changes: true
skip_authors:
  - "dependabot[bot]"
---

Approve low-risk pull requests once CI checks pass, all medium-or-higher
findings and review threads are resolved, and production code changes include
matching unit or integration test updates.
`;

const STRICT_PRESET_MARKDOWN = `---
mode: strict
preview: false
conclusion: failure
min_blocking_severity: low
auto_rerun: true
never_approve:
  - ".github/workflows/**"
  - "src/api/auth.py"
  - "src/security_engine/**"
  - "migrations/**"
max_changed_files: 5
max_changed_lines: 200
require_tests_for_code_changes: true
---

Require zero open review comments, 5/5 merge confidence, and accompanying unit
tests for every production code change before submitting a GitHub APPROVE review.
`;

const DOCS_FAST_LANE_MARKDOWN = `---
mode: permissive
preview: false
conclusion: neutral
min_blocking_severity: high
auto_rerun: true
only_approve:
  - "docs/**"
  - "*.md"
  - "tests/**"
always_approve:
  - "docs/**"
---

Auto-approve documentation and test-only pull requests when CI is passing.
`;

interface ScenarioPreset {
  id: string;
  label: string;
  pr_number: number;
  title: string;
  author_login: string;
  draft: boolean;
  files: SimulatedChangedFile[];
  findingsMediumOrHigher: number;
  unresolvedThreads: number;
  confidenceScore: number;
  ciChecksPassed: boolean;
}

const SCENARIO_PRESETS: readonly ScenarioPreset[] = [
  {
    id: "clean-feature",
    label: "Clean feature + tests",
    pr_number: 410,
    title: "feat(rag): cache Qdrant collection handles",
    author_login: "sohail-shaikh-07",
    draft: false,
    files: [
      { filename: "src/rag/retriever.py", status: "modified", additions: 48, deletions: 10 },
      { filename: "tests/rag/test_retriever.py", status: "modified", additions: 34, deletions: 0 },
    ],
    findingsMediumOrHigher: 0,
    unresolvedThreads: 0,
    confidenceScore: 5,
    ciChecksPassed: true,
  },
  {
    id: "restricted-auth",
    label: "Restricted auth path (never_approve)",
    pr_number: 411,
    title: "refactor(auth): adjust session cookie TTL parsing",
    author_login: "alex-sec",
    draft: false,
    files: [
      { filename: "src/api/auth.py", status: "modified", additions: 22, deletions: 6 },
      { filename: "tests/api/test_platform_auth.py", status: "modified", additions: 18, deletions: 0 },
    ],
    findingsMediumOrHigher: 0,
    unresolvedThreads: 0,
    confidenceScore: 5,
    ciChecksPassed: true,
  },
  {
    id: "threads-open",
    label: "Open review threads (Would Approve on resolve)",
    pr_number: 412,
    title: "feat(cli): add --json summary flag to describe",
    author_login: "sohail-shaikh-07",
    draft: false,
    files: [
      { filename: "src/cli/commands/describe.py", status: "modified", additions: 30, deletions: 4 },
      { filename: "tests/cli/test_describe.py", status: "modified", additions: 26, deletions: 0 },
    ],
    findingsMediumOrHigher: 0,
    unresolvedThreads: 2,
    confidenceScore: 5,
    ciChecksPassed: true,
  },
  {
    id: "docs-only",
    label: "Docs-only fast lane (always_approve)",
    pr_number: 413,
    title: "docs(readme): clarify GitHub App setup callback URL",
    author_login: "sohail-shaikh-07",
    draft: false,
    files: [{ filename: "docs/webhook-server-mode.md", status: "modified", additions: 19, deletions: 3 }],
    findingsMediumOrHigher: 0,
    unresolvedThreads: 0,
    confidenceScore: 5,
    ciChecksPassed: true,
  },
];

const SEED_LEDGER_ENTRIES: ApprovabilityLedgerEntry[] = [
  {
    entry_id: 104,
    repository: "Sohail-Shaikh-07/openrabbit",
    pr_number: 401,
    title: "feat(rag): deduplicate symbol call edges during re-index",
    head_sha: "a1b2c3d4e5f601",
    author_login: "sohail-shaikh-07",
    verdict: "approve",
    mode: "permissive",
    preview: false,
    conclusion: "success",
    submission_status: "approved",
    eligible_once_threads_resolved: false,
    blocking_findings_count: 0,
    unresolved_threads: 0,
    confidence_score: 5,
    reasons: ["Passed all permissive approvability checks (2 files, 74 changed lines)."],
    evaluated_by: "openrabbit[bot]",
    evaluated_at: "2026-12-31T07:40:00Z",
  },
  {
    entry_id: 103,
    repository: "Sohail-Shaikh-07/openrabbit",
    pr_number: 402,
    title: "docs(architecture): document v2.4 SSE backpressure bounds",
    head_sha: "b2c3d4e5f60102",
    author_login: "sohail-shaikh-07",
    verdict: "would_approve",
    mode: "permissive",
    preview: true,
    conclusion: "neutral",
    submission_status: "preview_only",
    eligible_once_threads_resolved: false,
    blocking_findings_count: 0,
    unresolved_threads: 0,
    confidence_score: 5,
    reasons: ["All changed files match always_approve policy globs."],
    evaluated_by: "openrabbit[bot]",
    evaluated_at: "2026-12-31T06:55:00Z",
  },
  {
    entry_id: 102,
    repository: "Sohail-Shaikh-07/ml-copilot",
    pr_number: 88,
    title: "chore(docker): update inference container runtime image",
    head_sha: "d4e5f601020304",
    author_login: "alex-sec",
    verdict: "needs_human_approval",
    mode: "strict",
    preview: false,
    conclusion: "failure",
    submission_status: "not_eligible",
    eligible_once_threads_resolved: false,
    blocking_findings_count: 2,
    unresolved_threads: 2,
    confidence_score: 2,
    reasons: [
      "2 review finding(s) meet or exceed medium blocking severity.",
      "One or more CI checks failed on the pull request head.",
    ],
    evaluated_by: "openrabbit[bot]",
    evaluated_at: "2026-12-31T05:30:00Z",
  },
  {
    entry_id: 101,
    repository: "Sohail-Shaikh-07/openrabbit",
    pr_number: 399,
    title: "feat(cli): add summary format flag to describe command",
    head_sha: "e5f60102030405",
    author_login: "sohail-shaikh-07",
    verdict: "needs_human_approval",
    mode: "permissive",
    preview: true,
    conclusion: "neutral",
    submission_status: "preview_only",
    eligible_once_threads_resolved: true,
    blocking_findings_count: 0,
    unresolved_threads: 1,
    confidence_score: 5,
    reasons: ["1 unresolved review thread(s) remain open."],
    evaluated_by: "openrabbit[bot]",
    evaluated_at: "2026-12-31T04:15:00Z",
  },
];

function verdictBadge(verdict: ApprovabilityVerdictKind): { label: string; tone: BadgeTone } {
  switch (verdict) {
    case "approve":
      return { label: "Approved", tone: "success" };
    case "would_approve":
      return { label: "Would Approve (Preview)", tone: "accent" };
    case "needs_human_approval":
      return { label: "Needs Human", tone: "warning" };
    default:
      return { label: "Skipped", tone: "neutral" };
  }
}

function globMatch(path: string, pattern: string): boolean {
  const cleanPattern = pattern.replace(/^["']|["']$/g, "").trim();
  if (!cleanPattern) {
    return false;
  }
  const escaped = cleanPattern
    .replace(/[.+^${}()|[\]\\]/g, "\\$&")
    .replace(/\*\*/g, "\u0000")
    .replace(/\*/g, "[^/]*")
    .replace(/\u0000/g, ".*");
  return new RegExp(`^${escaped}$`).test(path);
}

function isTestFile(path: string): boolean {
  const lower = path.toLowerCase();
  return (
    lower.startsWith("tests/") ||
    lower.includes("/tests/") ||
    lower.includes("/test/") ||
    lower.endsWith(".test.ts") ||
    lower.endsWith(".test.tsx") ||
    lower.endsWith("_test.py") ||
    /\/test_[^/]+\.py$/.test(`/${lower}`)
  );
}

/** Deterministic offline parser matching `review_controls.approvability.parse_approvability_markdown` for Demo Mode. */
function parseDemoApprovabilityMarkdown(markdown: string): ApprovabilityValidationResult {
  const trimmed = markdown.trim();
  if (!trimmed) {
    return { valid: false, error: "Approvability policy '.openrabbit/approvability.md' is empty.", policy: null, warnings: [] };
  }
  let mode: ApprovabilityMode = "permissive";
  let preview = false;
  let conclusion: ApprovabilityConclusion = "neutral";
  let minBlocking: ApprovabilityMinSeverity = "medium";
  let autoRerun = true;
  let maxFiles: number | null = null;
  let maxLines: number | null = null;
  let requireTests: boolean | null = null;
  const alwaysApprove: string[] = [];
  const onlyApprove: string[] = [];
  const neverApprove: string[] = [];
  const skipAuthors: string[] = [];
  let instructions = trimmed;

  if (trimmed.startsWith("---")) {
    const endIdx = trimmed.indexOf("\n---", 3);
    if (endIdx === -1) {
      return {
        valid: false,
        error: "Unclosed or malformed YAML frontmatter in '.openrabbit/approvability.md'.",
        policy: null,
        warnings: [],
      };
    }
    const yamlBlock = trimmed.slice(3, endIdx).trim();
    instructions = trimmed.slice(endIdx + 4).trim();
    let activeList: string[] | null = null;
    for (const rawLine of yamlBlock.split("\n")) {
      const line = rawLine.trim();
      if (!line || line.startsWith("#")) {
        continue;
      }
      if (line.startsWith("- ") && activeList) {
        activeList.push(line.slice(2).replace(/^["']|["']$/g, "").trim());
        continue;
      }
      activeList = null;
      const colonIdx = line.indexOf(":");
      if (colonIdx === -1) {
        return {
          valid: false,
          error: `Invalid YAML frontmatter line: '${line}'.`,
          policy: null,
          warnings: [],
        };
      }
      const key = line.slice(0, colonIdx).trim();
      const val = line.slice(colonIdx + 1).trim();
      if (key === "mode") {
        if (val !== "permissive" && val !== "strict") {
          return {
            valid: false,
            error: "Frontmatter 'mode' must be either 'permissive' or 'strict'.",
            policy: null,
            warnings: [],
          };
        }
        mode = val;
      } else if (key === "preview") {
        if (val !== "true" && val !== "false") {
          return { valid: false, error: "Frontmatter 'preview' must be a boolean.", policy: null, warnings: [] };
        }
        preview = val === "true";
      } else if (key === "conclusion") {
        if (val !== "neutral" && val !== "failure") {
          return {
            valid: false,
            error: "Frontmatter 'conclusion' must be either 'neutral' or 'failure'.",
            policy: null,
            warnings: [],
          };
        }
        conclusion = val;
      } else if (key === "min_blocking_severity") {
        if (!["low", "medium", "high", "critical", "off"].includes(val)) {
          return {
            valid: false,
            error: "Frontmatter 'min_blocking_severity' must be low, medium, high, critical, or off.",
            policy: null,
            warnings: [],
          };
        }
        minBlocking = val as ApprovabilityMinSeverity;
      } else if (key === "auto_rerun") {
        autoRerun = val === "true";
      } else if (key === "max_changed_files" && val) {
        maxFiles = Number.parseInt(val, 10);
      } else if (key === "max_changed_lines" && val) {
        maxLines = Number.parseInt(val, 10);
      } else if (key === "require_tests_for_code_changes" && val) {
        requireTests = val === "true";
      } else if (key === "always_approve") {
        activeList = alwaysApprove;
      } else if (key === "only_approve") {
        activeList = onlyApprove;
      } else if (key === "never_approve") {
        activeList = neverApprove;
      } else if (key === "skip_authors") {
        activeList = skipAuthors;
      }
    }
  }

  return {
    valid: true,
    error: null,
    warnings: [],
    policy: {
      source_path: ".openrabbit/approvability.md",
      source_namespace: "openrabbit",
      enabled: true,
      mode,
      preview,
      conclusion,
      min_blocking_severity: minBlocking,
      auto_rerun: autoRerun,
      always_approve: alwaysApprove,
      only_approve: onlyApprove,
      never_approve: neverApprove,
      max_changed_lines: maxLines,
      max_changed_files: maxFiles,
      require_tests_for_code_changes: requireTests,
      skip_authors: skipAuthors,
      skip_labels: [],
      always_review_labels: [],
      target_branches: [],
      skip_target_branches: [],
      review_drafts: false,
      instructions,
      explicit_fields: ["mode", "preview", "conclusion", "min_blocking_severity", "auto_rerun"],
      warnings: [],
    },
  };
}

function simulateDemoDecision(
  validation: ApprovabilityValidationResult,
  params: {
    draft: boolean;
    authorLogin: string;
    files: SimulatedChangedFile[];
    findingsCount: number;
    unresolvedThreads: number;
    confidenceScore: number;
    ciChecksPassed: boolean;
  },
): SimulatedDecision {
  if (!validation.valid || !validation.policy) {
    const reason = `Malformed approvability policy (.openrabbit/approvability.md: ${validation.error ?? "parse error"}); holding for human review.`;
    return {
      verdict: "needs_human_approval",
      should_submit_github_approval: false,
      eligible_once_threads_resolved: false,
      custom_guidelines_verified: false,
      mode: "permissive",
      preview: true,
      reasons: [reason],
      blocking_reasons: [reason],
      blocking_findings_count: 0,
      unresolved_threads: params.unresolvedThreads,
      check_run: {
        name: "OpenRabbit - Approvability",
        conclusion: "neutral",
        title: "Would require human review (Preview Mode)",
        summary: reason,
      },
    };
  }
  const policy = validation.policy;
  if (params.draft) {
    const reason = "Draft pull requests are skipped until marked ready for review.";
    return {
      verdict: "skipped",
      should_submit_github_approval: false,
      eligible_once_threads_resolved: false,
      custom_guidelines_verified: false,
      mode: policy.mode,
      preview: policy.preview,
      reasons: [reason],
      blocking_reasons: [],
      blocking_findings_count: 0,
      unresolved_threads: params.unresolvedThreads,
      check_run: {
        name: "OpenRabbit - Approvability",
        conclusion: "skipped",
        title: "Approvability check skipped",
        summary: reason,
      },
    };
  }

  const nonThreadBlockers: string[] = [];
  const threadBlockers: string[] = [];
  const paths = params.files.map((f) => f.filename);
  const neverHits = paths.filter((p) => policy.never_approve.some((g) => globMatch(p, g)));
  if (neverHits.length > 0) {
    nonThreadBlockers.push(`Touched restricted never_approve path(s): ${neverHits.join(", ")}.`);
  }
  if (policy.only_approve.length > 0) {
    const allowed = [...policy.only_approve, ...policy.always_approve];
    const outside = paths.filter((p) => !allowed.some((g) => globMatch(p, g)));
    if (outside.length > 0) {
      nonThreadBlockers.push(`Touched path(s) outside only_approve allowlist: ${outside.join(", ")}.`);
    }
  }
  const allAlways =
    policy.always_approve.length > 0 &&
    neverHits.length === 0 &&
    paths.length > 0 &&
    paths.every((p) => policy.always_approve.some((g) => globMatch(p, g)));

  if (params.findingsCount > 0 && policy.min_blocking_severity !== "off") {
    threadBlockers.push(
      `${params.findingsCount} review finding(s) meet or exceed ${policy.min_blocking_severity} blocking severity.`,
    );
  }
  if (params.unresolvedThreads > 0) {
    threadBlockers.push(`${params.unresolvedThreads} unresolved review thread(s) remain open.`);
  }
  if (!params.ciChecksPassed) {
    nonThreadBlockers.push("One or more CI checks failed on the pull request head.");
  }
  if (!allAlways) {
    const maxFiles = policy.max_changed_files ?? (policy.mode === "strict" ? 5 : 15);
    const maxLines = policy.max_changed_lines ?? (policy.mode === "strict" ? 200 : 600);
    const totalLines = params.files.reduce((acc, f) => acc + f.additions + f.deletions, 0);
    if (params.files.length > maxFiles) {
      nonThreadBlockers.push(`Changed file count (${params.files.length}) exceeds ${policy.mode} limit (${maxFiles}).`);
    }
    if (totalLines > maxLines) {
      nonThreadBlockers.push(`Changed line volume (${totalLines}) exceeds ${policy.mode} limit (${maxLines}).`);
    }
    const reqTests = policy.require_tests_for_code_changes ?? (policy.mode === "strict");
    if (reqTests) {
      const hasProd = paths.some((p) => !isTestFile(p) && !p.endsWith(".md"));
      const hasTest = paths.some((p) => isTestFile(p));
      if (hasProd && !hasTest) {
        nonThreadBlockers.push("Production code changed without accompanying test updates.");
      }
    }
    const minConf = policy.mode === "strict" ? 5 : 4;
    if (params.confidenceScore < minConf) {
      nonThreadBlockers.push(
        `Merge confidence score (${params.confidenceScore}/5) is below ${policy.mode} minimum (${minConf}/5).`,
      );
    }
  }

  const allBlockers = [...nonThreadBlockers, ...threadBlockers];
  const eligibleOnceThreadsResolved = nonThreadBlockers.length === 0 && threadBlockers.length > 0;
  if (allBlockers.length === 0) {
    const verdict: ApprovabilityVerdictKind = policy.preview ? "would_approve" : "approve";
    return {
      verdict,
      should_submit_github_approval: !policy.preview,
      eligible_once_threads_resolved: false,
      custom_guidelines_verified: true,
      mode: policy.mode,
      preview: policy.preview,
      reasons: allAlways
        ? ["All changed files match always_approve policy globs."]
        : [`Passed all ${policy.mode} approvability checks (0 blocking findings, 0 unresolved threads).`],
      blocking_reasons: [],
      blocking_findings_count: 0,
      unresolved_threads: 0,
      check_run: {
        name: "OpenRabbit - Approvability",
        conclusion: policy.preview ? "neutral" : "success",
        title: policy.preview ? "Would auto-approve (Preview Mode)" : "Approved: low-risk pull request",
        summary: "Passed Approvability evaluation.",
      },
    };
  }
  return {
    verdict: "needs_human_approval",
    should_submit_github_approval: false,
    eligible_once_threads_resolved: eligibleOnceThreadsResolved,
    custom_guidelines_verified: true,
    mode: policy.mode,
    preview: policy.preview,
    reasons: allBlockers,
    blocking_reasons: allBlockers,
    blocking_findings_count: params.findingsCount,
    unresolved_threads: params.unresolvedThreads,
    check_run: {
      name: "OpenRabbit - Approvability",
      conclusion: policy.preview ? "neutral" : policy.conclusion,
      title: policy.preview ? "Would require human review (Preview Mode)" : "Needs human approval",
      summary: allBlockers.join("\n"),
    },
  };
}

export function ApprovabilityCenterView() {
  const { demoMode, principal } = useAuth();
  const [activeTab, setActiveTab] = useState<CenterTab>("editor");
  const [selectedRepo, setSelectedRepo] = useState<string>("Sohail-Shaikh-07/openrabbit");
  const [markdown, setMarkdown] = useState<string>(DEFAULT_POLICY_MARKDOWN);
  const [validation, setValidation] = useState<ApprovabilityValidationResult>(() =>
    parseDemoApprovabilityMarkdown(DEFAULT_POLICY_MARKDOWN),
  );
  const [banner, setBanner] = useState<string | null>(null);

  // Simulator state
  const [presetId, setPresetId] = useState<string>(SCENARIO_PRESETS[0]!.id);
  const [simPrNumber, setSimPrNumber] = useState<number>(SCENARIO_PRESETS[0]!.pr_number);
  const [simTitle, setSimTitle] = useState<string>(SCENARIO_PRESETS[0]!.title);
  const [simAuthor, setSimAuthor] = useState<string>(SCENARIO_PRESETS[0]!.author_login);
  const [simDraft, setSimDraft] = useState<boolean>(false);
  const [simFiles, setSimFiles] = useState<SimulatedChangedFile[]>(SCENARIO_PRESETS[0]!.files);
  const [simFindings, setSimFindings] = useState<number>(0);
  const [simThreads, setSimThreads] = useState<number>(0);
  const [simConfidence, setSimConfidence] = useState<number>(5);
  const [simCiPassed, setSimCiPassed] = useState<boolean>(true);
  const [simDecision, setSimDecision] = useState<SimulatedDecision | null>(null);

  // Verdict ledger state
  const [ledgerEntries, setLedgerEntries] = useState<ApprovabilityLedgerEntry[]>(SEED_LEDGER_ENTRIES);
  const [ledgerRepoFilter, setLedgerRepoFilter] = useState<string>("all");
  const [ledgerVerdictFilter, setLedgerVerdictFilter] = useState<"all" | ApprovabilityVerdictKind>("all");

  const loadFromApi = useCallback(async () => {
    if (demoMode) {
      return;
    }
    const [owner, repo] = selectedRepo.split("/");
    try {
      const doc = await apiRequest<ApprovabilityPolicyDocument>(
        `/api/v1/approvability/policies/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}`,
      );
      setMarkdown(doc.markdown);
      setValidation({ valid: true, error: null, policy: doc.policy, warnings: doc.policy.warnings });
    } catch {
      // keep default markdown offline
    }
    try {
      const ledger = await apiRequest<ApprovabilityLedgerResponse>("/api/v1/approvability/ledger");
      if (ledger.entries.length > 0) {
        setLedgerEntries(ledger.entries);
      }
    } catch {
      // keep seeded entries offline
    }
  }, [demoMode, selectedRepo]);

  useEffect(() => {
    void loadFromApi();
  }, [loadFromApi]);

  const handleValidate = async (nextMarkdown = markdown) => {
    setBanner(null);
    if (!demoMode) {
      try {
        const res = await apiRequest<ApprovabilityValidationResult>("/api/v1/approvability/validate", {
          method: "POST",
          body: JSON.stringify({ markdown: nextMarkdown }),
        });
        setValidation(res);
        setBanner(res.valid ? "Policy YAML frontmatter and globs are valid." : `Policy error: ${res.error}`);
        return;
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Validation request failed.");
        return;
      }
    }
    const res = parseDemoApprovabilityMarkdown(nextMarkdown);
    setValidation(res);
    setBanner(res.valid ? "Policy YAML frontmatter and globs are valid." : `Policy error: ${res.error}`);
  };

  const handleSavePolicy = async () => {
    setBanner(null);
    if (!demoMode) {
      const [owner, repo] = selectedRepo.split("/");
      try {
        const saved = await apiRequest<ApprovabilityPolicyDocument>(
          `/api/v1/approvability/policies/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}`,
          {
            method: "PUT",
            body: JSON.stringify({ markdown }),
          },
        );
        setValidation({ valid: true, error: null, policy: saved.policy, warnings: saved.policy.warnings });
        setBanner(`Saved .openrabbit/approvability.md for ${saved.repository}.`);
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Failed to save Approvability policy.");
      }
      return;
    }
    const res = parseDemoApprovabilityMarkdown(markdown);
    setValidation(res);
    if (!res.valid) {
      setBanner(`Cannot save malformed policy: ${res.error}`);
      return;
    }
    setBanner(`Saved .openrabbit/approvability.md for ${selectedRepo}.`);
  };

  const applyScenarioPreset = (id: string) => {
    setPresetId(id);
    const found = SCENARIO_PRESETS.find((p) => p.id === id);
    if (!found) {
      return;
    }
    setSimPrNumber(found.pr_number);
    setSimTitle(found.title);
    setSimAuthor(found.author_login);
    setSimDraft(found.draft);
    setSimFiles(found.files);
    setSimFindings(found.findingsMediumOrHigher);
    setSimThreads(found.unresolvedThreads);
    setSimConfidence(found.confidenceScore);
    setSimCiPassed(found.ciChecksPassed);
    setSimDecision(null);
  };

  const handleRunSimulation = async (recordInLedger: boolean) => {
    setBanner(null);
    if (!demoMode) {
      try {
        const res = await apiRequest<{
          parse_error: string | null;
          decision: SimulatedDecision;
          ledger_entry: ApprovabilityLedgerEntry | null;
        }>("/api/v1/approvability/simulate", {
          method: "POST",
          body: JSON.stringify({
            repository: selectedRepo,
            pr_number: simPrNumber,
            title: simTitle,
            author_login: simAuthor,
            draft: simDraft,
            files: simFiles,
            findings: { critical: 0, high: 0, medium: simFindings, low: 0 },
            unresolved_threads: simThreads,
            confidence_score: simConfidence,
            ci_checks_passed: simCiPassed,
            markdown,
            record_in_ledger: recordInLedger,
          }),
        });
        setSimDecision(res.decision);
        if (res.ledger_entry) {
          setLedgerEntries((prev) => [res.ledger_entry!, ...prev]);
          setBanner(`Recorded simulated verdict (${res.decision.verdict}) to audit ledger.`);
        }
        return;
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Simulation failed.");
        return;
      }
    }

    const currentValidation = parseDemoApprovabilityMarkdown(markdown);
    setValidation(currentValidation);
    const decision = simulateDemoDecision(currentValidation, {
      draft: simDraft,
      authorLogin: simAuthor,
      files: simFiles,
      findingsCount: simFindings,
      unresolvedThreads: simThreads,
      confidenceScore: simConfidence,
      ciChecksPassed: simCiPassed,
    });
    setSimDecision(decision);
    if (recordInLedger) {
      const entry: ApprovabilityLedgerEntry = {
        entry_id: (ledgerEntries[0]?.entry_id ?? 100) + 1,
        repository: selectedRepo,
        pr_number: simPrNumber,
        title: simTitle,
        head_sha: "f1e2d3c4b5a6",
        author_login: simAuthor,
        verdict: decision.verdict,
        mode: decision.mode,
        preview: decision.preview,
        conclusion: decision.check_run.conclusion,
        submission_status: "simulated",
        eligible_once_threads_resolved: decision.eligible_once_threads_resolved,
        blocking_findings_count: decision.blocking_findings_count,
        unresolved_threads: decision.unresolved_threads,
        confidence_score: simConfidence,
        reasons: decision.reasons,
        evaluated_by: principal?.user.login ?? "sohail-shaikh-07",
        evaluated_at: new Date().toISOString(),
      };
      setLedgerEntries((prev) => [entry, ...prev]);
      setBanner(`Recorded simulated verdict (${decision.verdict}) to audit ledger.`);
    }
  };

  const ledgerRepos = useMemo(
    () => Array.from(new Set(ledgerEntries.map((e) => e.repository))).sort(),
    [ledgerEntries],
  );

  const visibleLedger = useMemo(
    () =>
      ledgerEntries.filter((e) => {
        if (ledgerRepoFilter !== "all" && e.repository !== ledgerRepoFilter) {
          return false;
        }
        if (ledgerVerdictFilter !== "all" && e.verdict !== ledgerVerdictFilter) {
          return false;
        }
        return true;
      }),
    [ledgerEntries, ledgerRepoFilter, ledgerVerdictFilter],
  );

  const ledgerCounts = useMemo(
    () => ({
      total: ledgerEntries.length,
      approve: ledgerEntries.filter((e) => e.verdict === "approve").length,
      wouldApprove: ledgerEntries.filter((e) => e.verdict === "would_approve").length,
      needsHuman: ledgerEntries.filter((e) => e.verdict === "needs_human_approval").length,
      readyOnResolve: ledgerEntries.filter((e) => e.eligible_once_threads_resolved).length,
    }),
    [ledgerEntries],
  );

  const parsedPolicy: ApprovabilityPolicySummary | null = validation.policy;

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

      {/* Top KPI Summary Strip */}
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <SurfaceCard className="space-y-1">
          <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
            Evaluated PRs
          </div>
          <div className="text-2xl font-semibold or-tabular">{ledgerCounts.total}</div>
          <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
            Persistent audit trail across repos
          </div>
        </SurfaceCard>
        <SurfaceCard className="space-y-1">
          <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
            Auto-Approved
          </div>
          <div className="text-2xl font-semibold or-tabular" style={{ color: "var(--or-status-ok)" }}>
            {ledgerCounts.approve}
          </div>
          <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
            Submitted pinned to head SHA
          </div>
        </SurfaceCard>
        <SurfaceCard className="space-y-1">
          <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
            Would Approve (Preview)
          </div>
          <div className="text-2xl font-semibold or-tabular" style={{ color: "var(--or-accent-hover)" }}>
            {ledgerCounts.wouldApprove}
          </div>
          <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
            Dry-run check without GitHub APPROVE
          </div>
        </SurfaceCard>
        <SurfaceCard className="space-y-1">
          <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
            Ready Once Threads Resolve
          </div>
          <div className="text-2xl font-semibold or-tabular" style={{ color: "var(--or-status-warn)" }}>
            {ledgerCounts.readyOnResolve}
          </div>
          <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
            Auto-approves on final thread resolution
          </div>
        </SurfaceCard>
      </div>

      {/* Navigation Tabs */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div role="tablist" aria-label="Approvability Center tabs" className="flex flex-wrap gap-1.5">
          {(
            [
              { id: "editor", label: "Policy Editor (.openrabbit/approvability.md)", icon: BookOpenCheck },
              { id: "simulator", label: "Preview Mode Simulator", icon: FlaskConical },
              { id: "ledger", label: `Verdict Audit Ledger (${ledgerEntries.length})`, icon: History },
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
                className="inline-flex items-center gap-2 px-3 py-1.5 text-xs font-medium cursor-pointer or-transition or-focus-ring"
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

        <select
          aria-label="Target repository"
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
          <option value="Sohail-Shaikh-07/testing-openrabbit">Sohail-Shaikh-07/testing-openrabbit</option>
        </select>
      </div>

      {/* Tab 1: Policy Editor */}
      {activeTab === "editor" ? (
        <div className="grid gap-4 lg:grid-cols-[1.65fr_1fr]">
          <SurfaceCard className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold">
                  .openrabbit/approvability.md ({selectedRepo})
                </h2>
                <p className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
                  Explicit frontmatter keys override repository and workspace Approvability defaults.
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setMarkdown(DEFAULT_POLICY_MARKDOWN);
                    void handleValidate(DEFAULT_POLICY_MARKDOWN);
                  }}
                >
                  Permissive Preview
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setMarkdown(STRICT_PRESET_MARKDOWN);
                    void handleValidate(STRICT_PRESET_MARKDOWN);
                  }}
                >
                  Strict Guarded
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setMarkdown(DOCS_FAST_LANE_MARKDOWN);
                    void handleValidate(DOCS_FAST_LANE_MARKDOWN);
                  }}
                >
                  Docs Fast-Lane
                </Button>
              </div>
            </div>

            <textarea
              aria-label="Approvability policy markdown"
              rows={18}
              value={markdown}
              onChange={(ev) => setMarkdown(ev.target.value)}
              className="w-full p-3 text-xs or-mono or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />

            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-xs">
                {validation.valid ? (
                  <Badge tone="success">
                    <CheckCircle2 size={11} />
                    Valid frontmatter
                  </Badge>
                ) : (
                  <Badge tone="danger">
                    <AlertTriangle size={11} />
                    Fail-closed parse error
                  </Badge>
                )}
              </div>
              <div className="flex items-center gap-2">
                <Button variant="secondary" size="sm" onClick={() => void handleValidate()}>
                  Validate Policy
                </Button>
                <Button variant="primary" size="sm" onClick={() => void handleSavePolicy()}>
                  <Save size={13} />
                  Save Policy
                </Button>
              </div>
            </div>
          </SurfaceCard>

          <SurfaceCard className="space-y-3">
            <h3 className="text-sm font-semibold">Effective Policy Guardrails</h3>
            {!validation.valid || !parsedPolicy ? (
              <div
                className="p-3 text-xs space-y-1"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "rgba(239, 68, 68, 0.12)",
                  color: "var(--or-status-danger)",
                  border: "1px solid rgba(239, 68, 68, 0.35)",
                }}
              >
                <div className="font-semibold">Malformed Policy (Fails Closed)</div>
                <div>{validation.error}</div>
              </div>
            ) : (
              <div className="space-y-3 text-xs">
                <div className="flex flex-wrap gap-1.5">
                  <Badge tone="accent">mode: {parsedPolicy.mode}</Badge>
                  <Badge tone={parsedPolicy.preview ? "warning" : "success"}>
                    {parsedPolicy.preview ? "Preview Mode (Dry-run)" : "Active Approval"}
                  </Badge>
                  <Badge tone={parsedPolicy.conclusion === "failure" ? "danger" : "neutral"}>
                    conclusion: {parsedPolicy.conclusion}
                  </Badge>
                  <Badge tone="neutral">
                    min_blocking: {parsedPolicy.min_blocking_severity}
                  </Badge>
                </div>

                <div>
                  <div className="font-medium mb-1">never_approve restricted globs</div>
                  {parsedPolicy.never_approve.length === 0 ? (
                    <span style={{ color: "var(--or-text-muted)" }}>None</span>
                  ) : (
                    <div className="flex flex-wrap gap-1">
                      {parsedPolicy.never_approve.map((g) => (
                        <Badge key={g} tone="danger">
                          {g}
                        </Badge>
                      ))}
                    </div>
                  )}
                </div>

                <div>
                  <div className="font-medium mb-1">always_approve fast-lane globs</div>
                  {parsedPolicy.always_approve.length === 0 ? (
                    <span style={{ color: "var(--or-text-muted)" }}>None</span>
                  ) : (
                    <div className="flex flex-wrap gap-1">
                      {parsedPolicy.always_approve.map((g) => (
                        <Badge key={g} tone="success">
                          {g}
                        </Badge>
                      ))}
                    </div>
                  )}
                </div>

                <div className="space-y-1" style={{ color: "var(--or-text-secondary)" }}>
                  <div>
                    Max files:{" "}
                    <span className="or-mono">
                      {parsedPolicy.max_changed_files ?? (parsedPolicy.mode === "strict" ? 5 : 15)}
                    </span>{" "}
                    | Max changed lines:{" "}
                    <span className="or-mono">
                      {parsedPolicy.max_changed_lines ?? (parsedPolicy.mode === "strict" ? 200 : 600)}
                    </span>
                  </div>
                  <div>
                    Require tests for code:{" "}
                    <span className="or-mono">
                      {String(
                        parsedPolicy.require_tests_for_code_changes ??
                          (parsedPolicy.mode === "strict"),
                      )}
                    </span>
                  </div>
                </div>
              </div>
            )}
          </SurfaceCard>
        </div>
      ) : null}

      {/* Tab 2: Preview Mode Simulator */}
      {activeTab === "simulator" ? (
        <div className="grid gap-4 lg:grid-cols-[1.2fr_1fr]">
          <SurfaceCard className="space-y-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-sm font-semibold">Pull Request Dry-Run Scenario</h2>
              <select
                aria-label="Simulation scenario preset"
                value={presetId}
                onChange={(ev) => applyScenarioPreset(ev.target.value)}
                className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              >
                {SCENARIO_PRESETS.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.label}
                  </option>
                ))}
              </select>
            </div>

            <div className="grid gap-3 sm:grid-cols-2 text-xs">
              <label className="space-y-1">
                <span style={{ color: "var(--or-text-secondary)" }}>PR Title</span>
                <input
                  type="text"
                  aria-label="Simulated PR title"
                  value={simTitle}
                  onChange={(ev) => setSimTitle(ev.target.value)}
                  className="w-full px-2.5 py-1.5 or-focus-ring"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    color: "var(--or-text-primary)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                />
              </label>

              <label className="space-y-1">
                <span style={{ color: "var(--or-text-secondary)" }}>Confidence Score (0-5)</span>
                <input
                  type="number"
                  min={0}
                  max={5}
                  aria-label="Simulated confidence score"
                  value={simConfidence}
                  onChange={(ev) => setSimConfidence(Number(ev.target.value))}
                  className="w-full px-2.5 py-1.5 or-tabular or-focus-ring"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    color: "var(--or-text-primary)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                />
              </label>

              <label className="space-y-1">
                <span style={{ color: "var(--or-text-secondary)" }}>Blocking Findings (Medium+)</span>
                <input
                  type="number"
                  min={0}
                  max={20}
                  aria-label="Simulated blocking findings"
                  value={simFindings}
                  onChange={(ev) => setSimFindings(Number(ev.target.value))}
                  className="w-full px-2.5 py-1.5 or-tabular or-focus-ring"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    color: "var(--or-text-primary)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                />
              </label>

              <label className="space-y-1">
                <span style={{ color: "var(--or-text-secondary)" }}>Unresolved Review Threads</span>
                <input
                  type="number"
                  min={0}
                  max={20}
                  aria-label="Simulated unresolved threads"
                  value={simThreads}
                  onChange={(ev) => setSimThreads(Number(ev.target.value))}
                  className="w-full px-2.5 py-1.5 or-tabular or-focus-ring"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    color: "var(--or-text-primary)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                />
              </label>
            </div>

            <div className="flex flex-wrap items-center gap-6 text-xs">
              <div className="flex items-center gap-2">
                <ToggleSwitch
                  label="CI checks passing"
                  checked={simCiPassed}
                  onChange={(next) => setSimCiPassed(next)}
                />
                <span>CI checks passing</span>
              </div>
              <div className="flex items-center gap-2">
                <ToggleSwitch
                  label="Draft PR"
                  checked={simDraft}
                  onChange={(next) => setSimDraft(next)}
                />
                <span>Draft PR</span>
              </div>
            </div>

            <div className="space-y-1.5 text-xs">
              <div className="font-medium">Changed Files ({simFiles.length})</div>
              {simFiles.map((f) => (
                <div
                  key={f.filename}
                  className="flex items-center justify-between px-2.5 py-1.5 or-mono"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                >
                  <span className="inline-flex items-center gap-1.5">
                    <FileCode2 size={12} />
                    {f.filename}
                  </span>
                  <span className="or-tabular">
                    +{f.additions} / -{f.deletions}
                  </span>
                </div>
              ))}
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <Button variant="primary" size="sm" onClick={() => void handleRunSimulation(false)}>
                <Play size={13} />
                Run Preview Simulation
              </Button>
              <Button variant="secondary" size="sm" onClick={() => void handleRunSimulation(true)}>
                <PlusCircle size={13} />
                Simulate & Record to Ledger
              </Button>
            </div>
          </SurfaceCard>

          <SurfaceCard className="space-y-3">
            <h3 className="text-sm font-semibold">Simulation Verdict & Check Run</h3>
            {!simDecision ? (
              <p className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                Select a pull request scenario and click Run Preview Simulation to evaluate it against the active policy in the editor.
              </p>
            ) : (
              <div className="space-y-3 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  {simDecision.verdict === "approve" || simDecision.verdict === "would_approve" ? (
                    <ShieldCheck size={16} style={{ color: "var(--or-status-ok)" }} />
                  ) : (
                    <ShieldAlert size={16} style={{ color: "var(--or-status-warn)" }} />
                  )}
                  <Badge tone={verdictBadge(simDecision.verdict).tone}>
                    {verdictBadge(simDecision.verdict).label}
                  </Badge>
                  <Badge tone="neutral">
                    Check Run: {simDecision.check_run.conclusion}
                  </Badge>
                  {simDecision.eligible_once_threads_resolved ? (
                    <Badge tone="accent">Auto-approves on thread resolution</Badge>
                  ) : null}
                </div>

                <div className="font-medium">{simDecision.check_run.title}</div>

                <ul className="space-y-1.5" aria-label="Simulation trace">
                  {simDecision.reasons.map((r) => (
                    <li key={r} style={{ color: "var(--or-text-secondary)" }}>
                      - {r}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </SurfaceCard>
        </div>
      ) : null}

      {/* Tab 3: Verdict Audit Ledger */}
      {activeTab === "ledger" ? (
        <div className="space-y-3">
          <SurfaceCard className="p-3.5 flex flex-wrap items-center gap-2.5">
            <select
              aria-label="Filter ledger by repository"
              value={ledgerRepoFilter}
              onChange={(ev) => setLedgerRepoFilter(ev.target.value)}
              className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="all">All repositories</option>
              {ledgerRepos.map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
            </select>

            <select
              aria-label="Filter ledger by verdict"
              value={ledgerVerdictFilter}
              onChange={(ev) =>
                setLedgerVerdictFilter(ev.target.value as "all" | ApprovabilityVerdictKind)
              }
              className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="all">All verdicts</option>
              <option value="approve">Approved</option>
              <option value="would_approve">Would Approve (Preview)</option>
              <option value="needs_human_approval">Needs Human</option>
              <option value="skipped">Skipped</option>
            </select>
          </SurfaceCard>

          <div className="space-y-2.5">
            {visibleLedger.map((entry) => {
              const badge = verdictBadge(entry.verdict);
              return (
                <SurfaceCard
                  key={entry.entry_id}
                  className="flex flex-col md:flex-row md:items-center justify-between gap-3"
                >
                  <div className="space-y-1 min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-xs or-mono" style={{ color: "var(--or-text-secondary)" }}>
                        {entry.repository}#{entry.pr_number}
                      </span>
                      <span className="text-sm font-semibold truncate">{entry.title}</span>
                    </div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      {entry.reasons[0] ?? "Evaluated against repository Approvability policy."}
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-2 shrink-0">
                    <Badge tone={badge.tone}>{badge.label}</Badge>
                    <Badge tone="neutral">{entry.mode}</Badge>
                    <Badge tone="neutral">Conf {entry.confidence_score}/5</Badge>
                    {entry.eligible_once_threads_resolved ? (
                      <Badge tone="accent">Ready on thread resolve</Badge>
                    ) : null}
                  </div>
                </SurfaceCard>
              );
            })}
          </div>
        </div>
      ) : null}
    </div>
  );
}
