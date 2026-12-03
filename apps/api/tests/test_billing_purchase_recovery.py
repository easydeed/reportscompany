"""Commit failures and evidence failures cannot create replacement purchases."""
from contextlib import contextmanager
from copy import deepcopy
import time

import pytest
from fastapi import HTTPException
from psycopg import sql

from api.services import billing_purchase as purchase, billing_purchase_store as store
from api.services import billing_purchase_evidence as evidence
from api.services.billing_lock import Budget
from test_billing_purchase import shop
from test_billing_events_postgres import ACCOUNT, database, query, pytestmark


@pytest.mark.parametrize('stage', ['customer_binding', 'session_binding'])
def test_provider_result_survives_lost_database_commit(shop, database, monkeypatch, stage):
    original = store.transaction
    failed = []
    @contextmanager
    def transaction(*args, **kwargs):
        with original(*args, **kwargs) as resources:
            yield resources
            cur, _ = resources
            cur.execute('SELECT stage,customer_id,session_id FROM billing_checkout_attempts')
            row = cur.fetchone()
            if not row or failed:
                return
            if ((stage=='customer_binding' and row[0]=='session_pending' and row[1] and not row[2])
                    or (stage=='session_binding' and row[2])):
                failed.append(True)
                raise RuntimeError('lost database commit')
    monkeypatch.setattr(store, 'transaction', transaction)
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')
    assert failed
    assert purchase.checkout(ACCOUNT, 'starter')['url']
    assert len(shop[1]) == 1
    assert query(database, 'SELECT count(*) FROM billing_checkout_attempts') == [(1,)]


def test_known_session_identity_survives_failed_retrieval(shop, database, monkeypatch):
    original = evidence.session
    monkeypatch.setattr(evidence, 'session', lambda *args: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')
    assert query(database, 'SELECT session_id FROM billing_checkout_attempts') == [('cs_test_1',)]
    query(database, "UPDATE billing_checkout_attempts SET operation_started_at=now()-interval '25 hours' RETURNING id")
    monkeypatch.setattr(evidence, 'session', original)
    assert purchase.checkout(ACCOUNT, 'starter')['url']
    assert len(shop[1]) == 1


@pytest.mark.parametrize('change', [
    {'customer': 'cus_foreign'}, {'livemode': True},
    {'metadata': {'account_id': ACCOUNT, 'plan_slug': 'pro'}},
    {'url': 'https://evil.example/checkout'},
])
def test_untrusted_session_is_not_reused_or_replaced(shop, change):
    purchase.checkout(ACCOUNT, 'starter')
    shop[1]['cs_test_1'].update(change)
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')
    assert len(shop[1]) == 1


def test_unknown_expiry_never_creates_replacement(shop, monkeypatch):
    purchase.checkout(ACCOUNT, 'starter')
    original = purchase.call
    def call(*args, **kwargs):
        if args[1:3] == ('checkout.sessions', 'expire'):
            raise TimeoutError('expiry response unknown')
        return original(*args, **kwargs)
    monkeypatch.setattr(purchase, 'call', call)
    for _ in range(2):
        with pytest.raises(HTTPException):
            purchase.checkout(ACCOUNT, 'pro')
    assert len(shop[1]) == 1


def test_multiple_legacy_sessions_require_review(shop):
    purchase.checkout(ACCOUNT, 'starter')
    shop[1]['cs_test_2'] = deepcopy(shop[1]['cs_test_1'])
    # A known current session must not hide a second live legacy purchase.
    shop[1]['cs_test_2']['id'] = 'cs_test_2'
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')


@pytest.mark.parametrize('status', ['active', 'trialing', 'past_due', 'unpaid', 'paused', 'incomplete'])
def test_every_nonterminal_subscription_has_recovery_without_second_purchase(shop, status):
    purchase.checkout(ACCOUNT, 'starter')
    start = int(time.time())-600
    shop[3].append({'id': 'sub_fixture', 'customer': 'cus_fixture', 'livemode': False,
        'status': status, 'latest_invoice': 'in_fixture', 'cancel_at_period_end': False,
        'items': {'data': [{'price': {'id': 'price_starter'},
            'current_period_start': start, 'current_period_end': start+86400}]}})
    result = purchase.checkout(ACCOUNT, 'pro')
    assert result['url'].startswith('https://invoice.stripe.com/' if status=='incomplete'
                                    else 'https://billing.stripe.com/')
    assert len(shop[1]) == 1


def test_missed_completion_then_cancellation_releases_purchase_slot(shop):
    purchase.checkout(ACCOUNT, 'starter')
    shop[1]['cs_test_1'].update(status='complete', subscription='sub_fixture')
    start = int(time.time())-600
    shop[3].append({'id': 'sub_fixture', 'customer': 'cus_fixture', 'livemode': False,
        'status': 'canceled', 'cancel_at_period_end': False,
        'items': {'data': [{'price': {'id': 'price_starter'},
            'current_period_start': start, 'current_period_end': start+86400}]}})
    assert purchase.checkout(ACCOUNT, 'starter')['url'].endswith('cs_test_2')
    assert len(shop[1]) == 2


@pytest.mark.parametrize('wrong', ['active', 'livemode', 'cancel', 'updates', 'proration', 'decrease'])
def test_unsafe_portal_configuration_prevents_new_purchase(shop, monkeypatch, wrong):
    original = evidence.call
    def call(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[1] == 'billing_portal.configurations':
            update = result['features']['subscription_update']
            if wrong == 'active': result['active'] = False
            if wrong == 'livemode': result['livemode'] = True
            if wrong == 'cancel': result['features']['subscription_cancel']['mode'] = 'immediately'
            if wrong == 'updates': update['default_allowed_updates'].append('quantity')
            if wrong == 'proration': update['proration_behavior'] = 'none'
            if wrong == 'decrease': update['schedule_at_period_end']['conditions'] = []
        return result
    monkeypatch.setattr(evidence, 'call', call)
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')
    assert not any(c[1]=='create' for c in shop[2])


def test_journal_rls_hides_other_accounts(shop, database):
    purchase.checkout(ACCOUNT, 'starter')
    with database() as (conn, cur), conn.transaction(force_rollback=True):
        cur.execute('SELECT current_schema()')
        schema = cur.fetchone()[0]
        role = schema + '_reader'
        cur.execute(sql.SQL('CREATE ROLE {}').format(sql.Identifier(role)))
        cur.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO {}').format(sql.Identifier(schema),sql.Identifier(role)))
        cur.execute(sql.SQL('GRANT SELECT ON billing_checkout_attempts TO {}').format(sql.Identifier(role)))
        cur.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(role)))
        cur.execute("SELECT set_config('app.current_account_id',%s,true)", (ACCOUNT,))
        cur.execute('SELECT count(*) FROM billing_checkout_attempts')
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT set_config('app.current_account_id','22222222-2222-4222-8222-222222222222',true)")
        cur.execute('SELECT count(*) FROM billing_checkout_attempts')
        assert cur.fetchone()[0] == 0


def test_provider_mutations_do_not_hold_an_account_row_lock(shop, database, monkeypatch):
    original, checked = purchase.call, []
    def call(*args, **kwargs):
        if args[2] == 'create':
            with database() as (_, cur):
                cur.execute("SET LOCAL lock_timeout='100ms'")
                cur.execute('SELECT id FROM accounts WHERE id=%s FOR UPDATE', (ACCOUNT,))
                assert cur.fetchone()
            checked.append(args[1])
        return original(*args, **kwargs)
    monkeypatch.setattr(purchase, 'call', call)
    purchase.checkout(ACCOUNT, 'starter')
    assert checked == ['customers', 'checkout.sessions']


def test_database_rejects_a_second_nonterminal_attempt(shop, database):
    from psycopg.errors import UniqueViolation
    purchase.checkout(ACCOUNT, 'starter')
    with pytest.raises(UniqueViolation):
        query(database, """INSERT INTO billing_checkout_attempts
            (id,account_id,livemode,plan_slug,price_id,stage,customer_params)
            SELECT gen_random_uuid(),account_id,livemode,plan_slug,price_id,
                   'customer_pending',customer_params FROM billing_checkout_attempts RETURNING id""")


def test_reconcile_database_tail_does_not_shorten_portal_request_budget(shop):
    purchase.checkout(ACCOUNT, 'starter')
    start = int(time.time())-600
    subscription = {'id': 'sub_fixture', 'customer': 'cus_fixture', 'livemode': False,
        'status': 'active', 'cancel_at_period_end': False,
        'items': {'data': [{'price': {'id': 'price_starter'},
            'current_period_start': start, 'current_period_end': start+86400}]}}
    shop[3].append(subscription)
    budget = Budget(purchase.REQUEST_SECONDS)
    original = budget.end
    assert purchase._reconcile_subscription(ACCOUNT, subscription, False, budget)
    assert budget.end == original


def test_pending_purchase_protects_other_writers_before_customer_binding(shop, database, monkeypatch):
    from api.services.billing_lock import require_unbound
    monkeypatch.setattr(evidence, 'configuration', lambda *args: (_ for _ in ()).throw(ValueError('unsafe')))
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')
    assert query(database, 'SELECT stripe_customer_id FROM accounts') == [(None,)]
    with database() as (_, cur), pytest.raises(HTTPException) as error:
        require_unbound(cur, ACCOUNT)
    assert error.value.status_code == 409


@pytest.mark.parametrize('status', ['canceled', 'incomplete_expired'])
def test_old_cancelled_subscription_does_not_complete_open_purchase(shop, database, status):
    purchase.checkout(ACCOUNT, 'starter')
    start = int(time.time())-40*86400
    old = {'id': 'sub_old', 'customer': 'cus_fixture', 'livemode': False, 'status': status,
        'cancel_at_period_end': False, 'items': {'data': [{'price': {'id': 'price_starter'},
            'current_period_start': start, 'current_period_end': start+30*86400}]}}
    shop[3].append(old)
    purchase._reconcile_subscription(ACCOUNT, old, False, Budget(10))
    assert query(database, 'SELECT stage,subscription_id FROM billing_checkout_attempts') == [('open', None)]
