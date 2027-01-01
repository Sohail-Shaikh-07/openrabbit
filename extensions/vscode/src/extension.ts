/**
 * OpenRabbit Extension entrypoint for VS Code, Cursor, Windsurf, and Antigravity (OP-225).
 */

import * as vscode from "vscode";
import { OpenRabbitDiagnosticManager } from "./diagnostics";
import { resolveContainedWorkspacePath } from "./diagnostics_core";
import { fetchRemotePrFindings, runLocalCliReview } from "./runner";
import { OpenRabbitSidebarProvider } from "./sidebar";
import { buildStatusBarText } from "./sidebar_core";
import { ExtensionFinding, FindingSeverity, LocalReviewMode, ReviewReportState } from "./types";

function getPrimaryWorkspaceRoot(): string | null {
  const folder = vscode.workspace.workspaceFolders?.[0];
  return folder ? folder.uri.fsPath : null;
}

export function activate(context: vscode.ExtensionContext): void {
  const diagnostics = new OpenRabbitDiagnosticManager();
  const sidebar = new OpenRabbitSidebarProvider();
  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 95);
  statusBar.text = buildStatusBarText(null);
  statusBar.command = "openrabbit.reviewLocal";
  statusBar.tooltip = "Run OpenRabbit Pre-PR Local Review";
  statusBar.show();

  const treeView = vscode.window.createTreeView("openrabbit.findingsView", {
    treeDataProvider: sidebar,
    showCollapseAll: true,
  });

  const applyReportState = (workspaceRoot: string, state: ReviewReportState | null): void => {
    sidebar.setState(state);
    statusBar.text = buildStatusBarText(state);
    if (!state) {
      diagnostics.clear();
      return;
    }
    diagnostics.update(workspaceRoot, state.findings);
  };

  const executeLocalReview = async (mode: LocalReviewMode, baseBranch?: string): Promise<void> => {
    const workspaceRoot = getPrimaryWorkspaceRoot();
    if (!workspaceRoot) {
      void vscode.window.showWarningMessage("OpenRabbit: Open a workspace folder to run reviews.");
      return;
    }
    const cfg = vscode.workspace.getConfiguration("openrabbit");
    const cliPath = cfg.get<string>("cliPath", "openrabbit");
    const minSeverity = cfg.get<FindingSeverity>("minSeverity", "low");
    const includeUntracked = cfg.get<boolean>("includeUntracked", true);

    statusBar.text = "$(sync~spin) OpenRabbit: Reviewing...";
    try {
      const state = await vscode.window.withProgress(
        {
          location: vscode.ProgressLocation.Notification,
          title: `OpenRabbit: Running ${mode} review...`,
        },
        () =>
          runLocalCliReview({
            cliPath,
            workspaceRoot,
            mode,
            baseBranch,
            minSeverity,
            includeUntracked,
          })
      );
      applyReportState(workspaceRoot, state);
    } catch (err) {
      statusBar.text = "$(warning) OpenRabbit: Error";
      const message = err instanceof Error ? err.message : String(err);
      void vscode.window.showErrorMessage(message);
    }
  };

  context.subscriptions.push(
    diagnostics,
    statusBar,
    treeView,
    vscode.commands.registerCommand("openrabbit.reviewLocal", () => executeLocalReview("local")),
    vscode.commands.registerCommand("openrabbit.reviewStaged", () => executeLocalReview("staged")),
    vscode.commands.registerCommand("openrabbit.reviewBranch", async () => {
      const cfg = vscode.workspace.getConfiguration("openrabbit");
      const defaultBase = cfg.get<string>("defaultBaseBranch", "main");
      const chosen = await vscode.window.showInputBox({
        prompt: "Base Git branch or tag to diff against",
        value: defaultBase,
      });
      if (chosen) {
        await executeLocalReview("branch", chosen);
      }
    }),
    vscode.commands.registerCommand("openrabbit.fetchPrFindings", async () => {
      const workspaceRoot = getPrimaryWorkspaceRoot();
      if (!workspaceRoot) {
        void vscode.window.showWarningMessage("OpenRabbit: Open a workspace folder first.");
        return;
      }
      const cfg = vscode.workspace.getConfiguration("openrabbit");
      const serverUrl = cfg.get<string>("serverUrl", "");
      const apiKeyEnv = cfg.get<string>("apiKeyEnv", "OPENRABBIT_API_KEY");
      const repository = await vscode.window.showInputBox({
        prompt: "Repository slug (owner/repo)",
        placeHolder: "Sohail-Shaikh-07/openrabbit",
      });
      if (!repository) {
        return;
      }
      const prInput = await vscode.window.showInputBox({
        prompt: "Pull Request number",
        placeHolder: "42",
      });
      if (!prInput) {
        return;
      }
      try {
        const state = await fetchRemotePrFindings({
          serverUrl,
          repository,
          prNumber: Number(prInput),
          apiKeyEnv,
        });
        applyReportState(workspaceRoot, state);
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        void vscode.window.showErrorMessage(message);
      }
    }),
    vscode.commands.registerCommand("openrabbit.clearFindings", () => {
      const workspaceRoot = getPrimaryWorkspaceRoot() ?? ".";
      applyReportState(workspaceRoot, null);
    }),
    vscode.commands.registerCommand(
      "openrabbit.openFinding",
      async (finding?: ExtensionFinding) => {
        const workspaceRoot = getPrimaryWorkspaceRoot();
        if (!workspaceRoot || !finding) {
          return;
        }
        const contained = resolveContainedWorkspacePath(workspaceRoot, finding.file);
        if (!contained) {
          void vscode.window.showWarningMessage(
            "OpenRabbit blocked opening a path outside the workspace."
          );
          return;
        }
        const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(contained));
        const lineIndex = Math.max(0, finding.line - 1);
        const pos = new vscode.Position(lineIndex, 0);
        await vscode.window.showTextDocument(doc, {
          selection: new vscode.Range(pos, pos),
        });
      }
    ),
    vscode.workspace.onDidSaveTextDocument(() => {
      const cfg = vscode.workspace.getConfiguration("openrabbit");
      if (cfg.get<boolean>("reviewOnSave", false)) {
        void executeLocalReview("local");
      }
    })
  );
}

export function deactivate(): void {
  // All resources are registered in context.subscriptions.
}
