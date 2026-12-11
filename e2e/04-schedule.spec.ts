// LR-026 J4 (regular agent): a schedule made in the wizard is admitted by the
// ticker, its report is generated, and exactly one email reaches the recipient
// (design §6). At the plan's limit, one more schedule is refused.
//
// The wizard sets whole hours only, so a schedule made at 10:20 first runs at the
// next chosen hour. The test then moves the run time two minutes ahead through
// PATCH /v1/schedules/{id} (the API the edit page uses); from there it is the
// ticker's job alone.
import type { APIRequestContext } from "@playwright/test";
import { test, expect } from "./support/test";
import { apiUrl, loginThroughPage, loginToApi } from "./support/identities";
import { inbox, resetInbox } from "./support/inbox";

const AREA = "Irvine";
const auth = (token: string) => ({ Authorization: `Bearer ${token}` });

async function plan(request: APIRequestContext, token: string) {
  const res = await request.get(`${apiUrl()}/v1/account/plan-usage`, { headers: auth(token) });
  expect(res.status()).toBe(200);
  return res.json();
}

test("J4: a schedule runs on the ticker and sends exactly one email; the plan limit refuses one more", async (
  { page, request }) => {
  test.setTimeout(360_000);
  await resetInbox(request);
  const run = (process.env.E2E_RUN_ID ?? "local").slice(0, 8);
  const recipient = `e2e+${run}-j4@test-tenant.example.com`;
  const token = await loginToApi(request, "regular");
  const { plan: { schedules_limit: limit }, usage: { schedules_active: before } } = await plan(request, token);
  expect(before, "the regular agent starts with room for one schedule").toBe(limit - 1);

  await loginThroughPage(page, "regular");
  await page.goto("/app/schedules/new");
  await page.getByRole("button", { name: /^Market Snapshot/ }).click();
  await page.getByRole("button", { name: "Continue" }).click();
  await page.getByRole("combobox").click();
  await page.getByPlaceholder("Type a city name...").fill(AREA);
  await page.getByRole("option", { name: new RegExp(`^${AREA}`) }).first().click();
  await page.getByRole("button", { name: "Continue" }).click();
  await expect(page.getByRole("heading", { name: "When should it go out?" })).toBeVisible();
  // The name box shows a suggested name as placeholder only; Create stays disabled
  // until a name is typed (filed in PR 4).
  await page.getByRole("textbox", { name: "Name" }).fill(`Weekly ${AREA} J4`);
  const to = page.getByPlaceholder("Type an email address and press Enter");
  await to.fill(recipient);
  await to.press("Enter");
  const [created] = await Promise.all([
    page.waitForResponse((r) => r.request().method() === "POST" && /\/v1\/(idempotent\/)?schedules$/.test(new URL(r.url()).pathname)),
    page.getByRole("button", { name: "Create Schedule" }).click(),
  ]);
  expect(created.status()).toBe(201);
  const schedule = await created.json();
  expect(schedule).toMatchObject({ city: AREA, report_type: "market_snapshot", cadence: "weekly", active: true });
  expect(new Date(schedule.next_run_at).getTime(), "never due on the first tick").toBeGreaterThan(Date.now());

  // Two minutes from now, in UTC, through the edit API.
  const at = new Date(Date.now() + 120_000);
  const moved = await request.patch(`${apiUrl()}/v1/schedules/${schedule.id}`, {
    headers: auth(token),
    data: { weekly_dow: at.getUTCDay(), send_hour: at.getUTCHours(), send_minute: at.getUTCMinutes(), timezone: "UTC" },
  });
  expect(moved.status()).toBe(200);
  const reread = await request.get(`${apiUrl()}/v1/schedules/${schedule.id}`, { headers: auth(token) });
  const due = new Date((await reread.json()).next_run_at).getTime();
  expect(Math.abs(due - at.getTime())).toBeLessThan(60_000);

  // The ticker admits it, the worker generates it, the email goes out once.
  const [mail] = await inbox(request, { vendor: "sendgrid", to: recipient, count: 1, timeoutMs: 300_000 });
  expect(mail.subject ?? "").toContain(AREA);
  // A second tick must not send it again (TICK_INTERVAL is 5 s in the stack).
  await page.waitForTimeout(20_000);
  expect(await inbox(request, { vendor: "sendgrid", to: recipient, count: 0 })).toHaveLength(1);

  const runs = await request.get(`${apiUrl()}/v1/schedules/${schedule.id}/runs`, { headers: auth(token) });
  expect(runs.status()).toBe(200);
  const body = await runs.json();
  const rows = Array.isArray(body) ? body : body.runs;
  expect(rows, "one schedule run recorded").toHaveLength(1);
  expect(rows[0]).toMatchObject({ schedule_id: schedule.id, status: "completed", error: null });

  // At the limit: one more schedule is refused with the limit message.
  expect((await plan(request, token)).usage.schedules_active).toBe(limit);
  const refused = await request.post(`${apiUrl()}/v1/schedules`, {
    headers: auth(token), failOnStatusCode: false,
    data: { name: "J4 over the limit", report_type: "market_snapshot", city: AREA, lookback_days: 30,
            cadence: "weekly", weekly_dow: 1, send_hour: 9, send_minute: 0, timezone: "UTC",
            recipients: [recipient] },
  });
  expect(refused.status()).toBe(429);
  expect((await refused.json()).detail).toMatchObject({
    error: "schedule_limit_reached", product: "schedules", used: limit, limit });
});
