"""Read-only live provider price buckets; no identities, emails or provider writes.

Set DATABASE_URL and STRIPE_SECRET_KEY securely. This script never loads a .env
or prints credentials. It works before 0073 and repeats after Jerry's catalog
switch. All provider access is bounded GET/list; incomplete inventory fails closed.
"""
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps/api/src'))
from api.db import db_conn
from api.config.billing import STRIPE_SECRET_KEY
from api.services.billing_envelope import expected_live_mode
from api.services.billing_lock import Budget
from api.services.billing_checkout_provider import call

PLANNED = {'starter': 'price_1UddpFBa27XowvTp6siwCZ3Q',
           'pro': 'price_1UddpaBa27XowvTpqu8acKJP'}


def inventory():
    mode = expected_live_mode(STRIPE_SECRET_KEY)
    if mode is None:
        raise ValueError('Stripe mode unavailable')
    with db_conn() as (_, cur):
        cur.execute('SET TRANSACTION READ ONLY')
        cur.execute("SET LOCAL app.current_user_role='ADMIN'")
        cur.execute('SET LOCAL row_security=off')
        cur.execute("SET LOCAL statement_timeout='5s'")
        cur.execute('SELECT stripe_customer_id,stripe_subscription_id FROM accounts '
                    'WHERE stripe_customer_id IS NOT NULL OR stripe_subscription_id IS NOT NULL')
        bindings = cur.fetchall()
        cur.execute("SELECT plan_slug,stripe_price_id FROM plans WHERE plan_slug IN ('starter','pro')")
        current = dict(cur.fetchall())
        cur.execute("SELECT to_regclass('billing_price_aliases') IS NOT NULL")
        aliases = []
        if cur.fetchone()[0]:
            cur.execute('SELECT price_id,plan_slug FROM billing_price_aliases WHERE livemode=%s', (mode,))
            aliases = cur.fetchall()
    budget = Budget(60)
    rows = call(budget, 'subscriptions', 'list', {'status': 'all', 'limit': 100})
    sessions = call(budget, 'checkout.sessions', 'list', {'status': 'open', 'limit': 100})
    if any(s.get('livemode') is not mode for s in sessions):
        raise ValueError('Session inventory mode mismatch')
    ongoing_counts = Counter(s.get('customer') for s in rows
        if s.get('status') not in ('canceled','incomplete_expired'))
    checkout_counts = Counter(s.get('customer') for s in sessions)
    counts, accounts = Counter(), Counter()
    lookup, unknown = {}, 0
    for sub in rows:
        if sub.get('livemode') is not mode:
            raise ValueError('Inventory mode mismatch')
        items = sub.get('items') or {}
        data = items.get('data') or []
        if len(data) != 1 or items.get('has_more') is True:
            unknown += 1
            continue
        price = data[0].get('price', {}).get('id')
        if not isinstance(price, str):
            raise ValueError('Inventory price invalid')
        counts[(price, sub['status'])] += 1
        lookup[sub['id']] = (sub.get('customer'), price)
    unmatched = 0
    for customer, sub_id in bindings:
        found = lookup.get(sub_id)
        if found and found[0] == customer:
            accounts[found[1]] += 1
        else:
            unmatched += 1
    mappings = {price: {slug} for slug, price in PLANNED.items()}
    for price, slug in aliases:
        mappings.setdefault(price, set()).add(slug)
    ambiguous = {price for price, slugs in mappings.items()
                 if len(slugs) != 1 or not slugs <= PLANNED.keys()}
    mapped = mappings.keys() - ambiguous
    return {'livemode': mode, 'current_catalog': current, 'planned_catalog': PLANNED,
        'subscriptions_by_price_status': [{'price_id': p, 'status': s, 'subscriptions': n}
            for (p, s), n in sorted(counts.items())],
        'bound_accounts_by_current_price': dict(sorted(accounts.items())),
        'noncanonical_subscriptions': sum(n for (p, s), n in counts.items()
            if p not in PLANNED.values() and s not in ('canceled','incomplete_expired')),
        'unmapped_after_planned_switch': sum(n for (p, s), n in counts.items()
            if p not in mapped and s not in ('canceled','incomplete_expired')),
        'unmatched_bound_accounts': unmatched, 'unsupported_item_shapes': unknown,
        'ambiguous_price_mappings': len(ambiguous),
        'customers_with_multiple_ongoing_subscriptions': sum(n > 1 for n in ongoing_counts.values()),
        'customers_with_multiple_open_checkouts': sum(n > 1 for n in checkout_counts.values()),
        'open_checkout_sessions': len(sessions)}


if __name__ == '__main__':
    try:
        print(json.dumps(inventory(), indent=2))
    except Exception:
        print('STOP: read-only inventory incomplete; no changes made.', file=sys.stderr)
        raise SystemExit(1) from None
