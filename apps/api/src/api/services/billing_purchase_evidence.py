"""Validated authoritative purchase evidence; no entitlement writes."""
import os
from collections.abc import Mapping

from ..config.billing import PRICE_ENV, validate_stripe_config
from .billing_checkout_provider import call, safe_url, validate_price, validate_portal
from .plan_lookup import get_plan_slug_for_stripe_price

STATUSES = {'active', 'trialing', 'past_due', 'unpaid', 'paused', 'incomplete',
            'canceled', 'incomplete_expired'}


def subscriptions(budget, account, live):
    rows = call(budget, 'subscriptions', 'list',
                {'customer': account['stripe_customer_id'], 'status': 'all', 'limit': 100})
    for row in rows:
        if (row.get('customer') != account['stripe_customer_id'] or row.get('livemode') is not live
                or row.get('metadata', {}).get('account_id') not in (None, account['id'])
                or row.get('status') not in STATUSES or not row.get('id', '').startswith('sub_')):
            raise ValueError('subscription_inventory_invalid')
    ongoing = [r for r in rows if r['status'] not in ('canceled', 'incomplete_expired')]
    if len(ongoing) > 1:
        raise ValueError('multiple_subscriptions')
    return ongoing[0] if ongoing else None


def session(budget, ident, account, live):
    obj = call(budget, 'checkout.sessions', 'retrieve', {'expand': ['line_items']}, ident=ident)
    items = obj.get('line_items') or {}
    rows = items.get('data')
    if (obj.get('id') != ident or obj.get('customer') != account['stripe_customer_id']
            or obj.get('livemode') is not live or obj.get('mode') != 'subscription'
            or obj.get('metadata', {}).get('account_id') != account['id']
            or obj.get('status') not in ('open', 'expired', 'complete')
            or type(obj.get('expires_at')) is not int
            or items.get('has_more') is not False or not isinstance(rows, list)
            or len(rows) != 1 or rows[0].get('quantity') != 1
            or not isinstance(rows[0].get('price'), Mapping)):
        raise ValueError('session_evidence_invalid')
    if obj['status'] == 'open' and not safe_url(obj.get('url'), 'checkout.stripe.com'):
        raise ValueError('session_url_invalid')
    return obj, rows[0]['price']['id']


def configuration(budget, live, catalog):
    ident = os.getenv('STRIPE_PORTAL_CONFIGURATION_ID', '')
    if not ident.startswith('bpc_'):
        raise ValueError('portal_configuration_missing')
    products = {}
    for slug, expected in catalog.items():
        price = call(budget, 'prices', 'retrieve', ident=expected)
        product = validate_price(price, expected, live, 1900 if slug == 'starter' else 2900)
        products.setdefault(product, set()).add(expected)
    config = call(budget, 'billing_portal.configurations', 'retrieve',
                  {'expand': ['features.subscription_update.products']}, ident=ident)
    validate_portal(config, ident, live, products)
    return ident


def portal(budget, account, live, catalog, subscription, base):
    ident = configuration(budget, live, catalog)
    # Until portal payment recovery has sandbox proof, use only the bound invoice.
    if subscription and subscription['status'] == 'incomplete':
        invoice_id = subscription.get('latest_invoice')
        if not isinstance(invoice_id, str) or not invoice_id.startswith('in_'):
            raise ValueError('incomplete_payment_pending')
        invoice = call(budget, 'invoices', 'retrieve', ident=invoice_id)
        parent = (invoice.get('parent') or {}).get('subscription_details') or {}
        if (invoice.get('id') != invoice_id or invoice.get('customer') != account['stripe_customer_id']
                or invoice.get('livemode') is not live
                or (invoice.get('subscription') or parent.get('subscription')) != subscription['id']
                or invoice.get('status') != 'open'
                or not safe_url(invoice.get('hosted_invoice_url'), 'invoice.stripe.com')):
            raise ValueError('incomplete_payment_pending')
        return invoice['hosted_invoice_url']
    result = call(budget, 'billing_portal.sessions', 'create', {
        'customer': account['stripe_customer_id'], 'configuration': ident,
        'return_url': base + '/app/settings/billing'})
    if not safe_url(result.get('url'), 'billing.stripe.com'):
        raise ValueError('portal_url_invalid')
    return result['url']


def canonical(cur, slug, *, purchase):
    cur.execute("SELECT plan_slug,stripe_price_id FROM plans WHERE is_active AND plan_slug IN ('starter','pro')")
    catalog = dict(cur.fetchall())
    if len(catalog) != 2 or any(not p or not p.startswith('price_') for p in catalog.values()):
        raise ValueError('catalog_not_ready')
    if purchase and (not validate_stripe_config()[0]
                     or any(os.getenv(PRICE_ENV[k]) != v for k, v in catalog.items())):
        raise ValueError('purchase_configuration_not_ready')
    if slug is not None and slug not in catalog:
        raise ValueError('plan_not_available')
    return catalog


def mapped_session(cur, obj, price, live):
    slug = get_plan_slug_for_stripe_price(cur, price, live=live)
    if not slug or obj.get('metadata', {}).get('plan_slug') != slug:
        raise ValueError('session_price_unmapped')
    return slug
