"""Payment policy proofs against disposable PostgreSQL; no provider calls."""
import time

import pytest

from api.services.billing_entitlements import past_due_anchor, persist_payment_state
from test_billing_events_postgres import ACCOUNT, database, query, pytestmark


@pytest.mark.parametrize('status,expected', [
    ('active', 'pro'), ('trialing', 'pro'), ('incomplete', 'free'),
    ('unpaid', 'free'), ('paused', 'free'), ('incomplete_expired', 'free'),
])
def test_authoritative_status_matrix(database, status, expected):
    query(database, "UPDATE accounts SET plan_slug='pro',billing_status=%s RETURNING id", (status,))
    assert query(database, 'SELECT effective_account_plan(a) FROM accounts a') == [(expected,)]
    assert query(database, 'SELECT plan_slug FROM accounts') == [('pro',)]


@pytest.mark.parametrize('age,expected', [(604799, 'pro'), (604800, 'free'), (604801, 'free')])
def test_seven_day_boundary_uses_database_time(database, age, expected):
    with database() as (_, cur):
        cur.execute("""UPDATE accounts SET plan_slug='pro',billing_status='past_due',
            billing_past_due_since=now() - %s * interval '1 second'""", (age,))
        cur.execute('SELECT effective_account_plan(a) FROM accounts a')
        assert cur.fetchone() == (expected,)


def test_missing_anchor_does_not_invent_a_week(database):
    query(database, "UPDATE accounts SET plan_slug='pro',billing_status='past_due' RETURNING id")
    assert query(database, 'SELECT effective_account_plan(a),billing_past_due_since FROM accounts a') == [('free', None)]


def test_unbound_assigned_access_is_preserved(database):
    query(database, """UPDATE accounts SET plan_slug='pro',stripe_customer_id=NULL,
        billing_status='paused' RETURNING id""")
    assert query(database, 'SELECT effective_account_plan(a) FROM accounts a') == [('pro',)]


@pytest.mark.parametrize('offset,expected', [(60, 'pro'), (-60, 'free')])
def test_cancellation_respects_effective_period(database, offset, expected):
    query(database, """UPDATE accounts SET plan_slug='pro',billing_status='canceled',
        plan_downgrade_at=now()+%s * interval '1 second',plan_downgrade_to='free' RETURNING id""", (offset,))
    assert query(database, 'SELECT effective_account_plan(a) FROM accounts a') == [(expected,)]


def test_replay_and_later_invoice_cannot_extend_grace(database):
    start = int(time.time()) - 600
    with database() as (_, cur):
        persist_payment_state(cur, ACCOUNT, 'past_due', start, 'in_first')
        persist_payment_state(cur, ACCOUNT, 'past_due', start + 300, 'in_later')
        cur.execute('SELECT extract(epoch FROM billing_past_due_since)::bigint,billing_past_due_invoice FROM accounts')
        assert cur.fetchone() == (start, 'in_first')
        persist_payment_state(cur, ACCOUNT, 'past_due', start - 300, 'in_older')
        cur.execute('SELECT extract(epoch FROM billing_past_due_since)::bigint,billing_past_due_invoice FROM accounts')
        assert cur.fetchone() == (start - 300, 'in_older')


def test_verified_paid_anchor_allows_new_episode_and_active_clears(database):
    start = int(time.time()) - 600
    with database() as (_, cur):
        persist_payment_state(cur, ACCOUNT, 'past_due', start, 'in_first')
        persist_payment_state(cur, ACCOUNT, 'past_due', start + 300, 'in_new', 'in_first')
        cur.execute('SELECT extract(epoch FROM billing_past_due_since)::bigint,billing_past_due_invoice FROM accounts')
        assert cur.fetchone() == (start + 300, 'in_new')
        persist_payment_state(cur, ACCOUNT, 'active')
        cur.execute('SELECT billing_past_due_since,billing_past_due_invoice FROM accounts')
        assert cur.fetchone() == (None, None)


def invoice(ident='in_fixture', **changes):
    result = dict(id=ident, customer='cus_fixture', subscription='sub_fixture',
        livemode=False, status='open', amount_remaining=1900,
        collection_method='charge_automatically', attempted=True,
        status_transitions={'finalized_at': 100})
    result.update(changes)
    return result


def anchor(rows, **extra):
    return past_due_anchor({'_past_due_invoices': {'data': rows, 'has_more': False}, **extra},
                           'cus_fixture', 'sub_fixture', False)


def test_oldest_open_invoice_and_clover_parent():
    modern = invoice('in_new', subscription=None,
        parent={'subscription_details': {'subscription': 'sub_fixture'}},
        status_transitions={'finalized_at': 200})
    assert anchor([modern, invoice()]) == (100, 'in_fixture', None, None)
    assert anchor([invoice(collection_method='send_invoice', due_date=150)])[:2] == (150, 'in_fixture')


@pytest.mark.parametrize('changes', [
    {'customer': 'cus_other'}, {'subscription': 'sub_other'}, {'livemode': True},
    {'amount_remaining': 0}, {'status': 'paid'},
    {'parent': {'subscription_details': {'subscription': 'sub_other'}}},
])
def test_invoice_binding_must_match(changes):
    assert anchor([invoice(**changes)])[3] == 'past_due_invoice_mismatch'


def test_missing_or_unattempted_invoice_has_no_anchor():
    assert anchor([])[3] == 'past_due_anchor_missing'
    assert anchor([invoice(attempted=False)])[3] == 'past_due_anchor_missing'
    assert anchor([invoice(status_transitions={})])[3] == 'past_due_anchor_missing'


def test_recovery_requires_payment_before_new_delinquency():
    paid = invoice('in_old', status='paid', status_transitions={'paid_at': 99})
    assert anchor([invoice()], _previous_past_due_invoice=paid)[2] == 'in_old'
    paid['status_transitions']['paid_at'] = 101
    assert anchor([invoice()], _previous_past_due_invoice=paid)[2] is None


def test_incomplete_invoice_inventory_is_not_a_fresh_grace():
    result = past_due_anchor({'_past_due_invoices': {'data': [invoice()], 'has_more': True}},
                             'cus_fixture', 'sub_fixture', False)
    assert result == (None, None, None, 'past_due_inventory_incomplete')


@pytest.mark.parametrize('status', ['paused', 'incomplete_expired', 'unpaid', 'incomplete'])
def test_receipt_restricts_then_authoritative_active_restores(database, monkeypatch, status):
    from api.services import billing_reconcile as reconcile
    from test_billing_reconciliation import sub, process
    from test_billing_events_postgres import envelope
    query(database, "UPDATE accounts SET plan_slug='pro',stripe_subscription_id='sub_fixture' RETURNING id")
    monkeypatch.setattr(reconcile, 'subscriptions', lambda *a: {'has_more': False, 'data': [sub(status=status)]})
    assert process(envelope())['state'] == 'processed'
    assert query(database, 'SELECT effective_account_plan(a),billing_status FROM accounts a') == [('free', status)]
    monkeypatch.setattr(reconcile, 'subscriptions', lambda *a: {'has_more': False, 'data': [sub(status='active')]})
    assert process(envelope('evt_recovered', created=200))['state'] == 'processed'
    assert query(database, 'SELECT effective_account_plan(a) FROM accounts a') == [('pro',)]


def test_missing_delinquency_fact_is_held_and_cannot_grant_access(database, monkeypatch):
    from api.services import billing_reconcile as reconcile
    from test_billing_reconciliation import sub, process
    from test_billing_events_postgres import envelope
    query(database, "UPDATE accounts SET plan_slug='pro',stripe_subscription_id='sub_fixture' RETURNING id")
    monkeypatch.setattr(reconcile, 'subscriptions', lambda *a: {'has_more': False, 'data': [sub(status='past_due')]})
    assert process(envelope()) == {'state': 'quarantined', 'reason': 'past_due_inventory_incomplete'}
    assert query(database, 'SELECT effective_account_plan(a),billing_past_due_since FROM accounts a') == [('free', None)]


def test_grace_receipt_replay_never_uses_arrival_time(database, monkeypatch):
    from api.services import billing_reconcile as reconcile
    from test_billing_reconciliation import sub, process
    from test_billing_events_postgres import envelope
    start = int(time.time()) - 604801
    inv = invoice(status_transitions={'finalized_at': start})
    monkeypatch.setattr(reconcile, 'subscriptions', lambda *a: {
        'has_more': False, 'data': [sub(status='past_due')],
        '_past_due_invoices': {'has_more': False, 'data': [inv]},
    })
    assert process(envelope())['state'] == 'processed'
    assert process(envelope('evt_retry', created=200))['state'] == 'processed'
    assert query(database, 'SELECT effective_account_plan(a),extract(epoch FROM billing_past_due_since)::bigint FROM accounts a') == [('free', start)]


def test_expired_unpaid_plan_is_not_kept_through_a_later_paid_downgrade(database, monkeypatch):
    from test_billing_reconciliation import sub, provider, process
    from test_billing_events_postgres import envelope
    query(database, "UPDATE plans SET market_reports_limit=5 WHERE plan_slug='starter' RETURNING plan_slug")
    provider(monkeypatch, [sub(status='incomplete')])
    assert process(envelope('evt_incomplete', created=100))['state'] == 'processed'
    provider(monkeypatch, [sub(status='incomplete_expired')])
    assert process(envelope('evt_expired', created=200))['state'] == 'processed'
    assert query(database, 'SELECT effective_account_plan(a) FROM accounts a') == [('free',)]
    provider(monkeypatch, [sub(status='incomplete_expired'),
        sub('sub_new', price='price_starter', current_period_end=int(time.time()) + 30 * 86400)])
    assert process(envelope('evt_paid', created=300, subscription_id='sub_new', price='price_starter'))['state'] == 'processed'
    assert query(database, 'SELECT effective_account_plan(a),plan_slug,plan_downgrade_to,billing_status FROM accounts a') == [
        ('starter', 'starter', None, 'active')]


@pytest.mark.parametrize('status', ['unpaid', 'incomplete', 'incomplete_expired', 'paused', 'past_due'])
def test_cancelling_restricted_subscription_does_not_restore_paid_access(database, monkeypatch, status):
    from test_billing_reconciliation import sub, provider, process
    from test_billing_events_postgres import envelope
    query(database, """UPDATE accounts SET plan_slug='pro',billing_status=%s,
        billing_past_due_since=now()-interval '169 hours',
        stripe_subscription_id='sub_fixture' RETURNING id""", (status,))
    assert query(database, 'SELECT effective_account_plan(a) FROM accounts a') == [('free',)]
    end = int(time.time()) + 10 * 86400
    provider(monkeypatch, [sub(status='canceled', current_period_end=end)])
    assert process(envelope('evt_cancel', event_type='customer.subscription.deleted',
        status='canceled', period_end=end))['state'] == 'processed'
    assert query(database, 'SELECT effective_account_plan(a),plan_slug,billing_status FROM accounts a') == [
        ('free', 'free', 'canceled')]
