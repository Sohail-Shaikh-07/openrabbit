import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

describe("PersonalSettingsView (OP-210)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "#personal";
  });

  it("edits personal author overrides, switches PR summary HTML markers, and resets to repo defaults", () => {
    render(<App initialDemoMode />);

    expect(
      screen.getByRole("heading", { name: "Pull Request Author Overrides" }),
    ).toBeInTheDocument();

    const detectionSelect = screen.getByLabelText(
      "Detection Mode Override",
    ) as HTMLSelectElement;
    expect(detectionSelect.value).toBe("repo_default");

    fireEvent.change(detectionSelect, { target: { value: "precise" } });
    fireEvent.click(screen.getByRole("button", { name: /Save Personal Settings/i }));

    expect(
      screen.getByText(
        "Saved personal PR author overrides and summary preferences.",
      ),
    ).toBeInTheDocument();
    expect(detectionSelect.value).toBe("precise");

    // Switch HTML summary marker style from Full -> Shorthand
    expect(
      screen.getByText(/OpenRabbit's pull request summary starts here/i),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Summary marker style"), {
      target: { value: "short" },
    });
    expect(screen.getByText(/openrabbit:summary:start/i)).toBeInTheDocument();

    // Reset back to Repo defaults
    fireEvent.click(screen.getByRole("button", { name: /Reset to Repo Defaults/i }));
    expect(detectionSelect.value).toBe("repo_default");
  });

  it("registers a Personal MCP server, connects Jira, and revokes other device sessions", () => {
    render(<App initialDemoMode />);

    fireEvent.change(screen.getByLabelText("Personal MCP server name"), {
      target: { value: "jira-personal-mcp" },
    });
    fireEvent.change(screen.getByLabelText("Personal MCP server HTTPS URL"), {
      target: { value: "https://mcp.atlassian.example/mcp" },
    });
    fireEvent.change(screen.getByLabelText("Personal MCP auth token env var"), {
      target: { value: "PERSONAL_JIRA_MCP_TOKEN" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Add MCP/i }));

    expect(screen.getByText("jira-personal-mcp")).toBeInTheDocument();
    expect(screen.getByText("env:PERSONAL_JIRA_MCP_TOKEN")).toBeInTheDocument();

    // Connect Jira identity
    fireEvent.change(screen.getByLabelText("Jira handle"), {
      target: { value: "sohail@openrabbit.example" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Connect Jira" }));
    expect(screen.getByText("sohail@openrabbit.example")).toBeInTheDocument();

    // Active Sessions: 2 initially -> Revoke Other Sessions leaves only current session
    expect(
      screen.getByText(/Safari 18 on macOS 15/i),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Revoke Other Sessions" }));
    expect(screen.queryByText(/Safari 18 on macOS 15/i)).not.toBeInTheDocument();
    expect(
      screen.getByText("Revoked all other browser and device sessions."),
    ).toBeInTheDocument();
  });
});
