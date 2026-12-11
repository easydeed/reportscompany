import { defineConfig } from "@playwright/test";
import { loopbackUrl } from "./e2e/support/target";

// LR-026: fail closed. No default host, no credential fallbacks; both the web and
// the API must be on loopback, or nothing is collected. See e2e/support/target.ts.
const baseURL = loopbackUrl("E2E_BASE_URL", process.env.E2E_BASE_URL);
loopbackUrl("E2E_API_URL", process.env.E2E_API_URL);

// Under the stack (scripts/e2e/stack.py), results go beside the run's kept logs, so
// they are uploaded with them and written by the unprivileged stack user.
const out = process.env.E2E_LOGS;

export default defineConfig({
  testDir: "./e2e",
  // The harness's own self-tests fail on purpose; they run only through
  // scripts/e2e/selftest.py with e2e/selftest/playwright.config.ts.
  testIgnore: ["selftest/**"],
  outputDir: out ? `${out}/test-results` : "test-results",
  // Flaky means broken (LR-026 §2.6): no retries, no blanket skips.
  retries: 0,
  forbidOnly: !!process.env.CI,
  workers: 1,
  use: {
    baseURL,
    headless: true,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    // Optional: a preinstalled Chromium on machines whose browser cache does not
    // match this Playwright. CI installs the matching browser and leaves it unset.
    launchOptions: process.env.E2E_CHROMIUM_EXECUTABLE
      ? { executablePath: process.env.E2E_CHROMIUM_EXECUTABLE }
      : {},
  },
  reporter: [["list"], ["html", { outputFolder: out ? `${out}/playwright-report` : "playwright-report", open: "never" }]],
});
