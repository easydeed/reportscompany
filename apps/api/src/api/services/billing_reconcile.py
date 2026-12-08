"""LR-012 apply authoritative customer-bound state after the account advisory lock."""
import time
from copy import copy
from .billing_lock import lock_account, BudgetCursor
from .billing_entitlements import past_due_anchor, persist_payment_state
from .billing_provider import subscriptions, choose_snapshot
from .billing_state import update_account_billing_state
from .plan_lookup import get_plan_slug_for_stripe_price
from .billing_periods import previous, decrease_boundary, record, complete_attempt


def _restrict_observation(cur,e,snapshot,reason,budget):
    # Validated customer/subscription facts may restrict access even when a
    # price or delinquency date needs review. They must never grant new access.
    restricted = snapshot['status'] in ('past_due','incomplete','unpaid','paused','incomplete_expired')
    if restricted:
        if snapshot.get('_past_due_since') is not None:
            persist_payment_state(cur,e['account_id'],snapshot['status'],
                                  snapshot['_past_due_since'],snapshot['_past_due_invoice'],snapshot.get('_recovered_invoice'))
        cur.execute('UPDATE accounts SET billing_status=%s WHERE id=%s::uuid',
                    (snapshot['status'],e['account_id']))
    return 'quarantined', reason, restricted, budget


def reconcile(cur, e, cursor_guard, *, budget=None, advance_cursor=True):
    acquired = lock_account(cur, e['account_id'])
    # The four-second DB tail below belongs to this reconcile, not to later
    # portal calls in the checkout request's shared overall deadline.
    budget = copy(budget) if budget is not None else acquired
    cur = BudgetCursor(cur, budget)
    # Plain read: user-facing account-row updates do not wait for the provider.
    cur.execute("SELECT stripe_customer_id,stripe_subscription_id FROM accounts WHERE id=%s::uuid",
                (e['account_id'],))
    binding = cur.fetchone()
    if not binding:
        return 'quarantined', 'account_missing', False, budget
    if not binding[0] or binding[0] != e['customer_id']:
        return 'quarantined', 'customer_mismatch', False, budget
    cur.execute('SELECT count(*) FROM accounts WHERE stripe_customer_id=%s', (binding[0],))
    if cur.fetchone()[0] != 1:
        return 'quarantined', 'customer_binding_ambiguous', False, budget
    cur.execute('SELECT billing_past_due_invoice FROM accounts WHERE id=%s::uuid',(e['account_id'],))
    previous_invoice=cur.fetchone()[0]
    inventory = (subscriptions(binding[0], e['livemode'],previous_invoice) if previous_invoice
                 else subscriptions(binding[0], e['livemode']))
    snapshot, reason = choose_snapshot(inventory, e, binding[1])
    budget.end = min(budget.end, time.monotonic()+4)
    if cursor_guard(cur, e):
        return 'ignored', 'superseded', False, budget
    cur.execute("""SELECT stripe_customer_id,stripe_subscription_id,
        effective_account_plan(a)
        FROM accounts a WHERE id=%s::uuid FOR UPDATE""", (e['account_id'],))
    current = cur.fetchone()
    if not current or current[:2] != binding:
        return 'quarantined', 'binding_changed', False, budget
    if reason:
        return (_restrict_observation(cur,e,snapshot,reason,budget) if snapshot
                else ('quarantined', reason, False, budget))
    if snapshot['subscription_id'] != e['subscription_id'] and snapshot['subscription_id'] == current[1]:
        return 'ignored', 'obsolete_subscription', False, budget
    since, invoice = None, None
    if snapshot['status'] == 'past_due':
        since, invoice, recovered, reason = past_due_anchor(inventory,e['customer_id'],snapshot['subscription_id'],e['livemode'])
        if reason:
            return _restrict_observation(cur,e,snapshot,reason,budget)
        cur.execute('SELECT to_timestamp(%s) <= now()', (since,))
        if not cur.fetchone()[0]:
            return _restrict_observation(cur,e,snapshot,'past_due_anchor_future',budget)
        snapshot['_past_due_since'],snapshot['_past_due_invoice'] = since,invoice
        snapshot['_recovered_invoice'] = recovered
    terminal = snapshot['event_type'].endswith('.deleted')
    plan = 'free' if terminal else get_plan_slug_for_stripe_price(cur, snapshot['price_id'], live=e['livemode'])
    if not plan:
        return _restrict_observation(cur,e,snapshot,'price_unmapped',budget)
    period = snapshot['period_end']
    deferred = terminal or snapshot['cancel_at_period_end']
    lower = False
    old_period = previous(cur, snapshot, e['account_id'])
    lower_deadline = None
    if plan != current[2] and not terminal:
        cur.execute("""SELECT plan_slug,market_reports_limit,schedules_limit,property_reports_per_month
            FROM plans WHERE plan_slug IN (%s,%s)""", (current[2], plan))
        limits = {r[0]: r[1:] for r in cur.fetchall()}
        old, new = limits.get(current[2]), limits.get(plan)
        if old and new and all(v is not None for v in (*old, *new)):
            lower, higher = any(n < o for n,o in zip(new,old)), any(n > o for n,o in zip(new,old))
            if (lower and higher) or (not lower and not higher):
                return _restrict_observation(cur,e,snapshot,'plan_transition_ambiguous',budget)
            if lower:
                lower_deadline, problem = decrease_boundary(snapshot, old_period)
                if problem:
                    return _restrict_observation(cur,e,snapshot,problem,budget)
            deferred = deferred or lower_deadline is not None
        elif current[1] is not None:
            return _restrict_observation(cur,e,snapshot,'plan_transition_ambiguous',budget)
    if lower_deadline is not None and not (terminal or snapshot['cancel_at_period_end']):
        period = lower_deadline
    problem = record(cur, snapshot, e['account_id'], old_period, lower_deadline is not None)
    if problem and not terminal:
        return _restrict_observation(cur,e,snapshot,problem,budget)
    if deferred and not period:
        return _restrict_observation(cur,e,snapshot,'period_shape_unsupported',budget)
    # Preserve only currently entitled access, never an unpaid stored plan label.
    cur.execute('SELECT %s::bigint IS NOT NULL AND to_timestamp(%s) > now()', (period, period))
    future = cur.fetchone()[0]
    if deferred and (future or snapshot['cancel_at_period_end']):
        target = 'free' if terminal or snapshot['cancel_at_period_end'] else plan
        kept_plan = plan if snapshot['cancel_at_period_end'] and not terminal and not lower else current[2]
        cur.execute("""UPDATE accounts SET plan_slug=%s,plan_downgrade_at=to_timestamp(%s),plan_downgrade_to=%s,
            billing_status=%s,stripe_subscription_id=%s WHERE id=%s::uuid""",
            (kept_plan,period,target,snapshot['status'],
             snapshot['subscription_id'],e['account_id']))
    else:
        cur.execute("""UPDATE accounts SET plan_slug=%s,plan_downgrade_at=NULL,plan_downgrade_to=NULL
            WHERE id=%s::uuid""", (plan,e['account_id']))
        update_account_billing_state(cur, account_id=e['account_id'],
            subscription=None if terminal else {'id':snapshot['subscription_id'],'status':snapshot['status']})
    persist_payment_state(cur,e['account_id'],snapshot['status'],since,invoice,snapshot.get('_recovered_invoice'))
    complete_attempt(cur, snapshot, e['account_id'], terminal or snapshot['status']=='incomplete_expired')
    if advance_cursor:
        cur.execute("""UPDATE billing_subscription_cursors SET created=%s,event_id=%s
        WHERE livemode=%s AND subscription_id=%s""",
        (e['created'],e['event_id'],e['livemode'],e['subscription_id']))
    return 'processed', None, True, budget
