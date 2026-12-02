# LR-014: single-subscription checkout

Status: design for Claude Code review; runtime implementation follows design PASS.
Base: main `e2209319` after #337. Migration 0073 is planned, not written or applied.
One ticket/branch/PR; no production price mappings, environment changes or live payments.

## Contract and current gaps

One recurring subscription per customer. Existing subscribers use the portal;
upgrades apply now with proration, downgrades at period end. Refunds and any
historical cancellation/repair remain separately authorized operator actions.
The sponsored-account checkout gate stays in place until billing acceptance.

Source inspected on this base:

- `routes/billing.py:create_checkout_session` holds the LR-012 account lock for
  customer creation, then commits before an unbounded legacy Session.create.
  It neither reads current subscriptions nor reuses an open Checkout Session.
- `services/billing_provider.py` already provides bounded async transport,
  cancellable DNS, mode checks and customer idempotency. Reuse it, do not copy it.
- `services/billing_reconcile.py` compares payment-aware access correctly after
  LR-013, but a lower current-price snapshot is still deferred to period end.
  A portal-scheduled downgrade must not be delayed another period when it becomes effective.
- `config/billing.py` requires retired Team/legacy Pro env names even though
  checkout and webhook price resolution use the database catalog.
- The billing page sends both purchase and paid Change Plan clicks to checkout.

## Durable purchase journal (planned 0073)

Add `billing_checkout_attempts`, with account FK, immutable attempt UUID and
livemode, requested plan/price, frozen allowlisted request parameters, current
stage and first-operation timestamp, customer/session references, URL and expiry,
and safe outcome/review reason. Retain terminal history; permit only one
nonterminal purchase attempt per account through a unique constraint.

Stages: customer_pending -> session_pending -> open -> complete/expired.
An explicit plan change may use expire_pending before a replacement attempt.
An unresolved or inconsistent result becomes needs_review, never a new purchase.
Store no card information or arbitrary Stripe payload. Freeze only parameters
needed to repeat the same request; never log email, URLs, raw errors or payloads.
RLS and authenticated account-derived lookup protect the journal.

Also retain validated subscription-period evidence for portal plan changes:
customer/subscription binding, current price and period start/end. It must be
durable before returning a plan-enabled portal link. It does not itself change
the account's plan. Retain the reference needed to validate scheduled phases.

The migration is additive, with no production backfill or plan update. The code
and both REQUIRED_MIGRATION guards move together. Final columns/indexes and
the customer-impact query are reviewed before the migration approval request.

## Request flow and failure recovery

1. Allow only starter/pro, validate the database Price ID and configured mode,
   and preserve account-type/sponsored restrictions before provider mutations.
2. Use LR-012's account advisory lock and writer order. No account/cursor row
   lock spans a provider call. Commit the frozen operation/key before calling
   Stripe; reacquire the account lock and recheck binding/stage before advancing.
3. If a customer is missing, create it with the journal's stable customer key.
   Persist the customer binding and result atomically. Concurrent requests and
   lost DB commits use the same frozen body/key, not a second Customer.create.
4. For a bound customer, read the authoritative subscription inventory and open
   Checkout Sessions (`status=open`). Validate mode/customer/metadata and complete
   pagination within a fixed budget. Multiple subscriptions or ambiguous evidence
   require review; never automatically cancel or refund anything.
5. Any nonterminal subscription, including incomplete/past_due/unpaid/paused,
   routes to the validated billing portal rather than another subscription
   checkout. A cancellation scheduled for period end is still a subscriber.
   Terminal canceled/incomplete_expired histories allow a fresh purchase only
   after the old session/subscription evidence rules out a live purchase.
6. Reuse the same compatible open session. Recover its known ID by retrieval;
   legacy sessions can be adopted only after validating ownership, mode, price,
   status and expiry. Several legacy open sessions are a review case.
7. A different selected plan/price must not silently reuse the wrong checkout.
   Expire the prior open session, confirm expiration and recheck subscriptions,
   then create a new journal attempt/key. If completion wins the expiry race,
   route to the portal. Unknown expiry prevents a replacement purchase.
8. For a new purchase, persist session_pending before Session.create, with an
   immutable idempotency key and exact frozen parameters. Omit expires_at to
   use Stripe's default 24-hour lifetime; persist its returned expiry. This
   avoids freezing a deadline that later violates the 30-minute creation minimum.
   Store the returned ID/URL/expiry before responding. Lost responses, process
   death and double clicks resume that attempt, including after a DB failure.
9. Never renew an uncertain operation's key merely because time passed. Retry
   the same operation only within a conservative 23-hour idempotency window.
   Beyond that, a known session can be retrieved; an unidentified result is
   needs_review. Idempotency pruning must never create a new subscription.
10. A checkout-success redirect grants no plan. Authoritative subscription
    reconciliation remains the only path to access. An expired session must be
    confirmed before its attempt releases the purchase slot.

Every provider call, including portal/session create, retrieval and expiry,
uses the existing bounded transport with zero automatic retries. Keep a bounded
whole HTTP operation budget and preserve unknown journal state on timeout;
do not abandon a background request that can later create another object.
The implementation must pin these limits in tests, including repeated calls.

## Portal and effective-period correctness

Use a specifically selected, validated active portal configuration. Check its
allowed products/prices against the two approved monthly plans, price-only
updates, immediate prorations for upgrades, scheduled decreases at period end,
and cancellation at period end. A dashboard/default configuration is not assumed
safe. An unavailable/unsafe configuration cannot become a new Checkout purchase.
Creating/modifying the live configuration remains Jerry's dashboard task.

Persist the current provider period before issuing the portal URL. Reconcile
validated schedule phases/current item period facts against that evidence:

- Before the scheduled boundary, retain the currently entitled plan.
- At/after the boundary, apply the now-effective lower price once; do not defer
  it to the following period's end. A missed pre-boundary callback must not
  cause an extra month of the old tier.
- Do not trust a client date, stored unpaid plan label or arbitrary schedule ID.
  Validate customer, subscription, mode, price and phase references together.
- Preserve LR-013 restrictions/grace and its approved cancellation rule.
  Account/usage read paths still cannot materialize plan changes.

The billing UI retains portal access for payment recovery on Free. A subscriber
is offered management/plan change rather than a second purchase. A response the
browser cannot read remains retryable through the server's existing attempt;
never display an activation claim solely from `checkout=success`.

## Env-name transition and go-live

Database price mappings remain authoritative. Canonical price env names become
`STRIPE_PRICE_GROWTH_MONTH` (starter) and `STRIPE_PRICE_GROWTH_PLUS_MONTH` (pro).
Retire STRIPE_PRICE_TEAM_MONTH and STRIPE_PRICE_PRO_MONTH in code. The unused
legacy reverse map/helpers have no runtime callers and can be removed.

New purchase readiness requires valid canonical price configuration matching
the database and provider mode; existing portal/payment recovery has separate
configuration validation. Code lands first. Jerry changes Render at go-live;
Codex changes no live key, price mapping, portal setting or environment value.
No Stripe variables are required by the web code or worker.

Planned values, NOT a claim about production DB/env values:

| Render API variable | Plan | Jerry's planned value |
|---|---|---|
| STRIPE_PRICE_GROWTH_MONTH | starter / Growth $19 monthly | price_1UddpFBa27XowvTp6siwCZ3Q |
| STRIPE_PRICE_GROWTH_PLUS_MONTH | pro / Growth Plus $29 monthly | price_1UddpaBa27XowvTpqu8acKJP |

These are price_ IDs, not prod_ product IDs. Secret/webhook values stay private.
Vercel receives no new Stripe variables. Document the exact old-to-new checklist
and Jerry's dashboard actions with the implementation, including the live
/v1/webhooks/stripe endpoint at API version 2025-10-29.clover.
The checklist also verifies `WEB_BASE=https://trendyreports.io` for checkout
and portal return URLs; it does not change that production value automatically.

Before enabling purchase readiness, drain the legacy checkout writers and
inventory existing subscriptions/open sessions. Unknown legacy operations must
be resolved before issuing new links. The env transition supplies a controlled
go-live checkpoint, not permission for an automatic live configuration change.

## Required evidence before code PASS

- Real disposable PostgreSQL, fake Stripe: concurrent first customer creation,
  concurrent checkout, lost provider response and lost DB commit at each stage.
- Idempotent retry uses the same body/key; a response lost to the browser still
  yields one customer/session/subscription. Key-age boundary cannot reset it.
- Open/abandoned/expired/completed sessions, plan changes, expiry/completion
  races, legacy adoption/multiples, wrong customer/mode/price and partial lists.
- Every nonterminal subscription routes to portal; terminal re-subscription is
  safe; sponsored/company refusals and cross-account journal isolation hold.
- Upgrade now/prorated; downgrade before/at/after period end, missed prior
  callback, repeated callback, and LR-013 unpaid/paused/grace recovery cases.
- All provider reads/writes cancel within their limits; unrelated health
  requests remain responsive and no account row lock spans the provider.
- Offline Node 22 typecheck/web tests and rendered purchase/management states.
  Real-card and live Stripe payment/provider-mutation tests are excluded.
- Before paid launch, verify checkout, upgrade/downgrade, cancellation and
  re-subscription against an isolated Stripe test-mode account. The harness
  must refuse live keys/mode and use a disposable local DB. If sandbox access
  is unavailable, report that evidence gap rather than substituting a live test.
- Planted bugs catch duplicate creation, renewed unknown keys, wrong-plan
  reuse, binding bypass, incorrect period boundary and legacy env dependencies.

## Rollout and ownership

Codex builds, Claude Code reviews. Reuse the existing read-only billing inventory
and add checkout-journal, legacy purchase and customer-impact counts. Present
affected access/limits/sends counts BEFORE approval and merge. No automatic
repair, cancellation, refund or historical subscription cleanup.

Apply 0073 only after code PASS, green gate, passing reported preflight and
Jerry's exact `apply migration 0073` approval for the reviewed commit. Verify
LF bytes; preserve 0012/0072 historical checksum records. Apply once, verify,
merge, check production deployment. Any changed scope/stop condition stops work.

References: [idempotency lifetime](https://docs.stripe.com/api/idempotent_requests),
[Checkout creation](https://docs.stripe.com/api/checkout/sessions/create?api-version=2025-10-29.clover),
[session inventory](https://docs.stripe.com/api/checkout/sessions/list),
[portal downgrade/proration settings](https://docs.stripe.com/customer-management/configure-portal).
