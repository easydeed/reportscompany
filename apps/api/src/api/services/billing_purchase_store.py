"""Tenant-derived durable purchase transitions. No provider calls in this module."""
from contextlib import contextmanager
from uuid import uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from ..db import db_conn, set_rls, fetchone_dict
from ..config.billing import checkout_available
from .billing_lock import lock_account, BudgetCursor

KEY_SECONDS = 23 * 3600


@contextmanager
def transaction(account_id, budget):
    with db_conn() as (conn, raw):
        budget.limit(raw)
        set_rls(raw, account_id)
        lock_account(raw, account_id)
        cur = BudgetCursor(raw, budget)
        cur.execute('SELECT id::text,name,account_type,sponsor_account_id,stripe_customer_id,'
                    'stripe_subscription_id FROM accounts WHERE id=%s::uuid', (account_id,))
        account = fetchone_dict(cur)
        if not account:
            raise HTTPException(404, 'Account not found')
        if account['account_type'] != 'REGULAR':
            raise HTTPException(400, {'error': 'invalid_account_type',
                                     'message': 'This account uses managed billing.'})
        yield cur, account
        budget.limit(raw)


def eligible(account):
    if not checkout_available(account['account_type'], account['sponsor_account_id']):
        raise HTTPException(403, {'error': 'sponsored_checkout_paused',
            'message': "Upgrades aren't available on sponsored accounts right now."})


def current(cur, account_id):
    cur.execute("""SELECT *, extract(epoch FROM clock_timestamp()-operation_started_at) AS age
        FROM billing_checkout_attempts WHERE account_id=%s::uuid
        AND stage NOT IN ('complete','expired')""", (account_id,))
    return fetchone_dict(cur)


def new(cur, account, live, plan, price):
    params = {}
    if not account['stripe_customer_id']:
        cur.execute('SELECT email FROM users WHERE account_id=%s::uuid ORDER BY id LIMIT 1',
                    (account['id'],))
        user = cur.fetchone()
        if not user:
            raise HTTPException(400, 'No user found for this account')
        params = {'email': user[0], 'metadata': {'account_id': account['id'],
                                               'account_name': account['name']}}
    stage = 'session_pending' if account['stripe_customer_id'] else 'customer_pending'
    cur.execute("""INSERT INTO billing_checkout_attempts
        (id,account_id,livemode,plan_slug,price_id,stage,customer_id,customer_params)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *,0 AS age""",
        (str(uuid4()), account['id'], live, plan, price, stage,
         account['stripe_customer_id'], Jsonb(params)))
    return fetchone_dict(cur)


def review(account_id, attempt_id, reason, budget):
    with transaction(account_id, budget) as (cur, _):
        cur.execute("""UPDATE billing_checkout_attempts SET stage='needs_review',reason=%s,
            updated_at=clock_timestamp() WHERE account_id=%s AND id=%s
            AND stage NOT IN ('complete','expired')""", (reason, account_id, attempt_id))


def transition(cur, attempt, stage, **values):
    allowed = {'customer_id', 'session_id', 'subscription_id', 'session_url', 'expires_at',
               'session_params', 'customer_params', 'operation_started_at', 'reason'}
    if not values.keys() <= allowed:
        raise ValueError('invalid_journal_field')
    # Column names come only from the fixed allowlist, never a request.
    columns = ','.join(f'{k}=%s' for k in values)
    params = [Jsonb(v) if k in ('session_params','customer_params') else v for k, v in values.items()]
    cur.execute(f"""UPDATE billing_checkout_attempts SET stage=%s,updated_at=clock_timestamp()
        {',' + columns if columns else ''} WHERE id=%s AND account_id=%s AND stage=%s""",
        [stage, *params, attempt['id'], attempt['account_id'], attempt['stage']])
    if cur.rowcount != 1:
        raise HTTPException(409, 'Purchase changed; retry to recover its current state.')


def checked(cur, account, original):
    attempt = current(cur, account['id'])
    if (not attempt or attempt['id'] != original['id']
            or account['stripe_customer_id'] != attempt['customer_id']):
        raise HTTPException(409, 'Billing binding changed; retry to recover.')
    return attempt


def freeze_session(cur, attempt, base):
    if attempt['session_params'] is None:
        params = {'mode': 'subscription', 'customer': attempt['customer_id'],
            'line_items': [{'price': attempt['price_id'], 'quantity': 1}],
            'success_url': base + '/app/settings/billing?checkout=success',
            'cancel_url': base + '/app/settings/billing?checkout=cancelled',
            'metadata': {'account_id': str(attempt['account_id']),
                         'plan_slug': attempt['plan_slug']},
            'subscription_data': {'metadata': {'account_id': str(attempt['account_id']),
                                              'plan_slug': attempt['plan_slug']}}}
        transition(cur, attempt, 'session_pending', session_params=params)
        attempt['session_params'] = params
    return attempt
