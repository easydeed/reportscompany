# LR-014: single-subscription checkout

Status: design rev 2 for Claude Code review; runtime implementation follows design PASS.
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

On every successful subscription reconcile, retain authoritative item price,
item current_period_start/current_period_end, mode and customer/subscription
binding under the existing writer lock. Preserve the higher-price period used
for any deferred change; an observation must not overwrite that decision basis
before comparison. Portal creation is not the source of boundary evidence.
Retain validated schedule references as cross-checks, not the sole evidence.

Also add a price-alias mapping in 0073: unique provider mode/price ID to plan
slug, with canonical/legacy resolution shared by reconciliation and checkout
validation. No automatic production population or price-mapping changes.
Legacy aliases cannot make retired prices selectable for new checkout.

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
11. Successful authoritative reconciliation of the matching customer/subscription
    completes its purchase attempt atomically with the binding. A validated
    checkout.session.completed receipt may trigger reconciliation, but never
    grants access alone. Retrieval of a completed session must resolve and
    reconcile its subscription before terminalizing the attempt. This releases
    the slot for safe re-subscription after a later cancellation.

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

Select the configuration explicitly with STRIPE_PORTAL_CONFIGURATION_ID
(a bpc_ ID). Validate its mode, active state and approved settings during
billing readiness/startup validation. Missing or unsafe configuration disables
portal operations without failing unrelated health checks or enabling checkout.

On EVERY successful reconcile, record the authoritative item's price and period
start/end (Clover stores periods per item). Compare against the last recorded
period billed at the higher price before updating evidence:

- A lower price with a later item period start is effective now: apply once.
- A lower price within the same recorded period is deferred to that recorded
  period end, not the end of a subsequently observed period.
- A missed boundary callback, portal link issued before renewal, Stripe
  dashboard change, or older portal session cannot add another month.
- Missing/conflicting evidence is a reviewed reconciliation case; do not guess
  a date or silently grant another paid period. The rollout inventory identifies
  existing subscriptions needing an authoritative initial observation.
- Validate customer, subscription, mode, item and price together. Schedule
  phases are cross-checks. Preserve LR-013 restrictions/grace/cancellation and
  the prohibition on materializing plans through account/usage read paths.

An incomplete first payment must have a usable recovery destination. Prove in
isolated Stripe test mode that this portal configuration can complete it. If
not, use a validated latest-invoice hosted payment URL for that same bound
subscription; otherwise explain the pending payment and wait for authoritative
incomplete_expired before permitting a new purchase. Time elapsed alone does
not prove expiration, and no second subscription is created for recovery.

The billing UI retains portal access for payment recovery on Free. A subscriber
is offered management/plan change rather than a second purchase. A response the
browser cannot read remains retryable through the server's existing attempt;
never display an activation claim solely from `checkout=success`.

## Env-name transition and go-live

Database price mappings remain authoritative. Canonical price env names become
`STRIPE_PRICE_GROWTH_MONTH` (starter) and `STRIPE_PRICE_GROWTH_PLUS_MONTH` (pro).
Retire STRIPE_PRICE_TEAM_MONTH and STRIPE_PRICE_PRO_MONTH in code. The unused
legacy reverse map/helpers have no runtime callers and can be removed.
Audit routes/dev_stripe_prices.py and admin/system views as well as config and
tests. Add a source-contract test proving no runtime reader retains either
retired price env name; historical documentation is not a runtime reader.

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
| STRIPE_PORTAL_CONFIGURATION_ID | management/recovery | Jerry's validated live bpc_ configuration ID |

These are price_ IDs, not prod_ product IDs. Secret/webhook values stay private.
Vercel receives no new Stripe variables. Document the exact old-to-new checklist
and Jerry's dashboard actions with the implementation, including the live
/v1/webhooks/stripe endpoint at API version 2025-10-29.clover.
The checklist also verifies `WEB_BASE=https://trendyreports.io` for checkout
and portal return URLs; it does not change that production value automatically.

Before enabling purchase readiness, drain the legacy checkout writers and
inventory existing subscriptions/open sessions. Count authoritative Stripe
subscriptions AND Stripe-bound accounts by current price ID and mode, comparing
each with the planned canonical catalog. Show every non-canonical price bucket
and unmatched/ambiguous binding before approval or merge. Existing paying
subscriptions must keep resolving their plan after the catalog changes.

Updating plans.stripe_price_id is a production price-mapping write, separately
authorized to Jerry, not part of migration application. Before that write,
Jerry must either explicitly authorize and install validated legacy aliases or
explicitly migrate affected subscriptions; Codex performs neither implicitly.
Stop the catalog switch if any current price lacks an unambiguous retained
mapping. Repeat the read-only inventory after Jerry's change before enabling
purchases. Legacy aliases stay until no subscriptions require them. Unknown legacy operations must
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
  callback, repeated callback, portal issued before renewal, dashboard changes,
  older portal sessions, and LR-013 unpaid/paused/grace recovery cases.
- Canonical catalog replacement retains legacy subscriber resolution via
  validated aliases; unknown/ambiguous prices block go-live, not silently
  quarantine known paying subscribers. Terminal attempt completion and safe
  later re-subscription hold across lost callbacks and reconciliation retries.
- Incomplete first-payment recovery works in test mode; bpc_ selection/settings
  validation and absence of all retired runtime env readers are proven.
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
