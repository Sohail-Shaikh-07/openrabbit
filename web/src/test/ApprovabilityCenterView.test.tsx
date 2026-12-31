import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

describe("ApprovabilityCenterView (OP-214)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "#approvability";
  });

  it("edits and validates .openrabbit/approvability.md policies and fails closed on invalid YAML", () => {
    render(<App initialDemoMode />);

    expect(
      screen.getByRole("heading", {
        name: ".openrabbit/approvability.md (Sohail-Shaikh-07/openrabbit)",
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("Preview Mode (Dry-run)")).toBeInTheDocument();

    // Switch to Strict Guarded preset
    fireEvent.click(screen.getByRole("button", { name: "Strict Guarded" }));
    expect(screen.getByText("mode: strict")).toBeInTheDocument();
    expect(screen.getByText("Active Approval")).toBeInTheDocument();

    // Enter invalid mode in frontmatter -> fails closed
    fireEvent.change(screen.getByLabelText("Approvability policy markdown"), {
      target: { value: "---\nmode: invalid_mode\n---\n" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Validate Policy" }));
    expect(screen.getByText("Malformed Policy (Fails Closed)")).toBeInTheDocument();
    expect(screen.getByText("Fail-closed parse error")).toBeInTheDocument();
  });

  it("simulates PR scenarios in Preview Mode, records verdicts, and filters the audit ledger", () => {
    render(<App initialDemoMode />);

    // Open Preview Mode Simulator tab
    fireEvent.click(screen.getByRole("tab", { name: /Preview Mode Simulator/i }));
    fireEvent.click(screen.getByRole("button", { name: /Run Preview Simulation/i }));
    expect(screen.getByText("Would auto-approve (Preview Mode)")).toBeInTheDocument();

    // Switch preset to Restricted auth path (never_approve) and record to ledger
    fireEvent.change(screen.getByLabelText("Simulation scenario preset"), {
      target: { value: "restricted-auth" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Simulate & Record to Ledger/i }));
    expect(
      screen.getByText("Would require human review (Preview Mode)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Recorded simulated verdict \(needs_human_approval\) to audit ledger/i),
    ).toBeInTheDocument();

    // Switch to Verdict Audit Ledger tab and filter to Approved
    fireEvent.click(screen.getByRole("tab", { name: /Verdict Audit Ledger/i }));
    expect(
      screen.getByText("refactor(auth): adjust session cookie TTL parsing"),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Filter ledger by verdict"), {
      target: { value: "approve" },
    });
    expect(
      screen.getByText("feat(rag): deduplicate symbol call edges during re-index"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("refactor(auth): adjust session cookie TTL parsing"),
    ).not.toBeInTheDocument();
  });
});
