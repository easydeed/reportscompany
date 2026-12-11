// LR-026: the harness's self-tests (Codex review of #350). These specs FAIL ON
// PURPOSE; scripts/e2e/selftest.py runs them and checks that each one ends the
// way the harness promises. They are never part of a journey run (the main
// config ignores this folder). No app, no stack, no credentials: only the
// browser, for the egress case, which runs inside the namespace in CI.
import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: ".",
  testMatch: "*.selftest.ts",
  outputDir: process.env.E2E_SELFTEST_OUT || "selftest-results",
  retries: 0,
  workers: 1,
  use: {
    headless: true,
    launchOptions: process.env.E2E_CHROMIUM_EXECUTABLE
      ? { executablePath: process.env.E2E_CHROMIUM_EXECUTABLE }
      : {},
  },
});
