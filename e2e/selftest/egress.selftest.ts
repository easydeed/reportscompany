// Expected outcomes are checked by scripts/e2e/selftest.py, not by Playwright.
import { test } from "../support/test";

test("an unexpected host from a signed-out visitor context fails the test", async ({ newGuardedContext }) => {
  const visitor = await newGuardedContext();
  const page = await visitor.newPage();
  await page.goto("https://lr026-unexpected-host.invalid/asset.js").catch(() => {});
});
