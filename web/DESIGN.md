# OpenRabbit Web Platform Design System (`DESIGN.md`)

## Profile

- **Preset**: Dark-first engineering precision (`data-theme="dark"` default, high-contrast `data-theme="light"` toggle).
- **Reference bar**: Macroscope, CodeRabbit, and Linear — high information density, crisp 1px structural hairlines, tabular numeric columns, zero decorative gradients or mixed corner radii.

## Color Tokens (`web/src/styles/theme.css`)

| Role | Token | Dark Value | Light Value |
| --- | --- | --- | --- |
| Canvas ground | `--or-bg-canvas` | `#090b10` | `#f8fafc` |
| Sidebar / rail | `--or-bg-rail` | `#0d1017` | `#f1f5f9` |
| Surface card | `--or-bg-surface` | `#121621` | `#ffffff` |
| Elevated / hover | `--or-bg-elevated` | `#181d2c` | `#f1f5f9` |
| Subtle border | `--or-border-subtle` | `rgba(255, 255, 255, 0.08)` | `rgba(15, 23, 42, 0.10)` |
| Strong border | `--or-border-strong` | `rgba(255, 255, 255, 0.16)` | `rgba(15, 23, 42, 0.20)` |
| Primary text | `--or-text-primary` | `#f3f5f9` | `#0f172a` |
| Secondary text | `--or-text-secondary` | `#9ca6ba` | `#475569` |
| Muted text | `--or-text-muted` | `#647087` | `#64748b` |
| Brand accent | `--or-accent` | `#6366f1` | `#4f46e5` |
| Brand accent hover | `--or-accent-hover` | `#818cf8` | `#4338ca` |
| Mixed state pill | `--or-status-mixed` | `#7c5cff` | `#6d28d9` |
| Status pass | `--or-status-ok` | `#10b981` | `#059669` |
| Status warn | `--or-status-warn` | `#f59e0b` | `#d97706` |
| Status block | `--or-status-danger` | `#ef4444` | `#dc2626` |

## Typography & Numerals

- **UI Sans**: `"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`
- **Code / SHAs / Metrics**: `"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace`
- **Tabular figures**: `font-variant-numeric: tabular-nums` enforced on all counters, grades, timestamps, and DORA tables.

## Geometry & Motion

- **Radii**: `12px` modal/palette, `10px` `SurfaceCard`, `8px` button/input/nav item, `6px` `Badge`/`KbdShortcut`.
- **Motion**: `150ms cubic-bezier(0.16, 1, 0.3, 1)` on interactive hover/focus; disabled automatically under `@media (prefers-reduced-motion: reduce)`.

## Components

| Component | Path | Job |
| --- | --- | --- |
| `Button` | `src/components/ui/Primitives.tsx` | Primary, secondary, ghost, and danger actions |
| `Badge` | `src/components/ui/Primitives.tsx` | Severity, role, grade, and `Mixed` governance pills |
| `SurfaceCard` | `src/components/ui/Primitives.tsx` | Standard bordered panel container |
| `ToggleSwitch` | `src/components/ui/Primitives.tsx` | Boolean and Macroscope tri-state (`"mixed"` dash) switch |
| `StatusDot` | `src/components/ui/Primitives.tsx` | Live SSE / CI status indicator |
| `CommandPalette` | `src/components/shell/CommandPalette.tsx` | `Ctrl/Cmd+K` keyboard navigation across views and actions |
| `LoginGate` | `src/components/shell/LoginGate.tsx` | GitHub OAuth 2.0 + PKCE and Bootstrap Operator sign-in |
| `AppShell` | `src/components/shell/AppShell.tsx` | Collapsible navigation rail, top bar, live SSE drawer, and route viewport |
| `UnifiedPrInboxView` | `src/components/inbox/UnifiedPrInboxView.tsx` | Unified multi-repo PR Inbox with Graphite-style Stacked PR Trees, 5 triage buckets, and queue filters |
| `InboxWorkspace` | `src/components/inbox/InboxWorkspace.tsx` | `#inbox` route that swaps between the queue and the inspector |
| `PrReviewInspectorView` | `src/components/inbox/PrReviewInspectorView.tsx` | Walkthrough, sequence diagram, ticket compliance, findings feedback, Check Runs, and Finishing Touches for one PR |
| `ApprovabilityCenterView` | `src/components/approvability/ApprovabilityCenterView.tsx` | `.openrabbit/approvability.md` policy editor/validator, Preview Mode simulator, and verdict audit ledger |
| `SecurityQualityDashboardView` | `src/components/security/SecurityQualityDashboardView.tsx` | `A`-`F` Quality Gate scorecards, Secrets/OSV/IaC/Code Health findings, CycloneDX/SPDX SBOM generator, and OWASP/CWE/SOC2 compliance exporter |
| `StatusDoraAnalyticsView` | `src/components/analytics/StatusDoraAnalyticsView.tsx` | Executive `Status` workstreams, `all` vs `shipped` effort, `Release Ref` summaries, 4-key DORA scorecard, and Slack/Discord digest previews |
| `LearningsGraphExplorerView` | `src/components/learnings/LearningsGraphExplorerView.tsx` | Repository review learnings CRUD, `+1`/`-1` Laplace confidence multiplier triage, and 12-language `CodeGraph` ripple explorer |
| `MultiRepoSettingsView` | `src/components/settings/MultiRepoSettingsView.tsx` | Multi-repo selection rail, `Mixed` governance resolution, and Central Policy Repo inheritance |
| `PersonalSettingsView` | `src/components/settings/PersonalSettingsView.tsx` | Author overrides, PR HTML summary markers, Personal Outbound MCP, Connected Apps, and Active Sessions |
| `WorkspaceConnectionsView` | `src/components/settings/WorkspaceConnectionsView.tsx` | Workspace profile, GitHub App status, Model Providers, Shared MCP, Digests, API keys, and RBAC |
