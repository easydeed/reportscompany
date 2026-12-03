"""LR-014 bounded checkout/portal operations over the LR-012 transport."""
import asyncio
import time
from urllib.parse import urlsplit

from . import billing_provider

MAX_PAGES = 10


async def _run(resource, method, params, ident, key, seconds):
    async with billing_provider.bounded_client(seconds) as client:
        target = client
        for part in resource.split('.'):
            target = getattr(target, part)
        options = {'idempotency_key': key} if key else {}
        call = getattr(target, method + '_async')
        if method == 'list':
            rows, query = [], dict(params)
            for _ in range(MAX_PAGES):
                page = await call(query)
                data = page.get('data')
                if not isinstance(data, list) or type(page.get('has_more')) is not bool:
                    raise ValueError('inventory_invalid')
                rows.extend(data)
                if not page['has_more']:
                    return rows
                if not data or not isinstance(data[-1].get('id'), str):
                    raise ValueError('inventory_incomplete')
                cursor = data[-1]['id']
                if query.get('starting_after') == cursor:
                    raise ValueError('inventory_incomplete')
                query['starting_after'] = cursor
            raise ValueError('inventory_incomplete')
        if ident:
            return await call(ident, params, options=options)
        return await call(params, options=options)


def call(budget, resource, method, params=None, *, ident=None, key=None):
    remaining = min(billing_provider.PROVIDER_SECONDS, budget.end - time.monotonic())
    if remaining <= 0:
        raise TimeoutError('billing_deadline')
    return asyncio.run(_run(resource, method, params or {}, ident, key, remaining))


def safe_url(value, host):
    try:
        url = urlsplit(value)
        return (url.scheme == 'https' and url.hostname == host and not url.username
                and not url.password and url.port in (None, 443))
    except (TypeError, ValueError):
        return False


def validate_price(price, expected, live, amount):
    if (price.get('id') != expected or price.get('livemode') is not live
            or price.get('active') is not True or price.get('currency') != 'usd'
            or price.get('unit_amount') != amount or price.get('type') != 'recurring'
            or price.get('recurring', {}).get('interval') != 'month'
            or price.get('recurring', {}).get('interval_count') != 1):
        raise ValueError('price_configuration_invalid')
    return price['product']


def validate_portal(config, ident, live, products):
    features = config.get('features') or {}
    update = features.get('subscription_update') or {}
    cancel = features.get('subscription_cancel') or {}
    rules = update.get('schedule_at_period_end', {}).get('conditions', [])
    allowed = {p.get('product'): set(p.get('prices', [])) for p in update.get('products', [])}
    if (config.get('id') != ident or config.get('active') is not True
            or config.get('livemode') is not live or config.get('application') is not None
            or update.get('enabled') is not True
            or set(update.get('default_allowed_updates', [])) != {'price'}
            or update.get('proration_behavior') != 'always_invoice'
            or rules != [{'type': 'decreasing_item_amount'}]
            or allowed != products or cancel.get('enabled') is not True
            or cancel.get('mode') != 'at_period_end'
            or features.get('payment_method_update', {}).get('enabled') is not True):
        raise ValueError('portal_configuration_invalid')
