/**
 * VS Code DiagnosticCollection adapter backed by `diagnostics_core` (OP-225).
 */

import * as vscode from "vscode";
import {
  DiagnosticLevel,
  NormalizedDiagnosticEntry,
  groupFindingsIntoDiagnostics,
} from "./diagnostics_core";
import { ExtensionFinding } from "./types";

function toVscodeSeverity(level: DiagnosticLevel): vscode.DiagnosticSeverity {
  if (level === "error") {
    return vscode.DiagnosticSeverity.Error;
  }
  if (level === "warning") {
    return vscode.DiagnosticSeverity.Warning;
  }
  return vscode.DiagnosticSeverity.Information;
}

export class OpenRabbitDiagnosticManager implements vscode.Disposable {
  private readonly collection: vscode.DiagnosticCollection;
  private entriesByUri = new Map<string, readonly NormalizedDiagnosticEntry[]>();

  public constructor() {
    this.collection = vscode.languages.createDiagnosticCollection("openrabbit");
  }

  public clear(): void {
    this.collection.clear();
    this.entriesByUri.clear();
  }

  public update(workspaceRoot: string, findings: readonly ExtensionFinding[]): void {
    this.clear();
    const grouped = groupFindingsIntoDiagnostics(workspaceRoot, findings);
    for (const [absPath, entries] of grouped.entries()) {
      const uri = vscode.Uri.file(absPath);
      const diagnostics: vscode.Diagnostic[] = entries.map((entry) => {
        const range = new vscode.Range(
          new vscode.Position(entry.zeroBasedStartLine, 0),
          new vscode.Position(entry.zeroBasedEndLine, 200)
        );
        const diag = new vscode.Diagnostic(
          range,
          entry.message,
          toVscodeSeverity(entry.level)
        );
        diag.source = "OpenRabbit";
        diag.code = entry.code;
        return diag;
      });
      this.collection.set(uri, diagnostics);
      this.entriesByUri.set(uri.toString(), entries);
    }
  }

  public getEntriesForUri(uri: vscode.Uri): readonly NormalizedDiagnosticEntry[] {
    return this.entriesByUri.get(uri.toString()) ?? [];
  }

  public dispose(): void {
    this.collection.dispose();
    this.entriesByUri.clear();
  }
}
