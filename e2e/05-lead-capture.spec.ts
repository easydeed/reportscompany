// LR-026 J5 (visitor), the public property page /p/{code} (design §6).
//
// The visitor fills the page's own form; the agent is told by text at the Twilio
// double. Consent: the box is required in the page and at the API. The wording
// beside the box is what the browser sends as consent_text; that it is STORED is
// covered at the database by apps/api/tests/test_leads_require_consent.py, because
// the test runner is given no database URL (stack.py) and no API returns the text.
//
// The second public form, /cma/{code} (the visitor picks SMS or email and the worker
// sends them the report), needs the SimplyRETS double and lands with J3.
import type { APIRequestContext, Page, Request } from "@playwright/test";
import { test, expect } from "./support/test";
import { apiUrl, identities, loginToApi, type Role } from "./support/identities";
import { inbox, resetInbox } from "./support/inbox";

const WITH_CREDITS = "e2e-j5-credits";
const NO_CREDITS = "e2e-j5-no-credits";
const OWNER: Record<string, Role> = { [WITH_CREDITS]: "regular", [NO_CREDITS]: "sponsored_a" };

const e164 = (phone: string) => `+1${phone.replace(/\D/g, "")}`;
const visitor = (tag: string) => {
  const run = (process.env.E2E_RUN_ID ?? "local").slice(0, 8);
  return { name: `J5 Visitor ${tag}`, email: `e2e+${run}-j5-${tag}@test-tenant.example.com`, phone: "(213) 555-0177" };
};

const submit = (page: Page) => page.getByRole("button", { name: "Get More Information" });

async function fillForm(page: Page, v: ReturnType<typeof visitor>) {
  await page.locator("#name").fill(v.name);
  await page.locator("#email").fill(v.email);
  await page.locator("#phone").fill(v.phone);
}

/** The agent's own view of the page's leads, through the API the leads page uses. */
async function leadsFor(request: APIRequestContext, code: string): Promise<Array<Record<string, unknown>>> {
  const { property_report_id } = identities().objects.j5_pages[code];
  const token = await loginToApi(request, OWNER[code]);
  const res = await request.get(`${apiUrl()}/v1/leads`, {
    headers: { Authorization: `Bearer ${token}` }, params: { property_report_id },
  });
  expect(res.status()).toBe(200);
  return (await res.json()).leads;
}

async function creditsOf(request: APIRequestContext, accountId: string): Promise<number> {
  const token = await loginToApi(request, "admin");
  const res = await request.get(`${apiUrl()}/v1/admin/sms/credits`, { headers: { Authorization: `Bearer ${token}` } });
  expect(res.status()).toBe(200);
  const row = (await res.json()).accounts.find((a: { account_id: string }) => a.account_id === accountId);
  return row ? row.sms_credits : 0;
}

/** Tick the box, submit, and return the capture request the page sent. */
async function submitWithConsent(page: Page): Promise<Request> {
  await page.locator("#consent_given").check();
  const [res] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith("/v1/leads/capture")),
    submit(page).click(),
  ]);
  expect(res.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Thank You!" })).toBeVisible();
  return res.request();
}

test.beforeEach(async ({ request }) => { await resetInbox(request); });

test("J5: no consent, no lead; with consent, one lead and one text to the agent", async ({ page, request }) => {
  const { account_id, agent_phone } = identities().objects.j5_pages[WITH_CREDITS];
  const v = visitor("sms");
  const captures: Request[] = [];
  page.on("request", (r) => { if (r.url().endsWith("/v1/leads/capture")) captures.push(r); });

  await page.goto(`/p/${WITH_CREDITS}`);
  await fillForm(page, v);
  const consent = page.locator("#consent_given");
  await expect(consent).not.toBeChecked();
  const wording = (await page.locator('label[for="consent_given"]').innerText()).trim();
  expect(wording.length).toBeGreaterThan(20);

  // The page: the box is required, so submitting without it sends nothing.
  await submit(page).click();
  expect(await consent.evaluate((el: HTMLInputElement) => el.validity.valueMissing)).toBe(true);
  expect(captures).toHaveLength(0);

  // The API: a caller that skips the page is refused too, and stores nothing.
  const refused = await request.post(`${apiUrl()}/v1/leads/capture`, {
    data: { short_code: WITH_CREDITS, name: v.name, email: v.email, consent_given: false, source: "qr_scan" },
    failOnStatusCode: false,
  });
  expect(refused.status()).toBe(422);
  expect(await leadsFor(request, WITH_CREDITS)).toHaveLength(0);
  expect(await inbox(request, { vendor: "twilio", to: e164(agent_phone), count: 0 })).toHaveLength(0);

  // With consent.
  const before = await creditsOf(request, account_id);
  const sent = (await submitWithConsent(page)).postDataJSON();
  expect(sent.consent_given).toBe(true);
  expect(sent.consent_text).toBe(wording);

  const leads = await leadsFor(request, WITH_CREDITS);
  expect(leads).toHaveLength(1);
  expect(leads[0]).toMatchObject({ name: v.name, email: v.email, consent_given: true, status: "new" });
  expect(leads[0].sms_sent_at).toBeTruthy();

  const [text] = await inbox(request, { vendor: "twilio", to: e164(agent_phone), count: 1 });
  expect(text.body).toContain(v.name);
  expect(text.body).toContain("5 Fixture Lane");
  expect(await creditsOf(request, account_id)).toBe(before - 1);
});

test("J5: an agent with no SMS credits gets no text, and the lead is still recorded", async ({ page, request }) => {
  const { agent_phone } = identities().objects.j5_pages[NO_CREDITS];
  const v = visitor("nocredit");
  await page.goto(`/p/${NO_CREDITS}`);
  await fillForm(page, v);
  await submitWithConsent(page);

  const leads = await leadsFor(request, NO_CREDITS);
  expect(leads).toHaveLength(1);
  expect(leads[0]).toMatchObject({ email: v.email, consent_given: true });
  expect(leads[0].sms_sent_at).toBeNull();
  // The text would have been sent inside the capture request, before it answered.
  expect(await inbox(request, { vendor: "twilio", to: e164(agent_phone), count: 0 })).toHaveLength(0);
});

// ---------------------------------------------------------------------------
// The home-value page /cma/{agent_code}: the visitor types an address (SiteX
// double), confirms the home, picks text or email, ticks consent, and the worker
// sends them their report (SimplyRETS double for the comparable sales).

const CMA_WITH_CREDITS = "e2ecma1";
const CMA_NO_CREDITS = "e2ecma0";
const CMA_OWNER: Record<string, Role> = { [CMA_WITH_CREDITS]: "regular", [CMA_NO_CREDITS]: "sponsored_a" };

async function cmaLeads(request: APIRequestContext, code: string) {
  const token = await loginToApi(request, CMA_OWNER[code]);
  const res = await request.get(`${apiUrl()}/v1/leads`, { headers: { Authorization: `Bearer ${token}` }, params: { limit: 200 } });
  expect(res.status()).toBe(200);
  return ((await res.json()).leads as Array<Record<string, unknown>>).filter((l) => l.source === "cma_page");
}

async function findHome(page: Page, code: string) {
  await page.goto(`/cma/${code}`);
  await page.getByLabel("Street address").fill("7 Fixture Court, Irvine, CA 92602");
  await page.getByRole("button", { name: "Find my home" }).click();
  await expect(page.getByRole("heading", { name: "Is this your home?" })).toBeVisible({ timeout: 30_000 });
  await page.getByRole("button", { name: "Yes, that's it" }).click();
  await expect(page.getByRole("heading", { name: "Where should it go?" })).toBeVisible();
}

test("J5 /cma: the box is required; a text request sends one text with the report link", async ({ page, request }) => {
  test.setTimeout(180_000);
  const phone = "(213) 555-0188";
  await findHome(page, CMA_WITH_CREDITS);
  await page.getByRole("radio", { name: "Text me" }).click();
  await page.getByLabel("Mobile number").fill(phone);
  await page.getByLabel("Your name").fill("J5 Texter");
  const send = page.getByRole("button", { name: "Text me my report" });
  await expect(send, "no consent, no submit").toBeDisabled();

  const refused = await request.post(`${apiUrl()}/v1/cma/${CMA_WITH_CREDITS}/request`, {
    failOnStatusCode: false,
    data: { phone: e164(phone), delivery_method: "sms", consent_given: false, property_apn: "x", property_fips: "06059",
            property_address: "7 Fixture Court", property_city: "Irvine", property_state: "CA", property_zip: "92602" },
  });
  expect(refused.status()).toBe(422);

  await page.getByText(/^I agree to receive my report/).click();
  await expect(send).toBeEnabled();
  const [req] = await Promise.all([
    page.waitForResponse((r) => r.request().method() === "POST" && /\/v1\/cma\/[^/]+\/request$/.test(r.url())),
    send.click(),
  ]);
  expect(req.status()).toBe(200);
  const sent = req.request().postDataJSON();
  expect(sent.consent_given).toBe(true);
  expect(sent.consent_text).toBeTruthy();

  const [text] = await inbox(request, { vendor: "twilio", to: e164(phone), count: 1, timeoutMs: 120_000 });
  expect(text.body ?? "").toMatch(/https?:\/\//);
  const leads = await cmaLeads(request, CMA_WITH_CREDITS);
  expect(leads.filter((l) => l.phone === e164(phone) || l.phone === phone)).toHaveLength(1);
});

test("J5 /cma: an email request sends one email with the report link", async ({ page, request }) => {
  test.setTimeout(180_000);
  const email = visitor("cma-email").email;
  await findHome(page, CMA_WITH_CREDITS);
  await page.getByRole("radio", { name: "Email me" }).click();
  await page.getByLabel("Email address").fill(email);
  await page.getByText(/^I agree to receive my report/).click();
  const [req] = await Promise.all([
    page.waitForResponse((r) => r.request().method() === "POST" && /\/v1\/cma\/[^/]+\/request$/.test(r.url())),
    page.getByRole("button", { name: "Email me my report" }).click(),
  ]);
  expect(req.status()).toBe(200);
  const [mail] = await inbox(request, { vendor: "sendgrid", to: email, count: 1, timeoutMs: 120_000 });
  expect(mail.html ?? mail.text ?? "").toMatch(/https?:\/\//);
  expect((await cmaLeads(request, CMA_WITH_CREDITS)).filter((l) => l.email === email)).toHaveLength(1);
});

test("J5 /cma: with no SMS credits no text is sent, and the lead is still recorded", async ({ page, request }) => {
  test.setTimeout(180_000);
  const phone = "(213) 555-0189";
  await findHome(page, CMA_NO_CREDITS);
  await page.getByRole("radio", { name: "Text me" }).click();
  await page.getByLabel("Mobile number").fill(phone);
  await page.getByText(/^I agree to receive my report/).click();
  const [req] = await Promise.all([
    page.waitForResponse((r) => r.request().method() === "POST" && /\/v1\/cma\/[^/]+\/request$/.test(r.url())),
    page.getByRole("button", { name: "Text me my report" }).click(),
  ]);
  console.log("J5 cma no-credit response:", req.status(), await req.text());
  expect(req.status()).toBe(200);
  await page.waitForTimeout(30_000); // the worker's turn
  expect(await inbox(request, { vendor: "twilio", to: e164(phone), count: 0 })).toHaveLength(0);
  expect((await cmaLeads(request, CMA_NO_CREDITS)).filter((l) => l.phone === e164(phone) || l.phone === phone)).toHaveLength(1);
});
