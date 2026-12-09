// LR-026 J10: boundaries for every role (design §6). Never waived (§2.6): no
// test.fail() in this file. Each refusal has a positive control beside it, so a
// refusal cannot pass because the page or endpoint is simply broken.
//
// The web middleware decodes the session token without verifying it, so the page
// redirects are a convenience; the API refusals are the boundary, and both are
// asserted.
import type { APIRequestContext } from "@playwright/test";
import { test, expect } from "./support/test";
import { apiUrl, identities, loginThroughPage, loginToApi, type Role } from "./support/identities";

const APP_ROUTES = [
  "/app", "/app/reports", "/app/schedules", "/app/leads", "/app/people", "/app/property",
  "/app/branding", "/app/settings", "/app/billing", "/app/account", "/app/get-started",
  "/app/lead-page", "/app/help", "/app/admin", "/app/company", "/app/affiliate",
];

async function apiGet(request: APIRequestContext, token: string | null, path: string) {
  return request.get(`${apiUrl()}${path}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    failOnStatusCode: false,
  });
}

test.describe("J10 signed out", () => {
  for (const route of APP_ROUTES) {
    test(`signed out, ${route} redirects to /login`, async ({ page }) => {
      await page.goto(route);
      await expect(page).toHaveURL(/\/login(\?|$)/);
    });
  }

  test("signed out, the API refuses tenant and admin reads with 401", async ({ request }) => {
    const { objects } = identities();
    for (const path of [`/v1/reports/${objects.b_report}`, `/v1/schedules/${objects.b_schedule}`,
                        `/v1/leads/${objects.b_lead}`, "/v1/admin/metrics", "/v1/company/overview"]) {
      expect((await apiGet(request, null, path)).status(), path).toBe(401);
    }
  });

  test("a wrong password is refused and issues no session", async ({ request }) => {
    const { email } = identities().roles.regular;
    const res = await request.post(`${apiUrl()}/v1/auth/login`, {
      data: { email, password: "not-the-password" }, failOnStatusCode: false,
    });
    expect(res.status()).toBe(401);
    expect(res.headers()["set-cookie"] ?? "").not.toContain("mr_token=");
  });

  test("a forged, unsigned admin token is refused by the API", async ({ request }) => {
    const { regular } = identities().roles;
    const b64 = (o: object) => Buffer.from(JSON.stringify(o)).toString("base64url");
    const forged = `${b64({ alg: "none", typ: "JWT" })}.${b64({
      sub: regular.account_id, account_id: regular.account_id, is_platform_admin: true,
      exp: Math.floor(Date.now() / 1000) + 3600 })}.`;
    expect((await apiGet(request, forged, "/v1/admin/metrics")).status()).toBe(401);
  });
});

test.describe("J10 role boundaries", () => {
  test("regular: /app/admin and /app/company redirect to /app; the API answers 403", async ({ page, request }) => {
    await loginThroughPage(page, "regular");
    for (const route of ["/app/admin", "/app/company", "/app/affiliate"]) {
      await page.goto(route);
      await expect(page, route).toHaveURL(/\/app\/?$/);
    }
    const token = await loginToApi(request, "regular");
    expect((await apiGet(request, token, "/v1/admin/metrics")).status()).toBe(403);
    expect((await apiGet(request, token, "/v1/company/overview")).status()).toBe(403);
  });

  test("company A: the API refuses the admin console with 403", async ({ request }) => {
    const token = await loginToApi(request, "company_a");
    expect((await apiGet(request, token, "/v1/admin/metrics")).status()).toBe(403);
  });

  test("positive control: the admin reaches /app/admin and the admin API", async ({ page, request }) => {
    await loginThroughPage(page, "admin");
    await page.goto("/app/admin");
    await expect(page).toHaveURL(/\/app\/admin\/?$/);
    const token = await loginToApi(request, "admin");
    expect((await apiGet(request, token, "/v1/admin/metrics")).status()).toBe(200);
  });

  test("positive control: company A reaches /app/company and its overview", async ({ page, request }) => {
    await loginThroughPage(page, "company_a");
    await page.goto("/app/company");
    await expect(page).toHaveURL(/\/app\/company\/?$/);
    const token = await loginToApi(request, "company_a");
    expect((await apiGet(request, token, "/v1/company/overview")).status()).toBe(200);
  });
});

test.describe("J10 tenant isolation", () => {
  const reads = () => {
    const { objects } = identities();
    return [`/v1/reports/${objects.b_report}`, `/v1/schedules/${objects.b_schedule}`, `/v1/leads/${objects.b_lead}`];
  };

  for (const role of ["regular", "rep_a", "company_a", "sponsored_a", "affiliate"] as Role[]) {
    test(`${role} cannot read tenant B's report, schedule or lead by ID (404)`, async ({ request }) => {
      const token = await loginToApi(request, role);
      for (const path of reads()) {
        const res = await apiGet(request, token, path);
        expect(res.status(), `${role} GET ${path}`).toBe(404);
        expect(await res.text(), `${role} GET ${path} leaked B data`).not.toMatch(/Fixture|fixed-id|b-lead@/);
      }
    });
  }

  test("positive control: tenant B's rep reads its own report, schedule and lead", async ({ request }) => {
    const token = await loginToApi(request, "rep_b");
    for (const path of reads()) {
      expect((await apiGet(request, token, path)).status(), `rep_b GET ${path}`).toBe(200);
    }
  });
});
