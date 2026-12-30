import type { NavItemSpec, NavSectionId } from "../types/platform";

export const PLATFORM_NAV_ITEMS: readonly NavItemSpec[] = [
  {
    id: "inbox",
    label: "PR Inbox",
    shortDescription: "Unified pull request review queue, triage buckets, and Stacked PR trees",
    group: "primary",
    badgeText: "Stacks",
    badgeTone: "accent",
    shortcutHint: "G I",
  },
  {
    id: "code-review",
    label: "Code Review",
    shortDescription: "Multi-repository bulk controls, Mixed state toggles, and Policy Repo inheritance",
    group: "primary",
    badgeText: "Mixed",
    badgeTone: "mixed",
    shortcutHint: "G R",
  },
  {
    id: "approvability",
    label: "Approvability",
    shortDescription: "Auto-approval policy editor, Preview Mode simulator, and verdict audit ledger",
    group: "primary",
    parentId: "code-review",
    shortcutHint: "G A",
  },
  {
    id: "security",
    label: "Security & Quality",
    shortDescription: "Blocking A-F Quality Gates, Secrets/OSV/IaC findings, CycloneDX/SPDX & SOC2 export",
    group: "primary",
    badgeText: "A-F",
    badgeTone: "success",
    shortcutHint: "G S",
  },
  {
    id: "status",
    label: "Status & DORA",
    shortDescription: "Executive workstream summaries, Release Ref windows, 4-key DORA & digest schedules",
    group: "primary",
    shortcutHint: "G D",
  },
  {
    id: "learnings",
    label: "Learnings & Graph",
    shortDescription: "Emoji reaction feedback triage, repository learnings, and 12-language CodeGraph",
    group: "primary",
    shortcutHint: "G L",
  },
  {
    id: "workspace",
    label: "Workspace & Keys",
    shortDescription: "GitHub App, LLM providers, connectors, RBAC members, and scoped API keys",
    group: "governance",
    shortcutHint: "G W",
  },
  {
    id: "personal",
    label: "Personal Settings",
    shortDescription: "Author review overrides, PR summary preferences, Personal MCP, and Active Sessions",
    group: "governance",
    shortcutHint: "G P",
  },
];

const VALID_NAV_IDS = new Set<string>(PLATFORM_NAV_ITEMS.map((item) => item.id));

export function parseNavHash(hash: string): NavSectionId {
  const cleaned = hash.replace(/^#\/?/, "").trim().toLowerCase();
  if (VALID_NAV_IDS.has(cleaned)) {
    return cleaned as NavSectionId;
  }
  return "code-review";
}
