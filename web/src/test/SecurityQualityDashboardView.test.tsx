import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

describe("SecurityQualityDashboardView (OP-215)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "#security";
  });

  it("displays A-F Quality Gate scorecards, switches repository posture, and filters findings", () => {
    render(<App initialDemoMode />);

    expect(
      screen.getByRole("heading", {
        name: "Quality Gate (Sohail-Shaikh-07/openrabbit)",
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("Gate Passed")).toBeInTheDocument();
    expect(screen.getByText("Overall Grade A")).toBeInTheDocument();

    // Switch repository to ml-copilot -> Gate Failed (Blocking) Grade D
    fireEvent.change(screen.getByLabelText("Inspect repository posture"), {
      target: { value: "Sohail-Shaikh-07/ml-copilot" },
    });
    expect(screen.getByText("Gate Failed (Blocking)")).toBeInTheDocument();
    expect(screen.getByText("Overall Grade D")).toBeInTheDocument();

    // Filter findings by Secrets (SEC) scanner -> shows SEC004 + MITRE CWE Top 25
    fireEvent.change(screen.getByLabelText("Filter by scanner"), {
      target: { value: "secrets" },
    });
    expect(screen.getByText("SEC004")).toBeInTheDocument();
    expect(screen.getByText("MITRE CWE Top 25")).toBeInTheDocument();
    expect(screen.queryByText("IAC004")).not.toBeInTheDocument();
  });

  it("generates CycloneDX 1.5 and SPDX 2.3 SBOMs and exports OWASP/CWE/SOC2 compliance reports", () => {
    render(<App initialDemoMode />);

    // Open SBOM Generator tab -> switch to npm package-lock.json and SPDX 2.3
    fireEvent.click(
      screen.getByRole("tab", {
        name: /SBOM Generator \(CycloneDX 1.5 \/ SPDX 2.3\)/i,
      }),
    );
    expect(screen.getByText("CycloneDX 1.5 Output")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "npm package-lock.json" }));
    fireEvent.change(screen.getByLabelText("SBOM format"), {
      target: { value: "spdx" },
    });
    expect(screen.getByText("SPDX 2.3 Output")).toBeInTheDocument();
    expect(screen.getByLabelText("Generated SBOM JSON").textContent).toContain(
      "SPDX-2.3",
    );
    expect(screen.getByText("pkg:npm/react@19.0.0")).toBeInTheDocument();

    // Open Compliance Export tab on ml-copilot and export Markdown
    fireEvent.change(screen.getByLabelText("Inspect repository posture"), {
      target: { value: "Sohail-Shaikh-07/ml-copilot" },
    });
    fireEvent.click(
      screen.getByRole("tab", {
        name: /Compliance Export \(OWASP \/ CWE \/ SOC2\)/i,
      }),
    );
    expect(screen.getByText("Violations Detected")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: /Export Markdown Report/i }),
    );
    expect(
      screen.getByText(/Copied Sohail-Shaikh-07\/ml-copilot compliance Markdown report/i),
    ).toBeInTheDocument();
  });
});
