/**
 * VS Code TreeDataProvider sidebar view for OpenRabbit (OP-225).
 */

import * as vscode from "vscode";
import { SidebarNodeModel, buildSidebarTreeModel } from "./sidebar_core";
import { ReviewReportState } from "./types";

export class OpenRabbitSidebarProvider implements vscode.TreeDataProvider<SidebarNodeModel> {
  private readonly changeEmitter = new vscode.EventEmitter<SidebarNodeModel | undefined | void>();
  public readonly onDidChangeTreeData = this.changeEmitter.event;
  private currentState: ReviewReportState | null = null;

  public setState(state: ReviewReportState | null): void {
    this.currentState = state;
    this.changeEmitter.fire();
  }

  public getState(): ReviewReportState | null {
    return this.currentState;
  }

  public getTreeItem(element: SidebarNodeModel): vscode.TreeItem {
    const collapsibleState =
      element.collapsible === "expanded"
        ? vscode.TreeItemCollapsibleState.Expanded
        : element.collapsible === "collapsed"
          ? vscode.TreeItemCollapsibleState.Collapsed
          : vscode.TreeItemCollapsibleState.None;

    const item = new vscode.TreeItem(element.label, collapsibleState);
    item.id = element.id;
    item.description = element.description;
    item.tooltip = element.tooltip;
    item.iconPath = new vscode.ThemeIcon(element.iconId);

    if (element.finding) {
      item.command = {
        command: "openrabbit.openFinding",
        title: "Go to Finding Location",
        arguments: [element.finding],
      };
    }
    return item;
  }

  public getChildren(element?: SidebarNodeModel): SidebarNodeModel[] {
    if (!element) {
      return buildSidebarTreeModel(this.currentState);
    }
    return [...element.children];
  }
}
