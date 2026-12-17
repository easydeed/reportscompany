// LR-026 §3.1, second layer: inside the namespace nothing can leave anyway, but a
// browser request to a non-loopback host is aborted here AND recorded, and the
// test fails naming the host. A missing double shows up as a named failure, not
// as a timeout. Journeys import `test` and `expect` from this file.
import { test as base, expect } from "@playwright/test";

const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]", "::1"]);

export const test = base.extend<{ egressGuard: void }>({
  egressGuard: [
    async ({ context }, use) => {
      const attempts: string[] = [];
      await context.route("**/*", (route) => {
        const url = new URL(route.request().url());
        if (["data:", "blob:", "about:"].includes(url.protocol) || LOOPBACK.has(url.hostname)) {
          return route.continue();
        }
        attempts.push(`${url.protocol}//${url.host}`);
        return route.abort("blockedbyclient");
      });
      await use();
      expect([...new Set(attempts)], "browser requests to non-loopback hosts").toEqual([]);
    },
    { auto: true },
  ],
});

export { expect };
