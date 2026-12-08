"""LR-012 bounded authoritative reads. Only called in a worker thread or CLI."""
import asyncio
from collections.abc import Mapping
from contextlib import asynccontextmanager
import httpx
import stripe
from ..config.billing import STRIPE_SECRET_KEY
from .billing_envelope import normalize_verified_event, expected_live_mode, _epoch
from .billing_network import configure
from .. import vendor_endpoints

PROVIDER_SECONDS = 6


@asynccontextmanager
async def bounded_client(seconds=PROVIDER_SECONDS):
    """Shared transport for all billing operations, including checkout/portal."""
    transport = stripe.HTTPXClient(timeout=httpx.Timeout(2, connect=2, read=2, write=2, pool=1),
                                  allow_sync_methods=False)
    try:
        async with asyncio.timeout(max(0, seconds)):
            await configure(transport)
            # LR-026: a loopback Stripe double, honoured only under ENVIRONMENT=e2e.
            base = vendor_endpoints.override('STRIPE_API_BASE')
            client = stripe.StripeClient(STRIPE_SECRET_KEY, stripe_version='2025-10-29.clover',
                                         max_network_retries=0, http_client=transport,
                                         **({'base_addresses': {'api': base}} if base else {}))
            yield client
    finally:
        await transport.close_async()


async def _request(operation, params, previous_invoice=None):
    async with bounded_client(PROVIDER_SECONDS) as client:
        if operation == 'list':
            inventory = await client.subscriptions.list_async(params)
            rows = inventory.get('data') if isinstance(inventory, Mapping) else None
            pending = [s for s in rows if isinstance(s, Mapping) and s.get('status') == 'past_due'] if isinstance(rows, list) else []
            if len(pending) == 1 and inventory.get('has_more') is False:
                inventory['_past_due_invoices'] = await client.invoices.list_async({
                    'customer':params['customer'],'subscription':pending[0]['id'],
                    'status':'open','limit':10})
                invoices = inventory['_past_due_invoices']
                rows = invoices.get('data') if isinstance(invoices, Mapping) else None
                if previous_invoice and isinstance(rows, list) and not any(
                        isinstance(i, Mapping) and i.get('id') == previous_invoice for i in rows):
                    inventory['_previous_past_due_invoice'] = await client.invoices.retrieve_async(previous_invoice)
            return inventory
        return await client.customers.create_async(params, options={
            'idempotency_key': 'billing-customer:' + params['metadata']['account_id']})


def subscriptions(customer, live, previous_invoice=None):
    if expected_live_mode(STRIPE_SECRET_KEY) != live:
        raise ValueError('billing_mode_mismatch')
    return asyncio.run(_request('list', {'customer': customer, 'status': 'all', 'limit': 10}, previous_invoice))


def create_customer(email, account_id, account_name):
    result = asyncio.run(_request('create', {'email': email,
        'metadata': {'account_id': str(account_id), 'account_name': account_name}}))
    if not isinstance(result.get('id'), str) or not result['id'].startswith('cus_'):
        raise ValueError('invalid_customer_response')
    return result['id']


def choose_snapshot(inventory, e, current_subscription):
    """Return normalized allowlisted state or a deterministic review reason; never guess."""
    if not isinstance(inventory, Mapping):
        return None, 'subscription_inventory_incomplete'
    if inventory.get('has_more') is not False or not isinstance(inventory.get('data'), list):
        return None, 'subscription_inventory_incomplete'
    rows = inventory['data']
    if any(not isinstance(s, Mapping) for s in rows):
        return None, 'subscription_inventory_invalid'
    if any(s.get('customer') != e['customer_id'] or s.get('livemode') != e['livemode'] for s in rows):
        return None, 'provider_binding_mismatch'
    ongoing = [s for s in rows if s.get('status') not in ('canceled', 'incomplete_expired')]
    if len(ongoing) > 1:
        return None, 'multiple_subscriptions'
    selected = ongoing[0] if ongoing else next((s for s in rows
        if s.get('id') == (current_subscription or e['subscription_id'])), None)
    if selected is None:
        return None, 'subscription_missing'
    metadata = selected.get('metadata') or {}
    if not isinstance(metadata, Mapping):
        return None, 'provider_metadata_mismatch'
    if metadata.get('account_id') not in (None, e['account_id']):
        return None, 'provider_metadata_mismatch'
    # Inject only the already database-validated account binding; metadata alone never binds.
    obj = dict(selected); obj['metadata'] = {'account_id': e['account_id']}
    terminal = obj.get('status') == 'canceled'
    result = normalize_verified_event(dict(id=e['event_id'], created=e['created'],
        type='customer.subscription.deleted' if terminal else 'customer.subscription.updated',
        livemode=e['livemode'], data={'object': obj}), expected_live=e['livemode'])
    if result['reason']:
        return (result if result['subscription_id'] else None), result['reason']
    cancel = obj.get('cancel_at_period_end', False)
    if type(cancel) is not bool or (cancel and not result['period_end']):
        return result, 'period_shape_unsupported'
    # The modern portal can set cancel_at to the item boundary while leaving
    # the legacy boolean false. Persist that same approved period-end cutoff.
    if not terminal and obj.get('cancel_at') is not None:
        at = _epoch(obj['cancel_at'])
        if at is None or at != result['period_end']:
            return result, 'period_shape_unsupported'
        cancel = True
    result['cancel_at_period_end'] = cancel
    return result, None
