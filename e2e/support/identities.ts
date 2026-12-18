// LR-026 §5: who the journeys log in as. stack.py's seed generates every password
// for the run and writes them to E2E_IDENTITIES (mode 0600, in the run directory,
// deleted at shutdown). Nothing here is a credential; a missing file is a red run.
import { readFileSync } from "node:fs";
import { expect, type APIRequestContext, type Page } from "@playwright/test";

export type Role =
  | "regular" | "affiliate" | "company_a" | "rep_a" | "sponsored_a" | "company_b" | "rep_b" | "admin";

type Identities = {
  roles: Record<Role, { email: string; password: string; account_id: string }>;
  objects: {
    b_report: string; b_schedule: string; b_lead: string;
    j5_pages: Record<string, { property_report_id: string; account_id: string; sms_credits: number; agent_phone: string }>;
    j5_cma: Record<string, string>;
  };
};

let cached: Identities | undefined;

export function identities(): Identities {
  if (!cached) {
    const path = process.env.E2E_IDENTITIES;
    if (!path) throw new Error("E2E_IDENTITIES is not set: run the journeys through scripts/e2e/stack.py");
    cached = JSON.parse(readFileSync(path, "utf8")) as Identities;
  }
  return cached;
}

export const apiUrl = (): string => {
  const url = process.env.E2E_API_URL;
  if (!url) throw new Error("E2E_API_URL is not set");
  return url;
};

/** Through the real /login page, as a customer would. */
export async function loginThroughPage(page: Page, role: Role): Promise<void> {
  const { email, password } = identities().roles[role];
  await page.goto("/login");
  await page.locator("#email").fill(email);
  await page.locator("#password").fill(password);
  await page.locator('button[type="submit"]').click();
  await page.waitForURL((u) => u.pathname.startsWith("/app"), { timeout: 30_000 });
  // Let the landing page's own client-side redirects settle before the next step.
  await page.waitForLoadState("networkidle");
}

/** Through the real API login; returns the bearer token it issues. */
export async function loginToApi(request: APIRequestContext, role: Role): Promise<string> {
  const { email, password } = identities().roles[role];
  const res = await request.post(`${apiUrl()}/v1/auth/login`, { data: { email, password } });
  expect(res.status(), `API login as ${role}`).toBe(200);
  const body = await res.json();
  expect(typeof body.access_token).toBe("string");
  return body.access_token as string;
}
