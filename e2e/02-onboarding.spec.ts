// LR-026 J2 (design §6): onboarding for a regular agent. Through the real pages:
// a step completes from what the user does and survives a reload; "Skip for now"
// on the get-started wizard dismisses onboarding and that persists; "Re-run initial
// setup" brings it back. Completing the wizard sends the first report, which is
// J3/J4's territory (it needs the listings double).
//
// D-254 [JERRY] (the dashboard no longer offers onboarding) is isolated below
// (§2.6); nothing else in this file depends on it.
import { randomUUID } from "node:crypto";
import type { APIRequestContext, Page } from "@playwright/test";
import { test, expect, knownDefect } from "./support/test";
import { apiUrl } from "./support/identities";

type Onboarding = { is_dismissed: boolean; completed_count: number; total_count: number;
                    steps: Array<{ key: string; completed: boolean }> };

async function signUp(page: Page): Promise<{ email: string; first: string }> {
  const id = randomUUID().slice(0, 8);
  const first = `Onboard${id}`;
  const email = `e2e+j2-${id}@test-tenant.example.com`;
  await page.goto("/register");
  await page.locator("#first-name").fill(first);
  await page.locator("#last-name").fill("Agent");
  await page.locator("#reg-email").fill(email);
  await page.locator("#reg-password").fill(`e2e-${randomUUID()}`);
  await page.locator('button[type="submit"]').click();
  await page.waitForURL((u) => u.pathname.startsWith("/app"), { timeout: 30_000 });
  await page.waitForLoadState("networkidle");
  return { email, first };
}

/** The status the web app itself reads, with this browser's own session. */
async function onboarding(page: Page, request: APIRequestContext): Promise<Onboarding> {
  const token = (await page.context().cookies()).find((c) => c.name === "mr_token")!.value;
  const res = await request.get(`${apiUrl()}/v1/onboarding`, { headers: { Authorization: `Bearer ${token}` } });
  expect(res.status()).toBe(200);
  return res.json();
}

const step = (o: Onboarding, key: string) => o.steps.find((s) => s.key === key)!;

test("J2: the profile step completes from the profile page and survives a reload", async ({ page, request }) => {
  await signUp(page);
  const before = await onboarding(page, request);
  expect(before.steps.map((s) => s.key)).toEqual(["profile_complete", "branding_setup", "first_report", "first_schedule"]);
  expect(step(before, "profile_complete").completed).toBe(false);

  await page.goto("/app/settings/profile");
  await page.locator("#first_name").fill("Jordan");
  await page.locator("#last_name").fill("Fixture");
  await page.getByRole("button", { name: /^Save/ }).click();
  await expect(page.getByText(/saved|updated/i).first()).toBeVisible({ timeout: 15_000 });

  await page.reload();
  await expect(page.locator("#first_name")).toHaveValue("Jordan");
  await expect(page.locator("#last_name")).toHaveValue("Fixture");
  const after = await onboarding(page, request);
  expect(step(after, "profile_complete").completed).toBe(true);
  expect(after.completed_count).toBe(before.completed_count + 1);
});

test("J2: Skip for now dismisses onboarding, it stays dismissed, and Re-run brings it back", async ({ page, request }) => {
  await signUp(page);
  expect((await onboarding(page, request)).is_dismissed).toBe(false);

  await page.goto("/app/get-started");
  await expect(page.getByRole("heading", { name: "Put your sphere on autopilot" })).toBeVisible();
  await page.getByRole("button", { name: "Skip for now" }).click();
  await page.waitForURL((u) => u.pathname === "/app");
  expect((await onboarding(page, request)).is_dismissed).toBe(true);

  await page.reload();
  expect((await onboarding(page, request)).is_dismissed, "dismissal persists across a reload").toBe(true);

  await page.goto("/app/settings/profile");
  await page.getByRole("button", { name: "Re-run initial setup" }).click();
  await page.waitForURL((u) => u.pathname === "/app");
  const reset = await onboarding(page, request);
  expect(reset.is_dismissed).toBe(false);
});

// §2.6: a known open defect, isolated. Only its last assertion is waived (knownDefect).
test("D-254: a new agent's dashboard offers onboarding", async ({ page }) => {
  await signUp(page);
  const res = await page.goto("/app");
  expect(res?.status()).toBe(200);
  await page.waitForLoadState("networkidle");
  expect(new URL(page.url()).pathname.startsWith("/app")).toBe(true);
  // Signed up and on the dashboard: only the defect's own assertion is waived.
  await knownDefect("D-254 [JERRY]", "the dashboard redesign dropped DashboardOnboarding; nothing links to /app/get-started",
    async () => {
      const offered = page.url().includes("/app/get-started")
        || (await page.locator('a[href="/app/get-started"]').count()) > 0;
      expect(offered).toBe(true);
    });
});
