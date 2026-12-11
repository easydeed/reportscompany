// LR-026 J3 (regular agent): create a market report, wait for it, download the
// PDF, open the share link signed out (design §6).
//
// Data comes from the SimplyRETS double (scripts/e2e/simplyrets_fixture.py): 10
// closed sales (median $1,025,000), 14 new listings, 3 pending, in whatever area
// was asked for. The PDF is read with poppler, so the checks are on what the
// customer gets, not on a status code.
import type { APIRequestContext, BrowserContext, Page } from "@playwright/test";
import { test, expect } from "./support/test";
import { apiUrl, loginThroughPage, loginToApi } from "./support/identities";
import { inbox, resetInbox } from "./support/inbox";
import { readPdf } from "./support/pdf";

const AREA = "Irvine";

async function marketReportsUsed(request: APIRequestContext, token: string): Promise<number> {
  const res = await request.get(`${apiUrl()}/v1/account/plan-usage`, { headers: { Authorization: `Bearer ${token}` } });
  expect(res.status()).toBe(200);
  return (await res.json()).usage.market_reports_used;
}

/** Downloads from any page of the context: the page that clicked, or a tab it
 *  opened (full Chrome opens one for `target=_blank`; the headless shell does not). */
function downloadsIn(context: BrowserContext): string[] {
  const urls: string[] = [];
  const watch = (p: Page) => p.on("download", (d) => urls.push(d.url()));
  context.pages().forEach(watch);
  context.on("page", watch);
  return urls;
}

test("J3: a market report is generated, its PDF downloads, and its share link opens signed out", async (
  { page, context, newGuardedContext, request }, info) => {
  test.setTimeout(180_000);
  await resetInbox(request);
  const token = await loginToApi(request, "regular");
  const usedBefore = await marketReportsUsed(request, token);

  await loginThroughPage(page, "regular");
  await page.goto("/app/reports/new");
  await page.getByRole("button", { name: /^Market Snapshot/ }).click();
  await page.getByRole("button", { name: "Continue" }).click();
  await page.getByRole("combobox").click();
  await page.getByPlaceholder("Type a city name...").fill(AREA);
  await page.getByRole("option", { name: new RegExp(`^${AREA}`) }).first().click();
  await page.getByRole("button", { name: "Continue" }).click();

  const downloads = downloadsIn(context);
  const [created] = await Promise.all([
    page.waitForResponse((r) => r.request().method() === "POST" && /\/v1\/(idempotent\/)?reports$/.test(new URL(r.url()).pathname)),
    page.getByRole("button", { name: "Generate Report" }).click(),
  ]);
  expect(created.status()).toBe(202);
  const reportId: string = (await created.json()).report_id;
  await expect(page.getByRole("heading", { name: "Your report is ready." })).toBeVisible({ timeout: 120_000 });

  // The report the API recorded, and the worker asked the feed for the chosen area.
  const report = await (await request.get(`${apiUrl()}/v1/reports/${reportId}`,
    { headers: { Authorization: `Bearer ${token}` } })).json();
  expect(report).toMatchObject({ status: "completed", city: AREA, report_type: "market_snapshot" });
  const queries = await inbox(request, { vendor: "simplyrets", count: 0 });
  expect(queries.length).toBeGreaterThan(0);
  for (const q of queries) expect(q.query?.q, "every feed query names the area").toBe(AREA);

  // The button downloads the stored PDF, and the PDF is real.
  await page.getByRole("button", { name: /Download PDF/ }).click();
  await expect.poll(() => downloads, { timeout: 15_000 }).toContain(report.pdf_url);
  const file = await request.get(report.pdf_url);
  expect(file.status()).toBe(200);
  expect(file.headers()["content-type"]).toBe("application/pdf");
  const pdf = readPdf(await file.body(), info.outputPath("report.pdf"));
  expect(pdf.pages).toBeGreaterThan(0);
  expect(pdf.text).toContain(`median sale price in ${AREA}`);
  // Spot checks against the fixture's known totals.
  expect(pdf.text).toMatch(/\b10\s+.*\b14\b/);            // 10 closed sales ... 14 new listings
  expect(pdf.text).toMatch(/Closed sales\s+Days on market/);
  expect(pdf.text).toContain("$1.0M");                    // median $1,025,000
  expect(pdf.text).toContain("10 sold");                  // all single-family

  // Usage counts the report once.
  expect(await marketReportsUsed(request, token)).toBe(usedBefore + 1);

  // The share link from the reports list, opened by someone who is not signed in.
  await page.goto("/app/reports");
  const href = await page.getByRole("link", { name: "Share" }).first().getAttribute("href");
  expect(href).toBe(`/social/${reportId}`);
  // A fresh, signed-out context, behind the same egress guard as every other.
  const visitor = await newGuardedContext();
  const shared = await visitor.newPage();
  const res = await shared.goto(href!);
  expect(res?.status()).toBe(200);
  await expect(shared.locator("body")).toContainText(AREA);
});
