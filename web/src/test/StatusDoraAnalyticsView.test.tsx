import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

describe("StatusDoraAnalyticsView (OP-216)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "#status";
  });

  it("switches between Shipped and All Tracked effort modes and displays Workstream Areas", () => {
    render(<App initialDemoMode />);

    expect(
      screen.getByRole("heading", {
        name: "Engineering Status & DORA (Sohail-Shaikh-07/openrabbit)",
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("DORA ELITE")).toBeInTheDocument();
    expect(screen.getByText("mode: shipped")).toBeInTheDocument();
    expect(screen.getByText("7.8h")).toBeInTheDocument();

    // Switch to All Tracked Effort -> 9.0h
    fireEvent.click(screen.getByRole("button", { name: "All Tracked Effort" }));
    expect(screen.getByText("mode: all")).toBeInTheDocument();
    expect(screen.getByText("9.0h")).toBeInTheDocument();
  });

  it("inspects Release Ref windows, 4-key DORA scorecard, and Slack/Discord digest previews", () => {
    render(<App initialDemoMode />);

    // Release Ref Summaries tab
    fireEvent.click(screen.getByRole("tab", { name: /Release Ref Summaries/i }));
    expect(screen.getByText("v[0-9]*")).toBeInTheDocument();
    expect(screen.getByText("v2.3.0")).toBeInTheDocument();

    // 4-Key DORA & PR Velocity tab
    fireEvent.click(screen.getByRole("tab", { name: /4-Key DORA & PR Velocity/i }));
    expect(screen.getByText("Deployment Frequency")).toBeInTheDocument();
    expect(screen.getByText("Lead Time for Changes")).toBeInTheDocument();
    expect(screen.getByText("Change Failure Rate")).toBeInTheDocument();
    expect(screen.getByText("Mean Time to Restore")).toBeInTheDocument();
    expect(screen.getByText("8.4/wk")).toBeInTheDocument();

    // Slack & Discord Digest Preview tab
    fireEvent.click(
      screen.getByRole("tab", { name: /Slack & Discord Digest Preview/i }),
    );
    expect(screen.getByLabelText("Digest payload JSON").textContent).toContain(
      "blocks",
    );
    fireEvent.click(screen.getByRole("button", { name: "Discord Embed" }));
    expect(screen.getByLabelText("Digest payload JSON").textContent).toContain(
      "allowed_mentions",
    );
  });
});
