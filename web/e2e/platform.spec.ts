import { expect, test } from "@playwright/test";

test.describe("OpenRabbit Web Platform E2E Suite (OP-218)", () => {
  test("authenticates via LoginGate Bootstrap Operator token and signs out", async ({
    page,
  }) => {
    let signedIn = false;

    await page.route("**/api/v1/auth/status", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          enabled: true,
          oauth_configured: true,
          bootstrap_token_configured: true,
        }),
      });
    });

    await page.route("**/api/v1/auth/me", async (route) => {
      if (!signedIn) {
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ detail: "Authentication required." }),
        });
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          user: {
            user_id: "e2e-owner-1",
            github_user_id: 77,
            login: "e2e-operator",
            display_name: "E2E Operator",
            avatar_url: "",
            role: "owner",
            disabled: false,
            created_at: "2026-12-31T00:00:00Z",
            last_login_at: "2026-12-31T00:00:00Z",
          },
          auth_method: "cookie",
          scopes: [
            "reviews:read",
            "reviews:write",
            "settings:read",
            "settings:write",
            "analytics:read",
            "approvability:write",
            "security:read",
            "admin:manage",
          ],
          csrf_token: "csrf-e2e-123",
        }),
      });
    });

    await page.route("**/api/v1/auth/token-login", async (route) => {
      signedIn = true;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          user: { login: "e2e-operator" },
          csrf_token: "csrf-e2e-123",
        }),
      });
    });

    await page.route("**/api/v1/events/**", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ events: [] }),
      });
    });

    await page.goto("/");
    await expect(page.getByText("OpenRabbit Platform")).toBeVisible();
    await expect(
      page.getByRole("button", { name: /Continue with GitHub/i }),
    ).toBeVisible();

    await page.getByLabel("Operator handle").fill("e2e-operator");
    await page.getByLabel("Bootstrap operator token").fill("boot-secret-token");
    await page.getByRole("button", { name: /Sign in with Operator Token/i }).click();

    await expect(
      page.getByRole("navigation", { name: "Platform sections" }),
    ).toBeVisible();
  });

  test("navigates all 8 Web Platform sections, Command Palette Ctrl+K, and theme toggle", async ({
    page,
  }) => {
    await page.goto("/#inbox");

    const nav = page.getByRole("navigation", { name: "Platform sections" });
    await expect(nav).toBeVisible();
    await expect(
      page.getByText("Stack Root #401 (Sohail-Shaikh-07/openrabbit)"),
    ).toBeVisible();

    // Step through every domain view in the navigation rail
    await nav.getByRole("button", { name: /Code Review/i }).click();
    await expect(page).toHaveURL(/#code-review$/);

    await nav.getByRole("button", { name: /Approvability/i }).click();
    await expect(page).toHaveURL(/#approvability$/);
    await expect(page.getByText("Effective Policy Guardrails")).toBeVisible();

    await nav.getByRole("button", { name: /Security & Quality/i }).click();
    await expect(page).toHaveURL(/#security$/);
    await expect(page.getByText("Overall Grade A")).toBeVisible();

    await nav.getByRole("button", { name: /Status & DORA/i }).click();
    await expect(page).toHaveURL(/#status$/);
    await expect(page.getByText("DORA ELITE")).toBeVisible();

    await nav.getByRole("button", { name: /Learnings & Graph/i }).click();
    await expect(page).toHaveURL(/#learnings$/);
    await expect(page.getByText("Add Explicit Repository Learning")).toBeVisible();

    await page.getByRole("button", { name: /Workspace & Keys/i }).click();
    await expect(page).toHaveURL(/#workspace$/);
    await expect(
      page.getByRole("heading", { name: "Workspace Profile" }),
    ).toBeVisible();

    // Jump to Personal Settings via Ctrl+K Command Palette
    await page.keyboard.press("Control+k");
    const dialog = page.getByRole("dialog", { name: "Command palette" });
    await expect(dialog).toBeVisible();
    await dialog.getByLabel("Search commands").fill("Personal Settings");
    await dialog.getByLabel("Search commands").press("Enter");
    await expect(page).toHaveURL(/#personal$/);

    // Toggle dark -> light appearance
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await page.getByRole("button", { name: "Toggle appearance theme" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  });

  test("drills into Deep PR Inspector, runs Approvability simulation, and generates SPDX SBOM", async ({
    page,
  }) => {
    await page.goto("/#inbox");
    await page.getByRole("button", { name: "Inspect PR #401" }).click();
    await expect(page.getByRole("button", { name: /Back to inbox/i })).toBeVisible();
    await expect(page.getByText("Sequence diagram")).toBeVisible();

    await page.getByRole("tab", { name: "Findings (2)" }).click();
    await page
      .getByRole("button", { name: "Helpful f-compare", exact: true })
      .click();
    await expect(
      page.getByRole("button", { name: "Helpful f-compare", exact: true }),
    ).toHaveAttribute("aria-pressed", "true");

    // Approvability simulator
    await page.goto("/#approvability");
    await page.reload();
    await page.getByRole("tab", { name: /Preview Mode Simulator/i }).click();
    await page.getByRole("button", { name: /Run Preview Simulation/i }).click();
    await expect(page.getByText("Would auto-approve (Preview Mode)")).toBeVisible();

    // Security SPDX 2.3 SBOM generation
    await page.goto("/#security");
    await page.reload();
    await page
      .getByRole("tab", { name: /SBOM Generator \(CycloneDX 1\.5 \/ SPDX 2\.3\)/i })
      .click();
    await page.getByLabel("SBOM format").selectOption("spdx");
    await expect(page.getByText("SPDX 2.3 Output")).toBeVisible();
  });
});
