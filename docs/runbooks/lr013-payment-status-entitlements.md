# LR-013 payment-status entitlements

## Approved policy

| Authoritative subscription status | Effective access |
|---|---|
| active, trialing | Assigned subscription plan |
| past_due | Assigned plan for 168 elapsed hours from persisted delinquency; then Free |
| incomplete, unpaid, paused, incomplete_expired | Free |
| canceled | Existing approved cancellation deadline; Free at period end |

Jerry approved paused/incomplete_expired as Free on November 30. A later
authoritative active/trialing snapshot restores paid access. Read paths do
not update the account's stored plan. API and worker use the same database
projection, preserving explicit limit overrides. Existing schedules remain
running; manual-report usage never blocks them. New/reactivated schedules
remain subject to effective schedule capacity.

An account with neither Stripe binding retains its assigned plan. The
inventory's unbound pro account was identified as **Demo Pro Agent**.
This identification authorizes no
production update. Affiliate/title-company catalog prices do not establish
Stripe billing or justify removing access.

## Evidence and replay

Under LR-012's existing account advisory lock, read the current subscription
and its open invoices with the same six-second provider deadline. Automatic
collection requires an attempted invoice and uses its finalized timestamp;
send-invoice collection uses its due date. Choose the oldest unpaid invoice
for the subscription, validating customer, mode and both supported parent
references. Paginated/incomplete evidence needs review.

Persist the anchor timestamp and invoice together. A duplicate, replay or
later invoice cannot extend the existing episode. Active/trialing clears it.
If that recovery webhook was missed, a retrieved prior anchor invoice must
prove it was paid before the next delinquency began to start a new episode.
Overlapping unpaid invoices retain the original episode.

Known negative payment status can restrict access even when price/date
evidence requires review. Missing delinquency dates never manufacture a new
seven-day grace period: a bound past-due account without an anchor receives
Free pending reviewed reconciliation. Customer/mode/metadata ambiguity does
not authorize a status change. Quarantined receipts do not advance the event
cursor; repair and replay use LR-011's existing reviewed procedure.

The billing page displays effective access and server-calculated grace.
Stripe-bound accounts retain portal access after becoming Free. Neither a
checkout return nor a read request activates a plan.

## Migration 0072 and rollout hold

`0072_payment_status_entitlements.sql` adds two nullable account columns and
an account-record overload of `effective_account_plan`. It changes no plan,
price mapping, environment variable or existing row. The three-argument
function remains for rollback compatibility. Reconciliation compares against
current payment-aware effective access, never an unpaid stored plan label.
Existing past-due rows have no fabricated/backfilled grace date.

Do not apply or merge until independent Claude Code review PASS and the
current Release gate are green. Jerry applies from the reviewed checkout:
status must show exactly 0072 pending, apply once, status must show zero
pending, then verify the migration row and both nullable columns. Any other
pending file means stop. Do not bootstrap or rerun changed migration 0012.

Before rollout, run `scripts/readonly/lr012_billing_state_inventory.sql`.
Its first query counts bound accounts by billing_status. If past_due is
nonzero, do not deploy until those accounts have been reviewed and their
authoritative grace evidence reconciled/replayed under the reviewed procedure.
Before LR-013 nothing writes the new anchor, so deploying immediately would
otherwise reduce those accounts to Free without first establishing grace.
After migration, also count bound past_due accounts lacking an anchor.
Missing evidence requires reviewed reconciliation, not data edits.
No production price mappings, environment variables, real-card checkouts or
live provider mutation tests are part of this ticket.

Cancellation during a still-valid past-due grace retains the approved
period-end policy; that deadline can exceed the remaining grace. Claude
raised capping it at grace expiry as a nonblocking policy option. It is not
adopted without Jerry changing the cancellation rule.

Reference: [Stripe invoice fields (Clover)](https://docs.stripe.com/api/invoices/object?api-version=2025-10-29.clover),
[subscription lifecycle](https://docs.stripe.com/billing/subscriptions/overview).
