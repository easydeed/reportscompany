# Customer journeys (LR-026)

Browser journeys for every customer role, run against the **isolated local stack only**.
Design: `docs/plans/launch-readiness-2026-11-06/LR-026_CUSTOMER_JOURNEYS.md`.

- `playwright.config.ts` has **no default host and no credential fallbacks**. `E2E_BASE_URL`
  and `E2E_API_URL` must both be loopback (`127.0.0.1`, `localhost`, `::1`), or nothing runs
  (`e2e/support/target.ts`, guarded by `tests/test_e2e_targets_are_loopback_only.py`).
- The four previous smoke specs were deleted (LR-026 PR 1). They defaulted to the production
  web host, fell back to a real personal address and a password literal, visited a page that
  no longer exists, and created real Stripe Checkout and Portal sessions. The manual
  `e2e.yml` workflow that ran them is gone with them.
- The stack launcher, vendor doubles and journeys arrive in the following LR-026 PRs.
