# LR-014 isolated Stripe acceptance and remaining go-live steps

Prepared from main `d8b12c928ecad98d8461aad36fd181544384e936` after #338.
This is an execution checklist, not a completed payment acceptance receipt.

## Current evidence

- Production 0073 applied: 74 recorded, zero pending; new tables verified empty.
- Production web/API/worker/ticker/bridge deployed the merge commit successfully.
- Production `/health` and `/ready` returned 200, schema 0073 and healthy dependencies.
- Restricted live GET inventory: zero subscriptions, zero open checkout sessions,
  zero duplicate subscriptions/checkouts, zero unmapped subscriptions. One
  customer-only application-account binding has no live subscription. Key file deleted.
- Current production prices remain starter `price_1TX1onBKYbtiKxfsJqCaP4hJ`
  and pro `price_1TX1p7BKYbtiKxfs1bUSjny6`. Neither is a go-live target below.
- Fresh **local-only** `lr014_acceptance_20261203` database at 127.0.0.1:55475:
  all 74 migrations applied from source, zero provider bindings/checkout attempts.
  No production dump was copied. The ordinary migration seed accounts are local.
- Real Stripe sandbox acceptance completed **2026-12-08: 14/14 on candidate
  `3934be14` (#341)**. Main has two provider-contract defects; this is not a
  claim that deployed main already passes. See [the receipt](LR-014_SANDBOX_RESULTS.md).
- Stripe CLI 1.56.1 and dedicated local Redis 8.0.5 on port 6384 are installed.
  Node 22 production build and actual sandbox-backed billing renders passed.

## Required isolated setup

Jerry selects a dedicated Stripe **sandbox**, separate from live configuration.
In that sandbox only, create Growth USD 19/month and Growth Plus USD 29/month
prices and an explicitly selected portal configuration. Sandbox `price_` and
`bpc_` IDs differ from live IDs; never reuse the live values below.

The portal must allow only the two prices, price changes only (no quantity
changes), `always_invoice` prorations, `decreasing_item_amount` changes at period
end, cancellation at period end and payment-method updates. Production validators
are reused by the preflight, including `livemode=False` on prices/configuration.

Copy `scripts/live/lr014/sandbox.env.example` into an ignored
`.env.lr014-sandbox` file in a repo clone. Fill in sandbox values securely:

| Setting | Sandbox value/source |
|---|---|
| STRIPE_SECRET_KEY | New sandbox test key; never reuse the test key exposed in chat |
| STRIPE_PRICE_GROWTH_MONTH | Sandbox Growth `price_` ID |
| STRIPE_PRICE_GROWTH_PLUS_MONTH | Sandbox Growth Plus `price_` ID |
| STRIPE_PORTAL_CONFIGURATION_ID | Sandbox `bpc_` ID with the policy above |
| STRIPE_WEBHOOK_SECRET | Local sandbox listener's `whsec_`, not production's secret |
| DATABASE_URL | Template's dedicated localhost database only |
| WEB_BASE | `http://127.0.0.1:3014` |
| REDIS_URL | `redis://127.0.0.1:6384/14` |
| ENVIRONMENT | `development` |

A restricted test key needs reads for prices, portal configurations,
subscriptions, invoices and Checkout Sessions; writes for Customers, Checkout
Sessions (create/expire) and portal sessions. Lifecycle simulations also need
sandbox subscription/payment-method/test-clock operations, either through the
sandbox Dashboard or explicitly scoped test permissions. Request only a missing
permission; do not substitute a live key. Jerry can perform Dashboard-only steps.

The read-only preflight accepts both `rk_test_` and `sk_test_`, refuses live keys,
remote/incorrect databases, nonlocal app/Redis targets and unignored credential
files. It does not create customers, charge cards, start servers or run scenarios:

```powershell
python scripts/live/lr014/sandbox_preflight.py --env-file C:/Users/gerar/Desktop/reportscompany/.env.lr014-sandbox
```

Before that check, set the two price mappings **only in the dedicated local
database**, using the sandbox IDs just supplied. The production catalog is not
part of sandbox setup. A missing ID is a setup blocker, not a reason to guess.

Make local Redis available first; the preflight uses a bounded, no-retry PING.
Start the API on 127.0.0.1:8014 and web on 127.0.0.1:3014 only after preflight.
Launch them with explicit local settings; never source worker/.env, API .env,
existing web .env files or inherited production secrets. Use a fresh local JWT
secret; `NEXT_PUBLIC_API_BASE=http://127.0.0.1:8014` and local-only CORS origins.
Clear email, SMS, MLS, R2 and ops-alert credentials; do not start Celery/ticker.
Redis must be local database 14. Do not flush any other Redis database.

Use the official Stripe CLI with `--api-key` supplied securely from the ignored
file; do not use `stripe login`. Confirm the sandbox identity/mode before writes.
The driver loads `$sandboxKey` without printing it; forward only these events:

```text
stripe listen --api-key "$sandboxKey" --events customer.subscription.created,customer.subscription.updated,customer.subscription.deleted --forward-to http://127.0.0.1:8014/v1/webhooks/stripe
```

Do not use `--live`. Store the listener signing secret in the ignored sandbox
file without printing it in transcripts. Restart the local API after setting it.
Create disposable REGULAR/free users through local registration; if local email
verification is needed, verify only those fixture users in the local database.
Never use real customer identities. Record the fixture account IDs privately.

## Scenarios and required evidence

Use Stripe test cards/payment methods only. For interactive success use 4242
4242 4242 4242, a future expiry and test CVC. In API simulations use Stripe test
PaymentMethod tokens rather than raw card numbers. No real card or live key.

| Scenario | Required result/evidence | Status |
|---|---|---|
| First Growth purchase | One customer, one session, one subscription. Redirect alone grants nothing; signed webhook/reconciliation sets starter and effective starter. | PASS on #341 candidate |
| Retry before payment | Repeated clicks and concurrent requests reuse the same open session; one nonterminal journal row and one ongoing subscription at most. | PASS on #341 candidate |
| Accepted response lost | Local-only response-drop proxy withholds one successful customer/session reply; retry uses the frozen operation/key and recovers that exact identity. Record identities privately and count invariants; fake-provider tests are not this proof. | PASS on #341 candidate |
| Abandon/change selection | Open Growth session is confirmed expired before a new Plus session; no replacement on unknown expiry. | PASS on #341 candidate |
| Existing subscriber clicks Upgrade | Opens the configured portal; creates neither a second Checkout Session nor a second subscription. | PASS on #341 candidate |
| Incomplete first payment | Sandbox subscription requiring payment is bound to the local fixture; access is Free. Recover via its validated hosted invoice; no second subscription. | PASS on #341 candidate |
| Growth to Plus | Portal uses the same subscription, invoices proration immediately; successful authoritative state yields pro/effective pro. | PASS on #341 candidate |
| Plus to Growth | Portal schedules decrease; pro remains through the actual period boundary, then starter. Record provider period evidence and DB effective plan. | PASS on #341 candidate |
| Cancel at period end | Access remains through the period, then Free; journal completed only for its linked subscription. | PASS on #341 candidate |
| Re-subscribe after cancellation | New purchase is allowed only after the terminal linked subscription; old terminal callbacks cannot complete the new attempt. | PASS on #341 candidate |
| Past-due recovery | Failed sandbox renewal anchors grace once; recovery restores paid access. Existing grace is never extended by duplicate events. | PASS on #341 candidate |
| Webhook redelivery/order | Deliver duplicate and older signed sandbox subscription events; one durable receipt per event/mode and no entitlement regression. | PASS on #341 candidate |
| Health concurrency | Concurrent local /health calls return while the sandbox provider call waits; record latency and HTTP statuses. | PASS on #341 candidate |
| Isolation | Every provider object/event is test-mode, every account/operation stays in local DB; sponsored account still cannot checkout. | PASS on #341 candidate |

Use Stripe test clocks for provider period boundaries where supported. A Stripe
clock does **not** change PostgreSQL `now()`: pair a clocked provider proof with
the existing local DB boundary regression tests; do not claim a clock advance
alone proves the app's wall-clock boundary. Record any remaining timing gap.

Capture commit, sandbox identity/mode, scenario result, provider object counts,
sanitized HTTP outcomes, receipt/cursor/journal state, stored/effective plans,
and screenshots of hosted test-mode pages. Do not commit cookies, hosted-session
URLs, keys, webhook signatures, payment details or raw webhook bodies.

Stop on any live-mode object, production host, wrong database, unexpected email
or SMS attempt, second ongoing subscription, unresolved/quarantined receipt,
wrong effective plan or incomplete provider inventory. Preserve evidence; never
reset a journal/key or auto-cancel/refund to make a scenario pass.

## Remaining production go-live steps (not authorized by this document)

1. Finish all acceptance rows and obtain independent Claude Code review of the
   evidence. Resolve failures before enabling paid checkout.
2. Jerry checks live Stripe Growth/Plus prices are active USD 19/29 monthly and
   selects/configures the exact live portal policy above. Record its `bpc_` ID.
3. Check the existing **live** webhook at
   `https://reportscompany.onrender.com/v1/webhooks/stripe`, API version
   `2025-10-29.clover`, enabled for the three subscription events above. Confirm
   its signing secret privately matches Render. Do not use a sandbox listener
   secret. Any failed delivery is investigated before enabling checkout.
4. Codex repeats read-only production impact/Stripe inventories immediately
   before the catalog switch. The previous zero-subscriber count is not assumed
   permanent. Stop for new subscribers, open sessions, unknown outcomes or
   unmapped legacy prices; aliases require separately reviewed authorization.
5. Jerry separately authorizes the production catalog write. Change only
   `plans.stripe_price_id` for these exact rows, transactionally, with current
   values checked first. This is **not** migration 0073 and is not approved here:

   | plan_slug | Approved live target |
   |---|---|
   | starter | price_1UddpFBa27XowvTp6siwCZ3Q |
   | pro | price_1UddpaBa27XowvTpqu8acKJP |

6. Jerry sets these values on Render **reportscompany-api**, after code and
   catalog are ready. New purchases refuse mismatched/missing configuration:

   | Variable | Value |
   |---|---|
   | STRIPE_PRICE_GROWTH_MONTH | price_1UddpFBa27XowvTp6siwCZ3Q |
   | STRIPE_PRICE_GROWTH_PLUS_MONTH | price_1UddpaBa27XowvTpqu8acKJP |
   | STRIPE_PORTAL_CONFIGURATION_ID | Validated **live** bpc_ ID from step 2 |
   | STRIPE_SECRET_KEY | Existing appropriate live key; keep private |
   | STRIPE_WEBHOOK_SECRET | Existing live endpoint's whsec_; keep private |
   | WEB_BASE | https://trendyreports.io |

   Retire `STRIPE_PRICE_PRO_MONTH` and `STRIPE_PRICE_TEAM_MONTH` after confirming
   the new API deployment/configuration. The code reads neither old name.
   No new Stripe settings are required on Vercel, worker, ticker or bridge.
   Legacy Vercel product-ID variables have no code readers; remove only the
   exact names inventoried/reviewed with Jerry, not all similarly named values.
7. Wait for the Render API deployment caused by Jerry's settings change. Repeat
   health/readiness, read-only price/portal validation, current catalog equality,
   and subscription/session inventory. Confirm the sponsored gate remains on.
   Do not perform a real-card checkout as a deployment smoke test.
8. Record sign-off and the go-live time before outreach starts. Keep monitoring
   enabled. On unknown purchase outcomes, preserve the journal and recover the
   same operation; beyond its key window hold for review. Never roll back to
   legacy checkout writers after new purchase journals exist.

After the isolated run, stop local servers/listener, delete the ignored sandbox
credential file, and remove only this run's sandbox fixtures/disposable DB after
evidence review. Never delete or flush shared/live resources as cleanup.

## Stripe references

- https://docs.stripe.com/testing
- https://docs.stripe.com/billing/testing
- https://docs.stripe.com/customer-management/configure-portal
