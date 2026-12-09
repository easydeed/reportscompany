// LR-026 §3.1, second layer: inside the namespace nothing can leave anyway, but a
// browser request to a non-loopback host is aborted here AND recorded, and the
// test fails naming the host. A missing double shows up as a named failure, not
// as a timeout. Journeys import `test` and `expect` from this file.
//
// BROWSER_DOUBLES are third-party hosts a page legitimately asks for, answered
// locally instead (like §4.1's intercepted Stripe pages). Each is named here, so a
// new third-party dependency still fails until someone adds it on purpose.
import { test as base, expect } from "@playwright/test";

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

export const test = base.extend<{ egressGuard: void }>({
  egressGuard: [
    async ({ context }, use) => {
      const attempts: string[] = [];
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
      await use();
      expect([...new Set(attempts)], "browser requests to non-loopback hosts").toEqual([]);
    },
    { auto: true },
  ],
});

export { expect };
