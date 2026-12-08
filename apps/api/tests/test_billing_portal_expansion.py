"""Real Stripe SDK contract: products are omitted unless explicitly expanded."""
from contextlib import asynccontextmanager
from urllib.parse import parse_qs

import httpx

from api.services import billing_provider, billing_purchase_evidence as evidence
from api.services.billing_lock import Budget


def test_portal_configuration_expands_allowed_products_over_real_sdk(monkeypatch):
    requests = []

    def reply(request):
        requests.append(request)
        if '/prices/' in request.url.path:
            price = request.url.path.rsplit('/', 1)[-1]
            return httpx.Response(200, json={'id': price, 'object': 'price',
                'product': 'prod_' + price, 'livemode': False, 'active': True,
                'currency': 'usd', 'unit_amount': 1900 if price == 'price_growth' else 2900,
                'type': 'recurring', 'recurring': {'interval': 'month', 'interval_count': 1}})
        update = {'enabled': True, 'default_allowed_updates': ['price'],
            'proration_behavior': 'always_invoice',
            'schedule_at_period_end': {'conditions': [{'type': 'decreasing_item_amount'}]}}
        if parse_qs(request.url.query.decode()).get('expand[0]') == ['features.subscription_update.products']:
            update['products'] = [{'product': 'prod_' + p, 'prices': [p]}
                                  for p in ('price_growth', 'price_plus')]
        return httpx.Response(200, json={'id': 'bpc_sandbox', 'object': 'billing_portal.configuration',
            'active': True, 'livemode': False, 'application': None,
            'features': {'subscription_update': update,
                'subscription_cancel': {'enabled': True, 'mode': 'at_period_end'},
                'payment_method_update': {'enabled': True}}})

    @asynccontextmanager
    async def client(seconds):
        import stripe
        transport = stripe.HTTPXClient(allow_sync_methods=False)
        previous = transport._client_async
        transport._client_async = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        await previous.aclose()
        try:
            yield stripe.StripeClient('sk_test_offline', stripe_version='2025-10-29.clover',
                                      max_network_retries=0, http_client=transport)
        finally:
            await transport.close_async()

    monkeypatch.setattr(billing_provider, 'bounded_client', client)
    monkeypatch.setenv('STRIPE_PORTAL_CONFIGURATION_ID', 'bpc_sandbox')
    assert evidence.configuration(Budget(), False,
        {'starter': 'price_growth', 'pro': 'price_plus'}) == 'bpc_sandbox'
    assert len(requests) == 3
    assert all(request.method == 'GET' for request in requests)
