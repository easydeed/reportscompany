// Expected outcomes are checked by scripts/e2e/selftest.py, not by Playwright.
import { test, expect, knownDefect } from "../support/test";

test("setup that fails before the known-defect marker is an unexpected failure", async () => {
  // Stands in for a sign-up, login or fixture failure in a D-number test.
  throw new Error("injected signup failure (selftest)");
  // eslint-disable-next-line no-unreachable
  await knownDefect("D-000", "selftest", async () => { expect(true).toBe(false); });
});

test("only the known defect's own assertion is waived", async () => {
  expect(1 + 1).toBe(2); // setup that succeeded
  await knownDefect("D-000", "selftest", async () => {
    expect("the defect", "the known defect's assertion").toBe("fixed");
  });
});
