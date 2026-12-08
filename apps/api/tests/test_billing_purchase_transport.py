"""Offline operation limits, portal policy and retirement of runtime env readers."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from api.services import billing_checkout_provider as transport
from api.services.billing_lock import Budget


def test_paginated_inventory_is_complete_and_bounded(monkeypatch):
    requests = []
    async def listing(params):
        requests.append(dict(params))
        return {'data': [{'id': 'sub_one' if len(requests)==1 else 'sub_two'}],
                'has_more': len(requests)==1}
    @asynccontextmanager
    async def client(seconds):
        yield SimpleNamespace(subscriptions=SimpleNamespace(list_async=listing))
    monkeypatch.setattr(transport.billing_provider, 'bounded_client', client)
    assert len(transport.call(Budget(), 'subscriptions', 'list', {'limit': 100})) == 2
    assert requests[1]['starting_after'] == 'sub_one'


def test_repeating_inventory_cursor_is_refused(monkeypatch):
    async def listing(params):
        return {'data': [{'id': 'sub_one'}], 'has_more': True}
    @asynccontextmanager
    async def client(seconds):
        yield SimpleNamespace(subscriptions=SimpleNamespace(list_async=listing))
    monkeypatch.setattr(transport.billing_provider, 'bounded_client', client)
    with pytest.raises(ValueError, match='inventory_incomplete'):
        transport.call(Budget(), 'subscriptions', 'list')


def test_checkout_mutation_shares_deadline_and_frozen_key(monkeypatch):
    seen = {}
    class HTTP:
        def __init__(self, **kwargs): pass
        async def close_async(self): seen['closed'] = True
    async def configure(client): pass
    async def create(params, options):
        seen.update(params=params, options=options)
        try:
            await asyncio.sleep(10)
        finally:
            seen['cancelled'] = True
    def client(*args, **kwargs):
        seen['retries'] = kwargs['max_network_retries']
        return SimpleNamespace(checkout=SimpleNamespace(sessions=SimpleNamespace(create_async=create)))
    monkeypatch.setattr(transport.billing_provider, 'configure', configure)
    monkeypatch.setattr(transport.billing_provider.stripe, 'HTTPXClient', HTTP)
    monkeypatch.setattr(transport.billing_provider.stripe, 'StripeClient', client)
    with pytest.raises(TimeoutError):
        transport.call(Budget(.05), 'checkout.sessions', 'create', {'customer': 'cus_fixture'}, key='fixed')
    assert seen['closed'] and seen['cancelled'] and seen['retries'] == 0
    assert seen['options'] == {'idempotency_key': 'fixed'}


def test_no_runtime_readers_of_retired_stripe_price_envs():
    root = Path(__file__).resolve().parents[3]
    retired = ('STRIPE_PRICE_' + 'PRO_MONTH', 'STRIPE_PRICE_' + 'TEAM_MONTH')
    for app in ('api/src', 'worker/src', 'web/app', 'web/lib'):
        for path in (root / 'apps' / app).rglob('*'):
            if path.suffix in ('.py', '.ts', '.tsx'):
                assert not any(name in path.read_text(encoding='utf-8') for name in retired), str(path)


def test_real_sdk_paths_and_idempotency_header_without_network(monkeypatch):
    import httpx
    requests = []
    async def configure(client):
        previous = client._client_async
        def reply(request):
            requests.append(request)
            return httpx.Response(200, json={'id': 'fixture', 'object': 'checkout.session'})
        client._client_async = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        await previous.aclose()
    monkeypatch.setattr(transport.billing_provider, 'configure', configure)
    monkeypatch.setattr(transport.billing_provider, 'STRIPE_SECRET_KEY', 'sk_test_offline')
    for resource, method, ident, path in [
        ('customers', 'create', None, '/v1/customers'),
        ('checkout.sessions', 'create', None, '/v1/checkout/sessions'),
        ('checkout.sessions', 'retrieve', 'cs_fixture', '/v1/checkout/sessions/cs_fixture'),
        ('checkout.sessions', 'expire', 'cs_fixture', '/v1/checkout/sessions/cs_fixture/expire'),
        ('billing_portal.configurations', 'retrieve', 'bpc_fixture', '/v1/billing_portal/configurations/bpc_fixture'),
        ('billing_portal.sessions', 'create', None, '/v1/billing_portal/sessions'),
    ]:
        assert transport.call(Budget(), resource, method, ident=ident, key='fixed')['id']=='fixture'
        assert requests[-1].url.path == path
        assert requests[-1].headers['Stripe-Version'] == '2025-10-29.clover'
        assert requests[-1].headers['Idempotency-Key'] == 'fixed'
