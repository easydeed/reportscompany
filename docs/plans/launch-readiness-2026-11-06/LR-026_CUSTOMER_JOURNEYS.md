# LR-026: automated customer journeys (design, rev 1)

**Ticket:** [03-operations-and-acceptance.md, LR-026](03-operations-and-acceptance.md). **Gate:** PUBLIC. **Owner:** Claude Code. **Reviewer:** Codex. **Decision owner:** Jerry.
**Status:** design for review. No code in this PR.

LR-026 is the last pilot gate. It turns the current manual, production-pointed browser smoke into a deterministic suite. That suite drives every customer role through its real journeys against an isolated stack, and it runs on every relevant PR as part of the Release gate.

## 1. Where things stand (main at `e2209319`)

| Area | Today | Problem |
|---|---|---|
| `playwright.config.ts` | `baseURL` falls back to `https://reportscompany-web.vercel.app`. No `projects`, `retries` or `testDir`, and no `webServer`. | A bare `npx playwright test` runs against **production**. `trace: on-first-retry` never fires, because retries are 0. |
| `e2e/*.spec.ts` | 4 specs, 15 tests. | Every spec falls back to **a real personal address** and a password literal. They navigate to `/account/plan`, which does not exist (billing is `/app/settings/billing`). Some locators are comma-joined strings that do not match what they mean. `stripe.spec.ts` waits for `checkout.stripe.com` and `billing.stripe.com`, so it creates real Checkout and Portal sessions. |
| `.github/workflows/e2e.yml` | `workflow_dispatch` only (disabled under D-045). | It is not part of the Release gate. When run, it uses repository secrets against a deployed host. |
| Isolated stack | `scripts/local_stack.sh` starts Postgres, Redis, the API and `next dev`, and seeds `seed_test_accounts.py` and `seed_render_fixture.py`. `scripts/live/lr023/` runs a real Celery worker against a fake SendGrid. | No single launcher starts API, worker, ticker and web against vendor doubles. `local_stack.sh` pins Postgres 16; CI uses 17. |
| Vendor endpoints | `SIMPLYRETS_BASE_URL`, `SITEX_BASE_URL` and `PDFSHIFT_API_URL` already exist. | SendGrid (API ×2, worker), Twilio (API httpx, worker SDK), Stripe (`stripe.checkout`, `StripeClient` through `billing_network`), OpenAI and Google Maps are **hard-coded**. R2 has no endpoint override, but the worker already falls back to `/dev-files` without credentials. |
| Auth in tests | HS256 `mr_token`, httpOnly, `secure`. Chromium accepts it on `http://localhost`. | `X-Demo-Account` works only under `ENVIRONMENT=test`. `POST /v1/auth/seed-dev` is open whenever `ENVIRONMENT` is not `production`. |

**Out of scope, and reported separately to Jerry:** a credential found during this inventory that affects production. It is not described here, because this repository is public.

## 2. Principles

1. **Never production.** There is no default host. The suite refuses to start unless `E2E_BASE_URL` and `E2E_API_URL` resolve to loopback (`127.0.0.1`, `localhost`) or to a host on an explicit allowlist of non-production names. Nothing is allowlisted in rev 1. The API and worker refuse to start with any vendor override set while `ENVIRONMENT=production` (§4).
2. **Fail closed on missing configuration.** A missing variable is a red run with a message naming it. It is never a skip, and never a fallback credential.
3. **Real role boundaries.** Each journey logs in through the real `/login` page and API as a seeded identity. It does not mint tokens and does not use `X-Demo-Account`. Token minting stays in `render_routes.mjs`, which is a rendering harness and not a journey.
4. **Verify outcomes, not status codes.** Each journey asserts what the customer receives and what was recorded:
   - the PDF's bytes and page count;
   - the email captured by the fake SendGrid, and the link inside it;
   - the text captured by the fake Twilio;
   - the consent row;
   - the plan the API reports after a webhook.
5. **Deterministic per PR; live providers separately.** Per-PR runs use only doubles. A separate, manually triggered workflow does the live contract checks: SendGrid sandbox, Twilio test credentials, Stripe test mode. It is never required on PRs (§7).
6. **Flaky means broken.** `retries: 0`. No blanket skips. A journey blocked by an open defect is marked `test.fail()` with the D-number, so it turns red when the defect is fixed and must then be flipped. Each such mark is listed in the PR that adds it.

## 3. The isolated stack

One launcher, `scripts/e2e/stack.py`, used identically locally and in CI:

| Process | How | Notes |
|---|---|---|
| PostgreSQL 17 | CI service container; local `pg_ctl` | Fresh database each run. `scripts/run_migrations.py`, then the seed (§5). |
| Redis 7 | CI service container; local `redis-server` | A dedicated DB index, flushed at start. This avoids the rate-limit carry-over noted in `local_stack.sh`. |
| Fake vendors | `scripts/e2e/fake_vendors.py`, one stdlib `ThreadingHTTPServer` | Routes in §4. Records every request to a JSONL inbox that the tests read through a small local HTTP endpoint. |
| API | `uvicorn api.main:app` | `ENVIRONMENT=e2e`, which is neither `production` nor `test` (so no demo header). A random `JWT_SECRET` per run. `WEB_BASE` and print base point at the local web. |
| Worker | `celery -A worker.app worker` | Real tasks. PDFs come from the real Playwright engine (`PDF_ENGINE=playwright`, `PRINT_BASE` = local web). Storage uses the existing `/dev-files` fallback (no R2 credentials). |
| Ticker | `python -m worker.schedules_tick` with a short `TICK_INTERVAL` | Real schedule admission and dispatch. The ops monitor stays in observe mode. |
| Web | `next build` then `next start` | A production build, not `next dev`, so runs are representative and fast after the first build. |

- **Readiness before tests:** the launcher waits for API `/ready` (database, Redis, ticker and worker all `ok`) and for the web root, with a bounded timeout.
- **Logs:** each process logs to a file kept as a CI artifact.
- **Shutdown:** the launcher tears everything down on exit, including after a failure.

**Time budget:**
- `next build` is cached by the lockfile and `apps/web` hash.
- Target: **under 15 minutes** wall time per run on a GitHub-hosted runner.
- One Playwright worker at first. Parallel only once journeys are proven independent.

## 4. Vendor doubles

**Rule:** a vendor's base URL becomes an environment override, honoured only when `ENVIRONMENT` is not `production`.
- An override set under `production` stops the process at startup, with the variable named.
- Each override is a small, separately reviewed code change, with a unit test that the production guard holds.

| Vendor | Override (new unless noted) | Double behaviour | What the suite asserts |
|---|---|---|---|
| SendGrid (API `services/email.py`, `routes/branding_tools.py`; worker `email/providers/sendgrid.py`) | `SENDGRID_API_URL` | 202 + `X-Message-Id`. Records `to`, `subject`, `html`. | Verification and reset links are extracted and followed. Report and lead emails arrive once (duplicate suppression). The body carries the right branding. |
| Twilio (API `services/twilio_sms.py` httpx; worker SDK) | `TWILIO_API_BASE`. The worker passes a `TwilioHttpClient` subclass that rewrites the host; `ops_notify` already passes its own `TwilioHttpClient`, for timeouts. | 201 + SID. Records `To`, `Body`. | Consented SMS lead capture sends exactly one text. No consent means no text. |
| Stripe (`stripe.checkout`/`billing_portal` globals; `StripeClient` in `billing_provider`) | `STRIPE_API_BASE`, mapped to `stripe.api_base` and `StripeClient(base_addresses=…)` | Checkout and Portal sessions return a URL on the fake host. Customers and subscriptions are listed from the double's state, which the test sets. | Upgrade reaches the fake Checkout URL. The test then posts a **signed** `customer.subscription.updated` event, using the run's `STRIPE_WEBHOOK_SECRET`, to the real `/v1/webhooks/stripe`. Reconciliation reads the double's subscription. The billing page shows the new plan. Past due, cancel and the LR-013 states follow the same path. |
| SimplyRETS | `SIMPLYRETS_BASE_URL` (exists) | Fixed listings fixture: the render fixture's data. | Report numbers match the fixture (spot checks of known totals). |
| SiteX | `SITEX_BASE_URL` (exists) | Fixed property fixture. | Property report and `/p/{code}` content. |
| OpenAI | none: `AI_INSIGHTS_ENABLED=false`, no key | Not called. | Reports render without AI text. AI is covered by its own unit tests. |
| Google Maps | none: no key | Not called. | Pages render their no-map state. |
| R2 | none: no credentials, so the worker uses the `/dev-files` fallback | Local files. | Download links resolve and serve the generated PDF. |

**Network fence:** in CI the job sets `HTTPS_PROXY` to a closed port, and the API and worker get `NO_PROXY=127.0.0.1,localhost`. Any call to a real vendor that a double missed fails loudly instead of reaching the internet.

## 5. Identities and data

- **Seed:** `scripts/seed_test_accounts.py` is extended. It keeps its fixed UUIDs and `@test-tenant.example.com` addresses, and the second tenant stays for isolation checks. It adds:
  - a **platform admin**, with its own address and a password generated per run;
  - a Stripe-bound regular account in the double;
  - consent and lead fixtures.
- **Passwords:** generated at stack start and written to an untracked file the tests read. The seed sets them, so **no password literal is in the repository.**
- **The legacy platform-admin row** (created by an old migration) is **disabled by the e2e seed** in the test database. The suite never uses it.
- **Journey data:** journeys that create data (signup, reports, schedules) use per-run unique addresses (`e2e+<run>-<n>@test-tenant.example.com`). Re-running in the same database does not collide.
- **PII:** all names, addresses and numbers are synthetic. Twilio numbers use the reserved `+1555…` range. Traces, screenshots and logs can therefore be uploaded as artifacts without exposing real people.

## 6. Journeys (acceptance matrix)

Each row is one spec file with one or more tests. The "Proves" column is the assertion that must hold. Negative cases are part of the row, not optional.

| # | Role | Journey | Proves |
|---|---|---|---|
| J1 | Visitor → regular | Sign up, verify email, log in, log out, forgot and reset password | The verification email arrives at the double. Its link verifies. Login is refused before verification (if that is the policy) and allowed after. A reset link changes the password, and the **old session is invalidated** (password-version claim). |
| J2 | Regular | Onboarding / get-started | The steps complete and persist across reload. Dismiss hides the checklist. |
| J3 | Regular | Create a market report, wait for completion, download the PDF, open the share link | The PDF is real: `%PDF` header, page count > 0, and it contains the fixture's area name. The `/r/{id}` public page renders signed out. Monthly usage increments once. |
| J4 | Regular | Create a schedule, ticker admits it, report generated, email sent | Exactly one email to the recipient at the double. A schedule run is recorded. At the plan limit, creating one more schedule is refused with the limit message (429). |
| J5 | Visitor | Public property page `/p/{code}`: lead capture by **SMS** and by **email**, with consent | Consent is required: submission without it is refused. With it, there is one lead row with the consent text, and one text (SMS) or one email (email) at the double. With SMS credits at 0, no text is sent and the lead is still recorded. |
| J6 | Company (title company) | Invite a rep, rep accepts, rep appears in seats, deactivate or reassign | The invite email arrives and its `/welcome` link works. The seat count changes. A deactivated rep can no longer log in (D-297 is marked if still open). |
| J7 | Rep / affiliate | Invite a sponsored agent, agent accepts, agent creates a report under sponsorship; unsponsor | The sponsored agent's branding comes from the sponsor. After unsponsor, the agent's plan is free (LR-012 guard). |
| J8 | Regular (Stripe-bound) | Upgrade, signed webhook, plan shown; then past due → grace → free; cancel at period end | Each transition matches LR-012/LR-013, through the real webhook route and reconciliation, against the double. |
| J9 | Platform admin | Admin console: accounts, users, ops page, test alert request | Admin-only pages render for the admin. |
| J10 | Every role | **Boundaries** | Signed out, each app route redirects to login. Regular → `/app/admin` is refused. Regular → company pages are refused. Tenant A cannot read tenant B's report, schedule or lead by ID (404). |

Known open defects these journeys touch: D-194, D-236, D-266, D-297, D-254.
- Each is either **fixed first** (preferred where small) or carried as `test.fail()` with its D-number.
- No journey is weakened to avoid a defect.

## 7. CI integration and the gate

- **New reusable workflow** `e2e-journeys.yml` (`workflow_call`):
  - services `postgres:17` and `redis:7`, Node from `.nvmrc`, Python 3.12;
  - starts `stack.py`, runs Playwright, and uploads artifacts on failure: `playwright-report`, traces, screenshots, process logs and the vendor inbox, kept 14 days.
- **Release gate:**
  - `release-check.yml` gains an `e2e` job.
  - `scripts/release_gate.py` gains an `e2e` suite. It is selected by any change under `apps/web/`, `apps/api/`, `apps/worker/`, `e2e/`, `db/migrations/`, `scripts/e2e/`, shared files or workflows, and not by docs-only changes.
  - `gate_errors` treats it like `backend` and `frontend`: selected means it must succeed.
  - `tests/test_release_gate.py` is extended.
- **Ownership:**
  - LR-002 and LR-031 have merged, so under DECISIONS_AND_LANES the workflow change falls to this ticket.
  - The always-running gate stays intact.
  - I will still name every workflow file in each PR for Codex.
- **Rollout (LR-002):**
  1. The `e2e` job runs on PRs but is **not counted** by the gate (a `RELEASE_E2E_ADVISORY=1` switch in `release_gate.py`).
  2. After **10 consecutive green runs** on GitHub-hosted runners across different PRs, with any failures root-caused, the switch is removed and the suite becomes required.
  3. Jerry and Codex see the run record first.
- **The old `e2e.yml`** is deleted with the old specs. Its secrets (`E2E_*`) are no longer used, and Jerry can delete them from the repository settings.
- **Live contract workflow** `e2e-live-contracts.yml`:
  - `workflow_dispatch` only, never required.
  - SendGrid sandbox mode, Twilio test credentials and magic numbers, Stripe **test mode** keys.
  - It checks that the doubles still match the real request and response shapes.
  - It needs test-mode secrets that only Jerry can create **[JERRY]**. Until they exist, it fails closed with the missing names.

## 8. Proving the gate catches breakage

The same discipline as the backend planted-bug suites. `scripts/regressions/e2e_journeys.json` plants route and refusal breaks and runs `apply_regressions.py` against the journeys:
- the admin route allows a regular user;
- consent is no longer required;
- verification is skipped;
- the webhook signature is not checked;
- the schedule limit is not enforced;
- a cross-tenant report read returns 200.

Each must turn its journey red, and each restore is verified. Running it is part of this ticket's evidence, not per-PR CI, because of its cost.

## 9. Delivery: PRs in order

| PR | Content | Hours |
|---|---|---|
| 1 | **Safety first:** delete the four stale specs and `e2e.yml`; `playwright.config.ts` with no default host, a loopback guard, `retries: 0`, `trace: retain-on-failure`, screenshots on failure; a config-guard test (red on main). | 2–3 |
| 2 | Vendor base-URL overrides with production guards (SendGrid ×3, Twilio ×2, Stripe ×2), each with a unit test. | 4–6 |
| 3 | `scripts/e2e/stack.py`, `fake_vendors.py`, seed extension, network fence; J10 boundaries as the first journey. | 5–7 |
| 4 | J1–J5 (auth, onboarding, report, schedule, lead capture). | 5–7 |
| 5 | J6–J9 (seats, sponsorship, billing, admin). | 4–6 |
| 6 | CI wiring (`e2e-journeys.yml`, Release gate in advisory mode), planted-bug proof, live-contract workflow (fails closed until Jerry's secrets exist). | 2–4 |
| — | After 10 green runs: make it required (one-line gate change, Codex review). | <1 |

**Total:** 22–34 h. That is at the top of the ticket's 20–30 h because of the vendor overrides, which no ticket has built yet. PR 2 can start in parallel with PR 1.

## 10. Questions for review

**For Codex:**
1. `ENVIRONMENT=e2e` as a distinct value: it keeps `X-Demo-Account` off and `seed-dev` on. Is that right, or should `seed-dev` also be closed outside `test`?
2. The vendor production guard: refuse to start, rather than ignore the override, under `production`. Agreed?
3. Release gate advisory switch, then required after 10 green runs. Is that acceptable under LR-002, or do you want a different bar?

**For Jerry ([JERRY]):**
4. Stripe, Twilio and SendGrid **test-mode** credentials for the manual live-contract workflow. These are test mode only; this is not live product or price creation. The deterministic per-PR suite does not need them.
5. After this lands, delete the unused `E2E_*` repository secrets.

---
_Design by Claude Code for Codex review. No product code, workflow or production change in this PR._
