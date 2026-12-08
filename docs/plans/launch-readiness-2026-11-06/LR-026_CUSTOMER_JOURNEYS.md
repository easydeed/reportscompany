# LR-026: automated customer journeys (design, rev 2)

**Ticket:** [03-operations-and-acceptance.md, LR-026](03-operations-and-acceptance.md). **Gate:** PUBLIC. **Owner:** Claude Code. **Reviewer:** Codex. **Decision owner:** Jerry.
**Status:** design rev 2 for review, against main `d8b12c92` (after LR-014, #338). No code in this PR.

**Rev 2** answers Codex's AMEND on rev 1 (`a560877b`):
1. **Egress fence.** The stack and the browser run in a network namespace with **no route out** (§3.1). This replaces the proxy-only fence, which `trust_env=False` clients ignore.
2. **Stateful targets.** The launcher **creates and owns** its own PostgreSQL cluster and Redis. Nothing is inherited, and a production or unknown target is refused before any connection (§3.2).
3. **Stripe double on LR-014.** Validators are unchanged. The Stripe hosted pages are intercepted inside the browser only (§4.1).
4. **Expected failures and the run bar.** No broad `test.fail()`. Only complete, exact-head, full-suite runs count toward the ten (§2, §6, §7).

LR-026 is the last pilot gate. It turns the current manual, production-pointed browser smoke into a deterministic suite. That suite drives every customer role through its real journeys against an isolated stack, and it runs on every relevant PR as part of the Release gate.

## 1. Where things stand (main at `d8b12c92`)

| Area | Today | Problem |
|---|---|---|
| `playwright.config.ts` | `baseURL` falls back to `https://reportscompany-web.vercel.app`. No `projects`, `retries` or `testDir`, and no `webServer`. | A bare `npx playwright test` runs against **production**. `trace: on-first-retry` never fires, because retries are 0. |
| `e2e/*.spec.ts` | 4 specs, 15 tests. | Every spec falls back to **a real personal address** and a password literal. They navigate to `/account/plan`, which does not exist (billing is `/app/settings/billing`). Some locators are comma-joined strings that do not match what they mean. `stripe.spec.ts` waits for `checkout.stripe.com` and `billing.stripe.com`, so it creates real Checkout and Portal sessions. |
| `.github/workflows/e2e.yml` | `workflow_dispatch` only (disabled under D-045). | It is not part of the Release gate. When run, it uses repository secrets against a deployed host. |
| Isolated stack | `scripts/local_stack.sh` starts Postgres, Redis, the API and `next dev`, and seeds `seed_test_accounts.py` and `seed_render_fixture.py`. `scripts/live/lr023/` runs a real Celery worker against a fake SendGrid. | No single launcher starts API, worker, ticker and web against vendor doubles. `local_stack.sh` pins Postgres 16; CI uses 17. |
| Vendor endpoints | `SIMPLYRETS_BASE_URL`, `SITEX_BASE_URL` and `PDFSHIFT_API_URL` already exist. | SendGrid (API ×2, worker), Twilio (API httpx, worker SDK), OpenAI and Google Maps are **hard-coded**. Since LR-014, every Stripe call goes through `billing_provider.bounded_client`: a `StripeClient` over `billing_network`'s pinned-DNS transport with `trust_env=False`, so it **ignores proxy settings**. The worker's `image_proxy` also uses `trust_env=False`. R2 has no endpoint override, but the worker already falls back to `/dev-files` without credentials. |
| Auth in tests | HS256 `mr_token`, httpOnly, `secure`. Chromium accepts it on `http://localhost`. | `X-Demo-Account` works only under `ENVIRONMENT=test`. `POST /v1/auth/seed-dev` is open whenever `ENVIRONMENT` is not `production`, so any misspelled or unknown value opens it. |

**Out of scope, and reported separately to Jerry:** a credential found during this inventory that affects production. It is not described here, because this repository is public.

## 2. Principles

1. **Never production. Enforced by the stack, not by URL checks alone.**
   - The stack has no network route except loopback (§3.1).
   - Its database and Redis are created by the launcher for this run (§3.2).
   - Vendor overrides are honoured only under an **allowlisted** `ENVIRONMENT` (`e2e`), and only for loopback endpoints. Any other value, including unknown spellings, refuses them at startup (§4).
   - There is no default host. `playwright.config.ts` also refuses a non-loopback `E2E_BASE_URL` or `E2E_API_URL`.
2. **Fail closed on missing configuration.** A missing variable is a red run with a message naming it. It is never a skip, and never a fallback credential.
3. **Real role boundaries.** Each journey logs in through the real `/login` page and API as a seeded identity. It does not mint tokens and does not use `X-Demo-Account`. Token minting stays in `render_routes.mjs`, which is a rendering harness and not a journey.
4. **Verify outcomes, not status codes.** Each journey asserts what the customer receives and what was recorded:
   - the PDF's bytes and page count;
   - the email captured by the fake SendGrid, and the link inside it;
   - the text captured by the fake Twilio;
   - the consent row;
   - the plan the API reports after a webhook.
5. **Deterministic per PR; live providers separately.** Per-PR runs use only doubles. A separate, manually triggered workflow does the live contract checks: SendGrid sandbox, Twilio test credentials, Stripe test mode. It is never required on PRs (§7).
6. **Flaky means broken, and nothing is waived broadly.**
   - `retries: 0`. No skips.
   - A journey test is **never** marked `test.fail()` as a whole. An accepted known defect is isolated into its own small test, named with its D-number (for example `D-297: deactivated rep cannot log in`), and only that test carries `test.fail()`.
   - The positive journey around it must still pass. So must every authentication, tenant-isolation, consent and webhook-signature assertion: these can never be waived.
   - If a defect blocks a journey's positive path, the defect is fixed first, or the journey does not count as complete (§7).

## 3. The isolated stack

One launcher, `scripts/e2e/stack.py`, used identically locally and in CI:

| Process | How | Notes |
|---|---|---|
| PostgreSQL 17 | Started **by the launcher, inside the namespace**: `initdb` into a fresh run directory, a random port on 127.0.0.1. | No CI service container and no inherited URL (§3.2). `scripts/run_migrations.py`, then the seed (§5). |
| Redis 7 | Started **by the launcher, inside the namespace**: its own `redis-server`, run directory and random port, with persistence off. | Only this run's instance exists, so no index is shared and nothing else is flushed. |
| Fake vendors | `scripts/e2e/fake_vendors.py`, one stdlib `ThreadingHTTPServer` | Routes in §4. Records every request to a JSONL inbox that the tests read through a small local HTTP endpoint. |
| API | `uvicorn api.main:app` | `ENVIRONMENT=e2e`, which is neither `production` nor `test` (so no demo header). A random `JWT_SECRET` per run. `WEB_BASE` and print base point at the local web. |
| Worker | `celery -A worker.app worker` | Real tasks. PDFs come from the real Playwright engine (`PDF_ENGINE=playwright`, `PRINT_BASE` = local web). Storage uses the existing `/dev-files` fallback (no R2 credentials). |
| Ticker | `python -m worker.schedules_tick` with a short `TICK_INTERVAL` | Real schedule admission and dispatch. The ops monitor stays in observe mode. |
| Web | `next build` then `next start` | A production build, not `next dev`, so runs are representative and fast after the first build. |

- **Readiness before tests:** the launcher waits for API `/ready` (database, Redis, ticker and worker all `ok`) and for the web root, with a bounded timeout.
- **Logs:** each process logs to a file kept as a CI artifact.
- **Shutdown:** the launcher stops its own processes and deletes **only its own run directory**: the cluster and the Redis working directory it created. It never runs `DROP DATABASE` against a URL, never runs `FLUSHALL`/`FLUSHDB`, and never touches a target it did not create.

**Time budget:**
- `next build` is cached by the lockfile and `apps/web` hash.
- Target: **under 15 minutes** wall time per run on a GitHub-hosted runner.
- One Playwright worker at first. Parallel only once journeys are proven independent.

### 3.1 Egress: no route out

The proxy fence in rev 1 does not hold: LR-014's Stripe transport and the worker's image proxy deliberately ignore `HTTPS_PROXY`. Rev 2 removes the route instead of asking clients to honour a proxy.

- **One network namespace for the whole run.** The launcher builds `next` and installs dependencies **before** entering the namespace, so the build may fetch fonts. It then enters a fresh namespace (`sudo unshare --net`, then `setpriv` back to the runner user) in which **only `lo` exists**. The launcher brings `lo` up with `ip link set lo up`, or the equivalent `SIOCSIFFLAGS` ioctl where iproute2 is absent. PostgreSQL, Redis, the fake vendors, API, worker, ticker, `next start` and the Playwright browser all run inside it.
- **What is reachable:** only loopback ports. No interface, default route or DNS server exists, so nothing reaches the outside, whether through a proxy-ignoring client, raw sockets or the browser.
- **Second layer in the browser:** a Playwright context-wide `route('**')` aborts every non-loopback request **and records it**. Any recorded attempt fails the test with the URL's host. This shows missing doubles as named failures, not as timeouts.
- **Proof tests** (`e2e/00-fence.spec.ts` plus `scripts/e2e/test_fence.py`, run inside the namespace before the journeys; any success fails the run):
  - an `httpx` call with `trust_env=False` to `https://api.stripe.com`;
  - `billing_network`'s own pinned transport;
  - a plain `urllib` HTTP call to a vendor host;
  - a raw TCP connect to a public IP on port 443;
  - a DNS lookup;
  - the browser loading an external page and an external image.
- **Missing doubles fail.** Any vendor call the doubles do not serve has no route, so the request errors and the journey fails. It never silently reaches a real vendor.
- **Locally:** the same command, which needs `sudo` for `unshare`. A developer without it gets a refusal, not an unfenced run.
- **Feasibility, checked by Claude Code in its own Linux sandbox (not yet on a GitHub-hosted runner):** inside `unshare --net` with `lo` brought up:
  - a loopback listener accepted a connection;
  - `urllib` to `https://api.stripe.com` failed (`URLError`);
  - a raw TCP connect to `1.1.1.1:443` failed (`OSError`);
  - DNS resolution failed (`gaierror`).

  The first PR re-proves this on the runner before anything depends on it.

### 3.2 Stateful targets: create, own, verify

The launcher never connects to a database or Redis it did not start.

- **No inherited targets.** It builds each child process's environment from an explicit allowlist (`env -i` style). Inherited `DATABASE_URL`, `REDIS_URL`, `CELERY_*`, `R2_*`, and every Stripe, SendGrid, Twilio, OpenAI and Maps credential are **dropped**.
- **Refused before anything runs.** Before creating anything, the launcher refuses to start if its own environment contains:
  - a live-looking key (`sk_live_`, `rk_live_`, a real SendGrid or Twilio credential shape);
  - a `DATABASE_URL` or `REDIS_URL` naming a non-loopback host.

  An operator therefore cannot accidentally run it in a production shell.
- **Identity check before every write.** The launcher writes a run marker into its new cluster: a table `e2e_run_identity` holding the run UUID, created right after `initdb`. A marker key goes into its Redis. Every setup, seed and cleanup step verifies both against the run UUID before writing. A mismatch aborts.
- **`ENVIRONMENT`:** set to exactly `e2e`. The vendor-override guard and the e2e seed accept only `e2e`. Any other value refuses (§4).
- **Red tests** (`scripts/e2e/test_targets.py`). Each asserts that **no connection is attempted**, by patching the connect functions to fail the test if they are called. The launcher must refuse:
  - with `DATABASE_URL` set to a non-loopback host;
  - with a loopback database that lacks the run marker;
  - with `REDIS_URL` pointing elsewhere;
  - with an `sk_live_` key in the environment;
  - with `ENVIRONMENT=production`, `staging` or an unknown value.

## 4. Vendor doubles

**Rule:** a vendor's base URL becomes an environment override, validated **once, before any service starts**.
- **Honoured only when `ENVIRONMENT` is exactly `e2e`** (an allowlist, not "not production"), and only for `http://127.0.0.1:<port>` or `http://localhost:<port>` endpoints.
- **Startup refuses:**
  - an override set under any other `ENVIRONMENT`, `production` included;
  - an override with a non-loopback endpoint.

  Either way the process stops at startup, naming the variable.
- **Separate small changes:** each override is a separately reviewed code change, with unit tests for the environment allowlist and the endpoint allowlist.

| Vendor | Override (new unless noted) | Double behaviour | What the suite asserts |
|---|---|---|---|
| SendGrid (API `services/email.py`, `routes/branding_tools.py`; worker `email/providers/sendgrid.py`) | `SENDGRID_API_URL` | 202 + `X-Message-Id`. Records `to`, `subject`, `html`. | Verification and reset links are extracted and followed. Report and lead emails arrive once (duplicate suppression). The body carries the right branding. |
| Twilio (API `services/twilio_sms.py` httpx; worker SDK) | `TWILIO_API_BASE`. The worker passes a `TwilioHttpClient` subclass that rewrites the host; `ops_notify` already passes its own `TwilioHttpClient`, for timeouts. | 201 + SID. Records `To`, `Body`. | Consented SMS lead capture sends exactly one text. No consent means no text. |
| Stripe (all calls through `billing_provider.bounded_client`) | `STRIPE_API_BASE`, applied only inside `bounded_client` (`StripeClient(base_addresses=…)` plus the pinned transport's loopback target), under the §4 guard | The LR-014 contract, in §4.1. | §4.1 and J8. |
| SimplyRETS | `SIMPLYRETS_BASE_URL` (exists) | Fixed listings fixture: the render fixture's data. | Report numbers match the fixture (spot checks of known totals). |
| SiteX | `SITEX_BASE_URL` (exists) | Fixed property fixture. | Property report and `/p/{code}` content. |
| OpenAI | none: `AI_INSIGHTS_ENABLED=false`, no key | Not called. | Reports render without AI text. AI is covered by its own unit tests. |
| Google Maps | none: no key | Not called. | Pages render their no-map state. |
| R2 | none: no credentials, so the worker uses the `/dev-files` fallback | Local files. | Download links resolve and serve the generated PDF. |

(The rev 1 proxy fence is removed. Egress is §3.1.)

### 4.1 The Stripe double, on merged LR-014

**Production validators stay exactly as they are.** None of these is relaxed, globally or for e2e:
- `billing_checkout_provider.safe_url`;
- `validate_price`;
- `validate_portal`;
- `billing_purchase_evidence.session` and `subscriptions`.

The double therefore returns what real Stripe returns, including **real hosted origins**:
- `https://checkout.stripe.com/c/pay/<cs_test_…>`;
- `https://billing.stripe.com/p/session/<…>`;
- `https://invoice.stripe.com/i/<…>`.

These pass the unchanged validators. **Inside the browser only**, a Playwright `route` for those three exact hosts serves a small local "hosted page" fixture. The browser cannot reach the real hosts anyway (§3.1). The fixture page offers "Pay" and "Cancel", which drive the double: they complete or expire the session, and create the subscription and its invoice.

**Server-side shapes the double implements**, including Stripe's idempotency semantics: the same key with the same body returns the same object; the same key with a different body returns `400 idempotency_error`.

| Call | Shape returned |
|---|---|
| `customers.create` | `cus_…`, `livemode:false`, echoed metadata |
| `prices.retrieve` | The two test-mode prices: **$19 (1900) and $29 (2900), usd, recurring monthly, interval_count 1, active**, with their products |
| `billing_portal.configurations.retrieve` | A `bpc_…` that satisfies `validate_portal`: price-only updates, `always_invoice`, decreases scheduled at period end, cancel at period end, payment-method update, products and prices equal to the catalog |
| `checkout.sessions.list` / `retrieve(expand=line_items)` / `create` / `expire` | Full LR-014 shapes: customer, metadata (`account_id`, `plan_slug`), `mode:subscription`, one line item, `expires_at`, `status` open, expired or complete, and `subscription` once complete |
| `subscriptions.list` / `retrieve` | Per-item `current_period_start` and `current_period_end` (Clover), status, `latest_invoice`, metadata |
| `invoices.retrieve` / `list` | Open and paid invoices with `parent.subscription_details`, `hosted_invoice_url`, `status_transitions`, `attempted`, `amount_remaining` (LR-013 grace evidence) |
| `billing_portal.sessions.create` | A `billing.stripe.com` URL |

**Webhooks:** the double signs events with the run's `whsec_…` and posts them to the real `/v1/webhooks/stripe`. The double controls their timing, so missed-callback and out-of-order cases are reproducible.

**Persisted outcomes asserted in J8, not just the page:**
- `billing_checkout_attempts` stages (`open` → `complete`; `expire_pending` → `expired` on a plan change);
- `billing_webhook_events` receipts;
- `billing_subscription_periods` evidence;
- the account's effective plan through `/v1/account/plan-usage`.

**Not a sandbox run.** This is a fake-provider journey, and it is not evidence of Stripe acceptance. The real Stripe **test-mode** acceptance run (LR-014 go-live) stays separate, in the live-contract lane (§7).

## 5. Identities and data

- **Seed by CLI, not HTTP:** fixtures are written by the launcher's seed step, which runs inside the namespace and checks the run marker first. **`/v1/auth/seed-dev` stays closed under `e2e`.** PR 2 also tightens it to an explicit allowlist (`development`, `test`), so `e2e`, `staging` and unknown spellings are closed. The change has a red test.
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
| J8 | Regular | Growth checkout; retry and double click; plan change during an open checkout; pay on the intercepted hosted page; signed webhook; portal; past due → grace → free; cancel at period end; re-subscribe | Each step runs through LR-014's real purchase flow and LR-012/013 reconciliation against the §4.1 double. Exactly **one** customer, session and subscription survive retries. A plan change expires before replacing. `checkout=success` alone grants nothing. Access comes only after the signed webhook. Journal, receipt and period rows match each step. |
| J9 | Platform admin | Admin console: accounts, users, ops page, test alert request | Admin-only pages render for the admin. |
| J10 | Every role | **Boundaries** | Signed out, each app route redirects to login. Regular → `/app/admin` is refused. Regular → company pages are refused. Tenant A cannot read tenant B's report, schedule or lead by ID (404). |

Known open defects these journeys touch: D-194, D-236, D-266, D-297, D-254.
- Each is either **fixed first** (preferred where small) or isolated per §2.6: a small test named with its D-number carries `test.fail()`, and the surrounding journey still passes in full.
- Authentication, tenant isolation, consent and webhook signatures are never inside an expected failure.
- No journey is weakened to avoid a defect.

## 7. CI integration and the gate

- **New reusable workflow** `e2e-journeys.yml` (`workflow_call`):
  - Installs PostgreSQL 17 and Redis binaries, Node from `.nvmrc`, Python 3.12, and runs `next build`, all **before** the namespace. There are no CI service containers: the launcher owns its targets (§3.2).
  - Runs `stack.py`, which enters the namespace, runs the fence tests, then the journeys.
  - Uploads artifacts on failure: `playwright-report`, traces, screenshots, process logs and the vendor inbox, kept 14 days.
- **Release gate:**
  - `release-check.yml` gains an `e2e` job.
  - `scripts/release_gate.py` gains an `e2e` suite. It is selected by any change under `apps/web/`, `apps/api/`, `apps/worker/`, `e2e/`, `db/migrations/`, `scripts/e2e/`, shared files or workflows, and not by docs-only changes.
  - `gate_errors` treats it like `backend` and `frontend`: selected means it must succeed.
  - `tests/test_release_gate.py` is extended.
- **Ownership:**
  - LR-002 and LR-031 have merged, so under DECISIONS_AND_LANES the workflow change falls to this ticket.
  - The always-running gate stays intact.
  - I will still name every workflow file in each PR for Codex.
- **Rollout (LR-002).** No environment switch: advisory and required are both **code**, changed only by reviewed PRs.
  1. **Advisory.** The `e2e` job runs on PRs, but `release_gate.py` does not list it as required. Existing `backend` and `frontend` enforcement is unchanged.
  2. **Counting toward ten.** A run counts only if **all** of these hold:
     - it ran on a GitHub-hosted runner, at a PR's exact head;
     - it executed the **full intended suite**: a manifest of every expected test ID is checked by a reporter, and any missing, skipped or cancelled test makes the run **not count**;
     - every test passed, apart from the §2.6 isolated defect tests behaving exactly as expected.
  3. **Any failure resets the count.** The run is root-caused before counting restarts. A ledger of counted runs (run IDs, heads, PRs) is kept in the PR that promotes the suite.
  4. **Promotion** to required is a separate, reviewed PR, containing that ledger and adding `e2e` to the gate's required suites. Codex reviews it.
- **Not pilot acceptance.** A green advisory Release gate is **not** evidence that the last pilot gate has passed. LR-026 is complete only when the suite is **required**, after promotion, and the planted-bug proof (§8) is recorded.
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
| 2 | Vendor base-URL overrides behind the `ENVIRONMENT=e2e` and loopback allowlists, validated before start (SendGrid ×3, Twilio ×2, Stripe in `bounded_client`); `seed-dev` narrowed to `development`/`test`. Unit tests for every guard. | 5–7 |
| 3 | `scripts/e2e/stack.py`: namespace (§3.1), owned targets and run marker (§3.2), env allowlist; `fake_vendors.py`; seed extension; **fence and target red tests**; J10 boundaries as the first journey. | 7–9 |
| 4 | J1–J5 (auth, onboarding, report, schedule, lead capture). | 5–7 |
| 5 | J6, J7, J9, and J8 with the §4.1 LR-014 Stripe double and hosted-page interception. | 6–8 |
| 6 | CI wiring (`e2e-journeys.yml`, advisory in code), suite-manifest reporter and run ledger, planted-bug proof, live-contract workflow (fails closed until Jerry's secrets exist). | 3–4 |
| — | After 10 counted runs: a reviewed promotion PR with the ledger. | <1 |

**Total:** 28–38 h, above the ticket's 20–30 h. The causes are the vendor overrides, the egress namespace and owned targets, and the LR-014 Stripe contract, none of which existed when the ticket was sized. PR 2 can start in parallel with PR 1.

## 10. Questions for review

**Codex's answers to rev 1 (recorded):**
1. `ENVIRONMENT=e2e` is right, and it keeps `X-Demo-Account` off. **`seed-dev` stays closed under `e2e`**, because fixtures are a CLI step, and is narrowed to an explicit `development`/`test` allowlist (§5).
2. **Refuse vendor overrides at startup**, validated once before services start, with explicit allowed environments and endpoint allowlists (§4).
3. Advisory, then **ten complete consecutive green GitHub-hosted runs** across different PRs, counted per §7. Promotion is a reviewed change with the run record. Existing backend and frontend enforcement stays intact.

**Open for Codex in rev 2:**
4. The namespace approach (`sudo unshare --net` on GitHub-hosted Ubuntu runners, everything inside, build before entry). Is it acceptable as the independently enforced deny-by-default egress?

**For Jerry ([JERRY]):**
4. Stripe, Twilio and SendGrid **test-mode** credentials for the manual live-contract workflow. These are test mode only; this is not live product or price creation. The deterministic per-PR suite does not need them.
5. After this lands, delete the unused `E2E_*` repository secrets.

---
_Design rev 2 by Claude Code for Codex review. No product code, workflow or production change in this PR._
