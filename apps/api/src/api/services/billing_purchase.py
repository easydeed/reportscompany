"""LR-014 durable single-subscription checkout. Routes run this in a worker thread."""
import os
import time
import logging
from datetime import datetime, timezone

from fastapi import HTTPException

from ..config.billing import STRIPE_SECRET_KEY
from .billing_envelope import expected_live_mode
from .billing_lock import Budget
from .billing_checkout_provider import call, validate_price
from . import billing_purchase_store as store, billing_purchase_evidence as evidence

REQUEST_SECONDS = 25
logger = logging.getLogger(__name__)


def _ready_mode():
    live = expected_live_mode(STRIPE_SECRET_KEY)
    if live is None:
        raise ValueError('billing_not_configured')
    return live


def _bound(account, cur):
    cur.execute('SELECT count(*) FROM accounts WHERE stripe_customer_id=%s',
                (account['stripe_customer_id'],))
    if cur.fetchone()[0] != 1:
        raise ValueError('customer_binding_ambiguous')


def _customer(account_id, attempt, budget):
    if attempt['age'] >= store.KEY_SECONDS:
        store.review(account_id, attempt['id'], 'customer_result_unknown_expired_key', budget)
        raise ValueError('purchase_needs_review')
    result = call(budget, 'customers', 'create', attempt['customer_params'],
                  key=f"checkout:{attempt['id']}:customer")
    customer = result.get('id')
    if (not isinstance(customer, str) or not customer.startswith('cus_')
            or result.get('livemode') is not attempt['livemode']
            or result.get('metadata', {}).get('account_id') != account_id):
        raise ValueError('customer_result_invalid')
    with store.transaction(account_id, budget) as (cur, account):
        fresh = store.current(cur, account_id)
        if not fresh or fresh['id'] != attempt['id']:
            raise HTTPException(409, 'Purchase changed; retry.')
        if account['stripe_customer_id'] not in (None, customer):
            raise ValueError('customer_binding_changed')
        if fresh['stage'] != 'customer_pending':
            return
        cur.execute('UPDATE accounts SET stripe_customer_id=%s WHERE id=%s::uuid',
                    (customer, account_id))
        # Start the separate session operation's lifetime only after binding.
        store.transition(cur, fresh, 'session_pending', customer_id=customer,
                         customer_params={},
                         operation_started_at=datetime.now(timezone.utc))


def _reconcile_subscription(account_id, subscription, live, budget):
    from .billing_reconcile import reconcile
    from .plans import invalidate_plan_cache
    with store.transaction(account_id, budget) as (cur, _):
        e = {'account_id': account_id, 'customer_id': subscription['customer'],
             'subscription_id': subscription['id'], 'livemode': live,
             'event_id': 'purchase_recovery', 'created': int(time.time())}
        state, reason, _, _ = reconcile(cur, e, lambda *_: False,
                                        budget=budget, advance_cursor=False)
        if state != 'processed':
            # A quarantined entitlement observation must not strand a validated
            # customer who needs to pay. Keep the attempt held; portal recovery
            # does not grant access or start another subscription.
            return False
    invalidate_plan_cache()
    return True


def _save_session(account_id, original, obj, price, budget):
    with store.transaction(account_id, budget) as (cur, account):
        fresh = store.checked(cur, account, original)
        evidence.mapped_session(cur, obj, price, original['livemode'])
        if price != fresh['price_id']:
            raise ValueError('session_price_changed')
        if fresh['stage'] == 'needs_review':
            raise ValueError('purchase_needs_review')
        stage = 'expired' if obj['status'] == 'expired' else 'open'
        if fresh['stage'] == 'expire_pending' and stage == 'open':
            stage = 'expire_pending'
        store.transition(cur, fresh, stage, session_id=obj['id'],
            session_url=obj.get('url'), expires_at=datetime.fromtimestamp(obj['expires_at'], timezone.utc),
            subscription_id=obj.get('subscription'))


def _checkout(account_id, slug, budget):
    live, base = _ready_mode(), os.getenv('WEB_BASE', 'https://trendyreports.io').rstrip('/')
    configuration_checked = False
    for _ in range(5):
        with store.transaction(account_id, budget) as (cur, account):
            store.eligible(account)
            catalog = evidence.canonical(cur, slug, purchase=False)
            attempt = store.current(cur, account_id)
            if attempt and attempt['livemode'] is not live:
                raise ValueError('purchase_mode_changed')
            if not account['stripe_customer_id']:
                evidence.canonical(cur, slug, purchase=True)
                attempt = attempt or store.new(cur, account, live, slug, catalog[slug])
            else:
                _bound(account, cur)
        if not account['stripe_customer_id']:
            evidence.configuration(budget, live, catalog)
            configuration_checked = True
            _customer(account_id, attempt, budget)
            continue
        subscription = evidence.subscriptions(budget, account, live)
        if subscription:
            _reconcile_subscription(account_id, subscription, live, budget)
            return {'url': evidence.portal(budget, account, live, catalog, subscription, base)}

        if attempt and attempt['stage'] == 'needs_review':
            raise ValueError('purchase_needs_review')

        known = attempt and attempt['session_id']
        rows = call(budget, 'checkout.sessions', 'list',
            {'customer': account['stripe_customer_id'], 'status': 'open', 'limit': 100})
        if len(rows) > 1 or (known and rows and rows[0].get('id') != known):
            raise ValueError('multiple_checkout_sessions')
        if known:
            obj, price = evidence.session(budget, known, account, live)
            if obj['status'] == 'complete':
                # A completed purchase can already have been cancelled while
                # its callbacks were lost. Reconcile that exact subscription
                # rather than permanently occupying the purchase slot.
                ident = obj.get('subscription')
                if not isinstance(ident, str) or not ident.startswith('sub_'):
                    raise ValueError('subscription_reconciliation_pending')
                completed = call(budget, 'subscriptions', 'retrieve', ident=ident)
                if (completed.get('id') != ident
                        or completed.get('customer') != account['stripe_customer_id']
                        or completed.get('livemode') is not live):
                    raise ValueError('subscription_binding_invalid')
                with store.transaction(account_id, budget) as (cur, latest):
                    fresh = store.checked(cur, latest, attempt)
                    if (fresh['session_id'] != obj['id']
                            or fresh['subscription_id'] not in (None, ident)):
                        raise ValueError('subscription_binding_changed')
                    store.transition(cur, fresh, fresh['stage'], subscription_id=ident)
                if _reconcile_subscription(account_id, completed, live, budget):
                    continue
                raise ValueError('subscription_reconciliation_pending')
        else:
            obj, price = (evidence.session(budget, rows[0]['id'], account, live)
                          if rows else (None, None))
        with store.transaction(account_id, budget) as (cur, latest):
            store.eligible(latest)
            if latest['stripe_customer_id'] != account['stripe_customer_id']:
                raise ValueError('customer_binding_changed')
            fresh = store.current(cur, account_id)
            if attempt and (not fresh or fresh['id'] != attempt['id']):
                raise HTTPException(409, 'Purchase changed; retry.')
            if fresh and fresh['stage'] == 'needs_review':
                raise ValueError('purchase_needs_review')
            if obj:
                found_slug = evidence.mapped_session(cur, obj, price, live)
                fresh = fresh or store.new(cur, latest, live, found_slug, price)
            else:
                evidence.canonical(cur, slug, purchase=True)
                fresh = fresh or store.new(cur, latest, live, slug, catalog[slug])
            attempt = fresh
        if obj:
            _save_session(account_id, attempt, obj, price, budget)
            if obj['status'] == 'expired':
                continue
            if price == catalog[slug] and attempt['stage'] != 'expire_pending':
                return {'url': obj['url']}
            if not configuration_checked:
                evidence.configuration(budget, live, catalog)
                configuration_checked = True
            with store.transaction(account_id, budget) as (cur, latest):
                fresh = store.checked(cur, latest, attempt)
                store.eligible(latest)
                evidence.canonical(cur, slug, purchase=True)
                if fresh['stage'] != 'expire_pending':
                    store.transition(cur, fresh, 'expire_pending')
            call(budget, 'checkout.sessions', 'expire', ident=obj['id'],
                 key=f"checkout:{attempt['id']}:expire")
            # Next iteration retrieves the outcome and rechecks subscriptions.
            continue
        if attempt['stage'] == 'customer_pending':
            raise ValueError('customer_binding_changed')
        if attempt['age'] >= store.KEY_SECONDS:
            store.review(account_id, attempt['id'], 'session_result_unknown_expired_key', budget)
            raise ValueError('purchase_needs_review')
        if not configuration_checked:
            evidence.configuration(budget, live, catalog)
            configuration_checked = True
        with store.transaction(account_id, budget) as (cur, latest):
            fresh = store.checked(cur, latest, attempt)
            store.eligible(latest)
            if fresh['stage'] != 'session_pending':
                raise HTTPException(409, 'Purchase changed; retry.')
            attempt = store.freeze_session(cur, fresh, base)
        provider_price = call(budget, 'prices', 'retrieve', ident=attempt['price_id'])
        validate_price(provider_price, attempt['price_id'], live,
                       1900 if attempt['plan_slug'] == 'starter' else 2900)
        result = call(budget, 'checkout.sessions', 'create', attempt['session_params'],
                      key=f"checkout:{attempt['id']}:session")
        if (not isinstance(result.get('id'), str) or not result['id'].startswith('cs_')
                or result.get('customer') != account['stripe_customer_id']
                or result.get('livemode') is not live):
            raise ValueError('session_result_invalid')
        # Save the known identity before a separately failing retrieval. This
        # remains recoverable even when the creation key later expires.
        with store.transaction(account_id, budget) as (cur, latest):
            fresh = store.checked(cur, latest, attempt)
            if fresh['session_id'] not in (None, result['id']):
                raise ValueError('session_binding_changed')
            if fresh['stage'] == 'session_pending':
                store.transition(cur, fresh, 'session_pending', session_id=result['id'])
        # Retrieve the full object: never store/return an unchecked provider URL.
        obj, price = evidence.session(budget, result['id'], account, live)
        _save_session(account_id, attempt, obj, price, budget)
        if obj['status'] != 'open':
            continue
        if attempt['price_id'] != catalog[slug]:
            continue
        return {'url': obj['url']}
    raise ValueError('purchase_recovery_pending')


def checkout(account_id, slug):
    if slug not in ('starter', 'pro'):
        raise HTTPException(400, 'Choose Growth or Growth Plus.')
    try:
        return _checkout(account_id, slug, Budget(REQUEST_SECONDS))
    except HTTPException:
        raise
    except Exception as error:
        # No raw provider exception (URLs, addresses or payment details) escapes.
        logger.warning('Billing checkout pending: %s', type(error).__name__)
        raise HTTPException(503, {'error': 'billing_pending',
            'message': 'Billing is pending or unavailable. Try again to recover the same purchase; contact support if this persists.'}) from None


def portal(account_id):
    budget = Budget(REQUEST_SECONDS)
    try:
        live = _ready_mode()
        with store.transaction(account_id, budget) as (cur, account):
            if not account['stripe_customer_id']:
                raise HTTPException(400, 'No billing customer is associated with this account.')
            _bound(account, cur)
            catalog = evidence.canonical(cur, None, purchase=False)
        subscription = evidence.subscriptions(budget, account, live)
        return {'url': evidence.portal(budget, account, live, catalog, subscription,
                     os.getenv('WEB_BASE', 'https://trendyreports.io').rstrip('/'))}
    except HTTPException:
        raise
    except Exception as error:
        logger.warning('Billing management unavailable: %s', type(error).__name__)
        raise HTTPException(503, 'Billing management is temporarily unavailable; try again.') from None
