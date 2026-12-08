# LR-014 billing rollout checklist

0073 and #338 are deployed as `d8b12c92`. The prepared isolated acceptance
procedure and exact remaining steps are in [LR-014_SANDBOX_ACCEPTANCE.md](LR-014_SANDBOX_ACCEPTANCE.md).
Real Stripe sandbox acceptance is still pending; deployment success is not payment proof.

Code first; Jerry changes production configuration only after code review and
the reported read-only customer-impact inventory. No real-card checkout tests.
Migration 0073 is additive and does not populate aliases or change a plan price.

## Before migration approval and merge

1. Claude Code implementation PASS on the exact commit; Release gate green.
2. Codex runs `scripts/readonly/lr014_checkout_impact.sql` on production and
   `scripts/readonly/lr014_price_inventory.py` with securely supplied credentials.
   The latter makes bounded Stripe GETs only. Neither prints customer identities.
3. Report subscription and bound-account counts by current price/mode, unknown
   shapes, duplicate bindings, pending events, existing open checkout sessions,
   and projected entitlement changes. Stop for an incomplete inventory.
4. Codex presents the reviewed commit, 0073's three new tables/indexes/policies,
   expected impact and stop conditions in one approval request.
5. Only Jerry's exact `apply migration 0073` authorizes Codex to apply from an
   LF checkout. Exactly 0073 must be pending; preserve 0012 and 0072's historical
   checksum records. Verify after apply, then merge and check production deploys.

## Jerry's separate go-live changes

The following are **planned values**, not a claim about current production.
They are Render **reportscompany-api** settings; no new Stripe settings are
needed on Vercel, worker or ticker.

| Old variable | New variable | Planned value |
|---|---|---|
| No valid Growth mapping in the legacy env map | STRIPE_PRICE_GROWTH_MONTH | price_1UddpFBa27XowvTp6siwCZ3Q |
| STRIPE_PRICE_PRO_MONTH | STRIPE_PRICE_GROWTH_PLUS_MONTH | price_1UddpaBa27XowvTpqu8acKJP |
| STRIPE_PRICE_TEAM_MONTH | Retired; no replacement Team plan | Remove after new code is deployed |
| None | STRIPE_PORTAL_CONFIGURATION_ID | Jerry's validated live bpc_ configuration ID |

Growth is starter, $19/month, product `prod_VexkO3eDQhdlDr`.
Growth Plus is pro, $29/month, product `prod_VexlkMlXRRVr9r`.
Code expects **price_**, never **prod_**, in price variables.
The approved $19/$29 amounts are deliberately validated in code. A future
amount change needs a reviewed code change as well as Jerry's price/env changes.
Retire STRIPE_PRICE_PRO_MONTH after the new code is deployed as well.

Existing settings stay private: STRIPE_SECRET_KEY is the live secret key;
STRIPE_WEBHOOK_SECRET is the signing secret of the live `/v1/webhooks/stripe`
endpoint, using API version `2025-10-29.clover`. Verify
`WEB_BASE=https://trendyreports.io` for return links. Nobody pastes secrets into
PRs or chat. No production env/mapping changes are performed by this PR.

In Stripe, Jerry selects/configures the portal to allow only price changes
between the approved two monthly prices, immediate invoiced prorations for
upgrades, decreases scheduled at period end, cancellation at period end,
and payment-method updates. The code validates the explicitly selected bpc_
configuration; it never assumes the default is safe or creates configurations.
Until isolated sandbox proof establishes portal incomplete-payment recovery,
the code uses the validated hosted invoice for that bound subscription instead.

Before changing `plans.stripe_price_id`, Jerry separately authorizes that
database write and reviews the current-price impact counts. If existing live
subscriptions use older prices, first separately authorize/install verified
mode/price-to-plan aliases, or explicitly migrate those subscriptions. Never
leave an old subscriber price unmapped or infer its plan from arbitrary metadata.
Aliases preserve reconciliation; they do not allow old prices for new checkout.

Drain old checkout writers before enabling new purchases. Resolve uncertain
legacy operations, multiple subscriptions or multiple open sessions with a
reviewed operator action; never automatically cancel, refund or create a new
purchase to bypass uncertainty. Repeat the read-only inventory after catalog
changes; stop if any ongoing subscription would be unmapped.

Missing/mismatched canonical price env values disable new purchases. Portal
recovery is checked separately against the explicit configuration and catalog.
The sponsored-pilot checkout gate remains unchanged.

## Acceptance and rollback

Use only an isolated Stripe test-mode account and disposable database for the
payment acceptance run: purchase/retry, incomplete first payment, upgrade,
scheduled downgrade, cancellation and re-subscription. Never substitute a live
key or real card. If sandbox access is unavailable, record the evidence gap;
offline fake-provider tests are not a claim of live payment acceptance.

Verify Vercel reportscompany-web and Render API deploys, `/health` concurrency,
and local rendered billing states. Success redirects say confirmation is pending;
only authoritative reconciliation grants access.

If a purchase result is unknown, retry the same durable operation within its
23-hour window. Beyond it, recover only a known session ID or hold for review.
Do not clear the journal, reset keys or make a replacement subscription.
The frozen customer email/body is cleared atomically when the customer binding
commits. Attempts starting with an existing customer do not store it. An
unresolved customer-creation attempt retains its frozen body for recovery and
needs operator handling if abandoned; this PR adds no automatic retention sweep.

Rolling back code leaves additive tables intact. Do not re-enable old checkout
writers after adopting new journals: stop new purchases and review the state
first. Do not revert the catalog while legacy mappings would become ambiguous.
