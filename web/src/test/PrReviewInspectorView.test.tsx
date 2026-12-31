import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

function openInspectorFor403() {
  render(<App initialDemoMode />);
  fireEvent.click(screen.getByRole("button", { name: "Inspect PR #403" }));
}

describe("PrReviewInspectorView (OP-213)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "#inbox";
  });

  it("renders the walkthrough, sequence diagram, stack chain, and ticket compliance", () => {
    openInspectorFor403();

    expect(screen.getByRole("heading", { name: "Summary" })).toBeInTheDocument();
    expect(screen.getByText("Sequence diagram")).toBeInTheDocument();
    const participants = screen.getByLabelText("Participants");
    expect(within(participants).getByText("HTTP API")).toBeInTheDocument();
    expect(screen.getByText("POST with X-OpenRabbit-CSRF")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Show Mermaid source/i }));
    expect(screen.getByLabelText("Mermaid source").textContent).toContain(
      "sequenceDiagram",
    );

    const chain = screen.getByLabelText("Stack chain");
    expect(within(chain).getByText("#401")).toBeInTheDocument();
    expect(within(chain).getByText("#403")).toBeInTheDocument();
    expect(screen.getByText("Rotate the token on login")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Back to inbox/i }));
    expect(screen.getByRole("tab", { name: /All PRs/i })).toBeInTheDocument();
  });

  it("votes on findings, resolves threads, and queues Finishing Touches without duplicates", () => {
    openInspectorFor403();

    fireEvent.click(screen.getByRole("tab", { name: "Findings (2)" }));
    expect(
      screen.getByText("Use constant-time comparison for CSRF tokens"),
    ).toBeInTheDocument();
    expect(screen.getByText("Committable suggestion")).toBeInTheDocument();
    expect(screen.getAllByText("AI Prompt for your coding agent")).toHaveLength(2);

    const up = screen.getByRole("button", { name: "Helpful f-compare" });
    fireEvent.click(up);
    expect(up).toHaveAttribute("aria-pressed", "true");
    expect(up.textContent).toContain("1");
    const down = screen.getByRole("button", { name: "Not helpful f-compare" });
    fireEvent.click(down);
    expect(down).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Helpful f-compare" }).textContent).toContain(
      "0",
    );

    fireEvent.click(screen.getByRole("button", { name: "Resolve f-rotation" }));
    expect(screen.getByRole("tab", { name: "Findings (1)" })).toBeInTheDocument();
    expect(screen.getByText("Resolved")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Queue Fix PR for f-compare" }));
    expect(screen.getByText("Queued Queue Fix PR.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Queue Fix PR for f-compare" }));
    expect(screen.getByText("Queue Fix PR is already queued.")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: /Check Runs/i }));
    expect(screen.getByText("OpenRabbit - Approvability")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: "Finishing Touches" }));
    fireEvent.click(screen.getByRole("button", { name: /\/openrabbit test/i }));
    const history = screen.getByLabelText("Action history");
    expect(within(history).getByText("/openrabbit test")).toBeInTheDocument();
    expect(within(history).getByText("Queue Fix PR")).toBeInTheDocument();
  });
});
