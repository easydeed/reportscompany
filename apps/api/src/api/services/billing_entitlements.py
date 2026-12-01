"""LR-013: authoritative delinquency evidence; never start grace from receipt time."""
from collections.abc import Mapping
from .billing_envelope import _epoch, _text


def past_due_anchor(inventory, customer, subscription, live):
    invoices = inventory.get('_past_due_invoices')
    if not isinstance(invoices, Mapping) or invoices.get('has_more') is not False:
        return None, None, None, 'past_due_inventory_incomplete'
    rows = invoices.get('data')
    if not isinstance(rows, list) or not rows:
        return None, None, None, 'past_due_anchor_missing'
    anchors = []
    for invoice in rows:
        if not isinstance(invoice, Mapping):
            return None, None, None, 'past_due_invoice_invalid'
        parent = invoice.get('parent') or {}
        details = parent.get('subscription_details') or {} if isinstance(parent, Mapping) else {}
        modern = details.get('subscription') if isinstance(details, Mapping) else None
        legacy = invoice.get('subscription')
        refs = [r for r in (modern, legacy) if r is not None]
        ident = _text(invoice.get('id'))
        if (not ident or not ident.startswith('in_') or not refs or any(r != subscription for r in refs)
            or invoice.get('customer') != customer or invoice.get('livemode') is not live
            or invoice.get('status') != 'open' or type(invoice.get('amount_remaining')) is not int
            or invoice['amount_remaining'] <= 0):
            return None, None, None, 'past_due_invoice_mismatch'
        if invoice.get('collection_method') == 'send_invoice':
            since = _epoch(invoice.get('due_date'))
        elif invoice.get('collection_method') == 'charge_automatically' and invoice.get('attempted') is not True:
            continue  # A scheduled first attempt is not yet a delinquent invoice.
        elif invoice.get('collection_method') == 'charge_automatically':
            transitions = invoice.get('status_transitions') or {}
            since = _epoch(transitions.get('finalized_at')) if isinstance(transitions, Mapping) else None
        else:
            since = None
        if since is None:
            return None, None, None, 'past_due_anchor_missing'
        anchors.append((since, ident))
    if not anchors:
        return None, None, None, 'past_due_anchor_missing'
    since, ident = min(anchors)
    recovered = inventory.get('_previous_past_due_invoice')
    recovery = None
    if isinstance(recovered, Mapping):
        parent = recovered.get('parent') or {}
        details = parent.get('subscription_details') or {} if isinstance(parent,Mapping) else {}
        refs = [r for r in (recovered.get('subscription'),
                details.get('subscription') if isinstance(details, Mapping) else None) if r is not None]
        transitions = recovered.get('status_transitions') or {}
        paid_at = _epoch(transitions.get('paid_at')) if isinstance(transitions,Mapping) else None
        if (recovered.get('customer') == customer and recovered.get('livemode') is live
            and refs and all(r == subscription for r in refs) and recovered.get('status') == 'paid'
            and paid_at is not None and paid_at <= since):
            recovery = _text(recovered.get('id'))
    return since, ident, recovery, None


def persist_payment_state(cur, account_id, status, since=None, invoice=None, recovered=None):
    if status == 'past_due':
        # A later invoice, duplicate, replay or replacement while still delinquent
        # can only shorten the existing episode, unless its anchor invoice was
        # authoritatively paid before the new delinquency began.
        cur.execute("""UPDATE accounts SET
            billing_past_due_invoice = CASE WHEN billing_past_due_since IS NULL
                OR billing_past_due_invoice=%s OR to_timestamp(%s)<billing_past_due_since
                THEN %s ELSE billing_past_due_invoice END,
            billing_past_due_since = CASE WHEN billing_past_due_invoice=%s THEN to_timestamp(%s)
                ELSE LEAST(billing_past_due_since,to_timestamp(%s)) END
            WHERE id=%s::uuid""", (recovered,since,invoice,recovered,since,since,account_id))
    elif status in ('active','trialing','canceled'):
        cur.execute("""UPDATE accounts SET billing_past_due_since=NULL,billing_past_due_invoice=NULL
            WHERE id=%s::uuid""", (account_id,))
