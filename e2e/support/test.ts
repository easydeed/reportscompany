// LR-026 §3.1, second layer: inside the namespace nothing can leave anyway, but a
// browser request to a non-loopback host is aborted here AND recorded, and the
// test fails naming the host. A missing double shows up as a named failure, not
// as a timeout. Journeys import `test` and `expect` from this file.
//
// EVERY browser context a journey uses is guarded by the same code: the fixture's
// own `context`, and any other made through `newGuardedContext` (a signed-out
// visitor, a second user). Specs never call `browser.newContext()` themselves
// (tests/test_e2e_harness_rules.py refuses it; Codex review of #350).
//
// BROWSER_DOUBLES are third-party hosts a page legitimately asks for, answered
// locally instead (like §4.1's intercepted Stripe pages). Each is named here, so a
// new third-party dependency still fails until someone adds it on purpose.
import { test as base, expect, type BrowserContext, type BrowserContextOptions } from "@playwright/test";

const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]", "::1"]);

// A 1x1 transparent PNG.
const PIXEL = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==", "base64");

const BROWSER_DOUBLES: Record<string, { status: number; contentType: string; body: string | Buffer }> = {
  // Report templates (the report-preview iframes, PDFs) load web fonts from Google
  // at render time. The double answers with no @font-face rules, so pages fall back
  // to their CSS font stacks and nothing is fetched from Google.
  "fonts.googleapis.com": { status: 200, contentType: "text/css", body: "/* LR-026: Google Fonts double */\n" },
  "fonts.gstatic.com": { status: 404, contentType: "text/plain", body: "" },
  // The report-type previews in the report and schedule wizards show sample listing
  // photos from Unsplash (api/routes/report_preview.py). The double is a blank pixel.
  "images.unsplash.com": { status: 200, contentType: "image/png", body: PIXEL },
};

/** Route every request of `context` through the guard, recording refusals in `attempts`. */
async function guardContext(context: BrowserContext, attempts: string[]): Promise<void> {
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (["data:", "blob:", "about:"].includes(url.protocol) || LOOPBACK.has(url.hostname)) {
      return route.continue();
    }
    const double = BROWSER_DOUBLES[url.hostname];
    if (double && url.protocol === "https:") {
      return route.fulfill(double);
    }
    // Host first (the assertion message), then what asked for it: enough to find the source.
    let from = "";
    try { from = route.request().frame().url(); } catch { /* no frame (service worker) */ }
    attempts.push(`${url.protocol}//${url.host} (${route.request().resourceType()} ${url.pathname} from ${from})`);
    return route.abort("blockedbyclient");
  });
}

type Fixtures = {
  /** Every refused request from every guarded context of this test. */
  egressAttempts: string[];
  egressGuard: void;
  /** A new browser context with the same guard; closed after the test. */
  newGuardedContext: (options?: BrowserContextOptions) => Promise<BrowserContext>;
};

export const test = base.extend<Fixtures>({
  egressAttempts: async ({}, use) => { await use([]); },
  egressGuard: [
    async ({ context, egressAttempts }, use) => {
      await guardContext(context, egressAttempts);
      await use();
      expect([...new Set(egressAttempts)], "browser requests to non-loopback hosts").toEqual([]);
    },
    { auto: true },
  ],
  newGuardedContext: async ({ browser, egressAttempts }, use) => {
    const made: BrowserContext[] = [];
    await use(async (options) => {
      const context = await browser.newContext(options);
      await guardContext(context, egressAttempts);
      made.push(context);
      return context;
    });
    for (const context of made) await context.close().catch(() => {});
  },
});

/**
 * LR-026 §2.6: an accepted known defect. Call it AFTER the test's own setup
 * (sign-up, login, navigation) has succeeded, with ONLY the defect's assertion
 * inside `check`. A failure before this line, in setup or auth, is therefore an
 * unexpected red result, never absorbed by the waiver (Codex review of #350).
 */
export async function knownDefect(id: string, why: string, check: () => Promise<void>): Promise<void> {
  test.fail(true, `${id}: ${why}`);
  await check();
}

export { expect };
