import { defineConfig } from "@playwright/test";
import { loopbackUrl } from "./e2e/support/target";

// LR-026: fail closed. No default host, no credential fallbacks; both the web and
// the API must be on loopback, or nothing is collected. See e2e/support/target.ts.
const baseURL = loopbackUrl("E2E_BASE_URL", process.env.E2E_BASE_URL);
loopbackUrl("E2E_API_URL", process.env.E2E_API_URL);

export default defineConfig({
  testDir: "./e2e",
  // Flaky means broken (LR-026 §2.6): no retries, no blanket skips.
  retries: 0,
  forbidOnly: !!process.env.CI,
  workers: 1,
  use: {
    baseURL,
    headless: true,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  reporter: [["list"], ["html", { outputFolder: "playwright-report", open: "never" }]],
});
