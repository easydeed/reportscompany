"""LR-014 real PostgreSQL and an idempotent fake provider; never external Stripe."""
import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from api.services import billing_purchase as purchase, billing_purchase_store as store
from api.services import billing_purchase_evidence as evidence, billing_reconcile
from api.services.billing_lock import Budget
from test_billing_events_postgres import ACCOUNT, database, query, pytestmark


@pytest.fixture
def shop(database, monkeypatch):
    with database() as (_, cur):
        cur.execute("""ALTER TABLE accounts ADD name text DEFAULT 'Fixture',
            ADD account_type text DEFAULT 'REGULAR',ADD sponsor_account_id uuid""")
        cur.execute('CREATE TABLE users(id uuid,account_id uuid,email text)')
    query(database, "INSERT INTO users VALUES (%s,%s,'fixture@example.test') RETURNING id", (ACCOUNT, ACCOUNT))
    query(database, 'UPDATE accounts SET stripe_customer_id=NULL RETURNING id')
    monkeypatch.setattr(store, 'db_conn', database)
    monkeypatch.setattr(purchase, 'STRIPE_SECRET_KEY', 'sk_test_offline')
    monkeypatch.setenv('STRIPE_SECRET_KEY', 'sk_test_offline')
    monkeypatch.setenv('STRIPE_WEBHOOK_SECRET', 'whsec_offline')
    monkeypatch.setenv('STRIPE_PRICE_GROWTH_MONTH', 'price_starter')
    monkeypatch.setenv('STRIPE_PRICE_GROWTH_PLUS_MONTH', 'price_pro')
    monkeypatch.setenv('STRIPE_PORTAL_CONFIGURATION_ID', 'bpc_fixture')
    monkeypatch.setenv('WEB_BASE', 'https://trendyreports.io')
    sessions, results, calls, ongoing = {}, {}, [], []
    lock = threading.Lock()
    state = {'lost': None, 'hide_sessions': False}

    def call(budget, resource, method, params=None, *, ident=None, key=None):
        with lock:
            calls.append((resource, method, copy.deepcopy(params), ident, key))
            if key in results:
                return copy.deepcopy(results[key])
            if resource == 'customers':
                result = {'id': 'cus_fixture', 'livemode': False, 'metadata': params['metadata']}
            elif resource == 'subscriptions':
                if method == 'retrieve':
                    return copy.deepcopy(next(s for s in ongoing if s['id'] == ident))
                return copy.deepcopy(ongoing)
            elif resource == 'invoices':
                return {'id': ident, 'customer': 'cus_fixture', 'livemode': False,
                    'parent': {'subscription_details': {'subscription': 'sub_fixture'}},
                    'status': 'open', 'hosted_invoice_url': 'https://invoice.stripe.com/fixture'}
            elif resource == 'prices':
                return {'id': ident, 'livemode': False, 'active': True, 'currency': 'usd',
                    'unit_amount': 1900 if ident == 'price_starter' else 2900, 'type': 'recurring',
                    'recurring': {'interval': 'month', 'interval_count': 1}, 'product': 'prod_' + ident}
            elif resource == 'checkout.sessions' and method == 'list':
                if state['hide_sessions']:
                    return []
                return [copy.deepcopy(s) for s in sessions.values() if s['status'] == 'open']
            elif resource == 'checkout.sessions' and method == 'retrieve':
                return copy.deepcopy(sessions[ident])
            elif resource == 'checkout.sessions' and method == 'expire':
                sessions[ident]['status'] = 'expired'
                result = copy.deepcopy(sessions[ident])
            elif resource == 'checkout.sessions' and method == 'create':
                ident = 'cs_test_' + str(len(sessions) + 1)
                result = {'id': ident, 'customer': params['customer'], 'livemode': False,
                    'mode': 'subscription', 'metadata': params['metadata'], 'status': 'open',
                    'expires_at': int(time.time()) + 86400, 'url': 'https://checkout.stripe.com/' + ident,
                    'line_items': {'has_more': False, 'data': [{'quantity': 1,
                        'price': {'id': params['line_items'][0]['price']}}]}}
                sessions[ident] = result
            elif resource == 'billing_portal.configurations':
                return {'id': 'bpc_fixture', 'active': True, 'livemode': False,
                    'features': {'payment_method_update': {'enabled': True},
                        'subscription_cancel': {'enabled': True, 'mode': 'at_period_end'},
                        'subscription_update': {'enabled': True, 'default_allowed_updates': ['price'],
                            'proration_behavior': 'always_invoice',
                            'products': [{'product': 'prod_' + p, 'prices': [p]}
                                for p in ('price_starter', 'price_pro')],
                            'schedule_at_period_end': {'conditions': [{'type': 'decreasing_item_amount'}]}}}}
            elif resource == 'billing_portal.sessions':
                return {'url': 'https://billing.stripe.com/fixture'}
            else:
                raise AssertionError((resource, method))
            if key:
                results[key] = copy.deepcopy(result)
            if state['lost'] == resource:
                state['lost'] = None
                raise TimeoutError('provider accepted; response lost')
            return copy.deepcopy(result)

    monkeypatch.setattr(purchase, 'call', call)
    monkeypatch.setattr(evidence, 'call', call)
    monkeypatch.setattr(billing_reconcile, 'subscriptions', lambda *a: {'has_more': False, 'data': ongoing})
    return state, sessions, calls, ongoing


def test_checkout_retry_reuses_one_customer_and_session(shop, database):
    first = purchase.checkout(ACCOUNT, 'starter')
    assert purchase.checkout(ACCOUNT, 'starter') == first
    _, sessions, calls, _ = shop
    assert len(sessions) == 1
    assert len([c for c in calls if c[:2] == ('customers', 'create')]) == 1
    assert query(database, 'SELECT count(*) FROM billing_checkout_attempts') == [(1,)]
    params = next(c[2] for c in calls if c[:2] == ('checkout.sessions', 'create'))
    assert params['success_url'] == 'https://trendyreports.io/app/settings/billing?checkout=success'
    assert params['cancel_url'] == 'https://trendyreports.io/app/settings/billing?checkout=cancelled'
    assert query(database, 'SELECT customer_params FROM billing_checkout_attempts') == [({},)]


@pytest.mark.parametrize('lost', ['customers', 'checkout.sessions'])
def test_lost_accepted_response_reuses_frozen_operation(shop, database, lost):
    state, sessions, calls, _ = shop
    state['lost'] = lost
    state['hide_sessions'] = True
    with pytest.raises(HTTPException) as error:
        purchase.checkout(ACCOUNT, 'starter')
    assert error.value.status_code == 503
    assert purchase.checkout(ACCOUNT, 'starter')['url'].startswith('https://checkout.stripe.com/')
    creates = [c for c in calls if c[0] == lost and c[1] == 'create']
    if len(creates) == 2:
        assert creates[0][2:] == creates[1][2:]
    assert len(sessions) == 1


def test_concurrent_checkout_has_one_durable_purchase(shop, database):
    barrier = threading.Barrier(6)
    def start(_):
        barrier.wait(5)
        try:
            return purchase.checkout(ACCOUNT, 'starter')
        except HTTPException as error:
            assert error.status_code in (409, 503)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(start, range(6)))
    assert len(shop[1]) == 1
    assert query(database, 'SELECT count(*) FROM billing_checkout_attempts') == [(1,)]
    assert purchase.checkout(ACCOUNT, 'starter')['url']


def test_different_plan_expires_confirmed_session_before_replacement(shop):
    a = purchase.checkout(ACCOUNT, 'starter')
    b = purchase.checkout(ACCOUNT, 'pro')
    assert a != b and len(shop[1]) == 2
    assert shop[1]['cs_test_1']['status'] == 'expired'


def test_unknown_session_after_key_window_holds_for_review(shop, database):
    shop[0]['lost'] = 'checkout.sessions'
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')
    shop[1].clear()  # Simulates an unknown/unidentifiable legacy result.
    query(database, "UPDATE billing_checkout_attempts SET operation_started_at=now()-interval '23 hours' RETURNING id")
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')
    assert query(database, 'SELECT stage FROM billing_checkout_attempts') == [('needs_review',)]
    assert len([c for c in shop[2] if c[:2] == ('checkout.sessions', 'create')]) == 1


def test_config_not_ready_does_not_create_customer(shop, monkeypatch):
    monkeypatch.delenv('STRIPE_PRICE_GROWTH_MONTH')
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')
    assert shop[2] == []


def test_missing_webhook_secret_disables_new_purchase(shop, monkeypatch):
    monkeypatch.delenv('STRIPE_WEBHOOK_SECRET')
    with pytest.raises(HTTPException):
        purchase.checkout(ACCOUNT, 'starter')
    assert shop[2] == []


def test_sponsored_gate_runs_before_provider(shop, database):
    query(database, 'UPDATE accounts SET sponsor_account_id=%s RETURNING id', (ACCOUNT,))
    with pytest.raises(HTTPException) as error:
        purchase.checkout(ACCOUNT, 'starter')
    assert error.value.status_code == 403 and shop[2] == []


def test_sponsored_agent_can_pay_when_pilot_gate_is_explicitly_lifted(shop, database, monkeypatch):
    from api.config import billing
    monkeypatch.setattr(billing, 'SPONSORED_SELF_CHECKOUT', True)
    query(database, 'UPDATE accounts SET sponsor_account_id=%s RETURNING id', (ACCOUNT,))
    assert purchase.checkout(ACCOUNT, 'starter')['url']
    assert len(shop[1]) == 1


def test_ongoing_subscription_goes_to_portal_and_completes_attempt(shop, database):
    purchase.checkout(ACCOUNT, 'starter')
    start = int(time.time()) - 600
    shop[3].append({'id': 'sub_fixture', 'customer': 'cus_fixture', 'livemode': False,
        'metadata': {'account_id': ACCOUNT}, 'status': 'active', 'cancel_at_period_end': False,
        'items': {'data': [{'price': {'id': 'price_starter'},
            'current_period_start': start, 'current_period_end': start + 86400}]}})
    assert purchase.checkout(ACCOUNT, 'pro')['url'].startswith('https://billing.stripe.com/')
    assert len(shop[1]) == 1
    assert query(database, 'SELECT stage FROM billing_checkout_attempts') == [('complete',)]
    assert query(database, 'SELECT plan_slug FROM accounts') == [('starter',)]


def test_deadline_and_price_alias_ambiguity_fail_closed(shop, database):
    with pytest.raises(TimeoutError):
        purchase._checkout(ACCOUNT, 'starter', Budget(0))
    from api.services.plan_lookup import get_plan_slug_for_stripe_price
    query(database, "INSERT INTO billing_price_aliases VALUES (false,'price_old','starter') RETURNING price_id")
    with database() as (_, cur):
        assert get_plan_slug_for_stripe_price(cur, 'price_old', live=False) == 'starter'
        assert get_plan_slug_for_stripe_price(cur, 'price_old', live=True) is None
    query(database, "INSERT INTO billing_price_aliases VALUES (false,'price_pro','starter') RETURNING price_id")
    with database() as (_, cur):
        assert get_plan_slug_for_stripe_price(cur, 'price_pro', live=False) is None
