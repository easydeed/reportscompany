# LR-014 real Stripe sandbox acceptance â€” 2026-12-08

**Verdict: 14/14 defined rows PASS on the local #341 candidate, not deployed main.**
Do not enable paid checkout until #341 has independent Claude Code PASS, a green
exact-head Release gate, merge and production verification. No migration needed.

## Source and isolation

- Production baseline: `d8b12c928ecad98d8461aad36fd181544384e936` (#338).
- Final API candidate: `3934be148251fb4e44c5cfce364d1f61365f9716` (#341).
  Early scenarios used its first expansion-fix commit `64aff26e`; the later
  cancellation fix was verified against an actual new Stripe update at 3934be14.
- Frontend: unchanged main web source, rebuilt on Node **22.23.5**, served with
  an explicit localhost API URL. The sandbox key was not passed to Next.js.
- Stripe CLI **1.56.1**, checksum verified against its official release.
  Authentication used `--api-key` from the ignored local file; no `stripe login`.
  The key's **sk_test_** prefix was checked before the first call and before
  subsequent CLI operations. Account label verified: **trendyreports-acceptance**.
- API requests pinned to **2025-10-29.clover**. All observed provider objects
  were test-mode; no live key, real card or live payment request was used.
- PostgreSQL **17**, dedicated fresh localhost DB with all 74 migrations.
  Real local API, production-build web, Redis **8.0.5** on dedicated port 6384,
  DB index 14, and a CLI listener forwarding three subscription event types.
  The Redis 8 local version is recorded explicitly; CI remains Redis 7.
- Synthetic users logged in through the real web/API. No production data dump,
  production environment edit or production plan mapping change occurred.

## Two real contract defects found

1. **Portal products need expansion.** The actual configuration GET omitted
   `features.subscription_update.products`, so the strict validator rejected a
   valid configuration and blocked purchases/management. #341 adds the explicit
   expansion, retaining the existing price, mode, origin and policy checks.
2. **Modern cancellation uses cancel_at.** The actual hosted portal set
   `cancel_at` equal to the current item period end while leaving
   `cancel_at_period_end=false`. Main did not persist a Free cutoff. #341 recognizes
   only a validated exact period-end date; unsupported dates fail closed. After
   restart on 3934be14, an actual Stripe update persisted that precise cutoff,
   while the local customer retained Pro access before it elapsed.

Both are in [PR #341](https://github.com/easydeed/reportscompany/pull/341), not
merged as part of this acceptance run. There was no production hot patch.

## Acceptance matrix

| Defined row | Result | Observed evidence |
|---|---|---|
| First Growth purchase | PASS | Real local web login, hosted Checkout, test Visa payment, paid invoice, signed webhook, effective starter, purchase journal complete. |
| Retry before payment | PASS | Two concurrent retries returned the same open session; one attempt/session, effective Free before payment. |
| Accepted response lost | PASS | Separately lost customer-create and session-create replies after real Stripe acceptance. First request 503, retry 200; one real customer/session/attempt in each case. |
| Abandon/change selection | PASS | Growth session confirmed expired before a new Growth Plus session; one open session/nonterminal attempt. |
| Existing subscriber clicks Upgrade | PASS | Existing subscriber received the validated portal, with one ongoing subscription and zero new open Checkout Sessions. |
| Incomplete first payment | PASS | Real incomplete subscription had Free access and returned its bound hosted invoice; paying with a Stripe test PaymentMethod restored starter via webhook. |
| Growth to Growth Plus | PASS | Hosted portal confirmed update; same subscription, immediate paid **USD 10.00** proration invoice, effective pro. |
| Growth Plus to Growth | PASS | Hosted portal scheduled Growth at period end and retained pro. Separate past-anchored real provider clock crossed the phase boundary and yielded starter on the same subscription. |
| Cancel at period end | PASS on fix | Hosted portal accepted period-end cancellation; exact modern cancel_at cutoff persisted after the fix, with pro retained. Separate real-clock terminal case yielded canceled/Free; regression proves elapsed stored cutoff needs no deletion callback. |
| Re-subscribe after cancellation | PASS | Delayed original terminal callback did not complete the new open attempt. Hosted test-card payment completed a new subscription; old canceled, one ongoing, starter restored, stale cutoff cleared. |
| Past-due grace and recovery | PASS | Real failed clocked renewal entered past_due with starter retained. Aging only that local fixture past seven days yielded Free; repeated authoritative observation did not extend grace. Paying the real test invoice restored active/starter. |
| Webhook redelivery/order | PASS | Held an original real created event after durable receipt storage, processed a newer real update first, then re-delivered the unmodified original payload with the local listener signature twice. Older receipt became ignored/superseded, one row, cursor/pro unchanged. |
| Health concurrency | PASS | /health returned 200 in **0.782 s** while the real-provider billing request was still waiting in a controlled response-loss delay. |
| Isolation | PASS | Ten test customers, no live objects or duplicate ongoing subscriptions/open sessions per customer. Sponsored checkout 403 before customer creation; foreign-customer portal query refused without creating a portal. |

The real incomplete-invoice payment was made through Stripe's test API using a
test PaymentMethod, not a claim that the invoice's hosted payment form was driven.
Checkout purchase/re-subscription and portal changes used the actual hosted UI.

## Time and fault methods

- Stripe clocks do not advance PostgreSQL or the API host clock. Lifecycle clocks
  were anchored in the recent past so their invoice/boundary dates were valid
  relative to the app. Seven-day expiry used explicit local synthetic fixture
  aging; the production date logic was not changed or bypassed.
- One intentionally future-anchored failed invoice was refused with
  **past_due_anchor_future**, granting no access. Its quarantined receipt is an
  expected negative-case artifact, not an unexplained customer delivery failure.
- Response-loss injection called the real Stripe transport first, verified the
  returned object's test mode, then discarded the accepted result once for the
  named local fixture. No fake Stripe provider was substituted.
- Original created/deleted deliveries were held after durable receipt storage
  only for the named fixture, then explicitly released. Real event IDs, creation
  timestamps and data were preserved. There was no journal/key reset to force PASS.
- These are a recorded isolated acceptance run, not a newly required CI E2E
  suite. LR-026 owns deterministic per-PR journey automation.

## Final provider and database counts

Provider lists were checked **per known fixture customer**, including clocked
customers; a top-level list alone can omit clocked subscription objects.

| Object/check | Count |
|---|---:|
| Customers | 10 |
| Subscriptions total | 8 |
| Active / past_due / canceled | 5 / 1 / 2 |
| Checkout Sessions total | 6 |
| Complete / open / expired | 2 / 3 / 1 |
| Customers with duplicate ongoing subscriptions | 0 |
| Customers with multiple open Checkout Sessions | 0 |
| Live-mode objects | 0 |
| Processed receipts | 25 |
| Ignored superseded receipts | 1 |
| Expected future-anchor quarantine | 1 |
| Pending/retryable or unexplained quarantined receipts | 0 |
| Purchase journals needing review | 0 |

Open sessions are the deliberately unpaid switch/response-loss fixtures. Provider
objects and the disposable local database are retained for independent review;
they are all synthetic/test-mode. No real refund/cancellation cleanup was needed.

## Verification and artifacts

- Exact-head #341 Release gate: **green on 3934be14**. Backend CI:
  **5,008 passed, 33 skipped, 15 xfailed**. Independent Claude Code review pending.
- Node 22 production frontend build: PASS.
- New acceptance guard/file-format tests: **17 passed**.
- Expansion SDK regression: fails on unmodified main, passes with fix.
- Five cancellation regressions: fail before the second fix, pass after it.
- Full local billing sweep: **195 passed, 1 disposable-DB ConnectionTimeout**.
  The failed unique-constraint case plus all six new regressions reran clean:
  **7 passed**. This is not an all-green full-local-suite claim. Exact-head CI
  and independent review remain the merge authority.
- [Sanitized structured results](../../renders/lr-014-sandbox/results.json).
- [390px actual billing render](../../renders/lr-014-sandbox/billing-390.png).
- [1440px actual billing render](../../renders/lr-014-sandbox/billing-1440.png).
  Both were visually checked. Historical seed display name **Pro** is visible;
  it maps to slug pro / Growth Plus. Production catalog names were not edited.

Cleanup verified: temporary API, web, CLI listener and owned browsers stopped;
the dedicated Redis process on port 6384 shut down without saving. The ignored
`.env.lr014-sandbox` file was deleted and its absence verified, along with private
runtime logs/state containing credentials or hosted-session URLs. Installed
CLI/Redis packages and synthetic provider/database evidence remain available.
The ephemeral sandbox key should be revoked after review of the run.
