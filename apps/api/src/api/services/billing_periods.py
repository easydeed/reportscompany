"""LR-014 authoritative item-period evidence, compared before overwriting."""


def previous(cur, snapshot, account_id):
    cur.execute("""SELECT customer_id,account_id::text,entitled_price_id,
        entitled_period_start,entitled_period_end FROM billing_subscription_periods
        WHERE livemode=%s AND subscription_id=%s""",
        (snapshot['livemode'], snapshot['subscription_id']))
    row = cur.fetchone()
    if row and row[:2] != (snapshot['customer_id'], account_id):
        raise ValueError('period_binding_mismatch')
    return row


def decrease_boundary(snapshot, old):
    start, end = snapshot.get('period_start'), snapshot.get('period_end')
    if type(start) is not int or type(end) is not int or end <= start or old is None:
        return None, 'period_evidence_missing'
    if start > old[3]:
        return None, None  # new period: the lower price is already effective
    if start == old[3]:
        return old[4], None
    return None, 'period_evidence_conflicting'


def record(cur, snapshot, account_id, old, deferred_lower):
    start, end = snapshot.get('period_start'), snapshot.get('period_end')
    if type(start) is not int or type(end) is not int or end <= start:
        return 'period_evidence_missing'
    entitled = old[2:] if deferred_lower and old else (snapshot['price_id'], start, end)
    cur.execute("""INSERT INTO billing_subscription_periods
        (livemode,subscription_id,account_id,customer_id,price_id,period_start,period_end,
         entitled_price_id,entitled_period_start,entitled_period_end)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (livemode,subscription_id) DO UPDATE SET
        price_id=EXCLUDED.price_id,period_start=EXCLUDED.period_start,period_end=EXCLUDED.period_end,
        entitled_price_id=EXCLUDED.entitled_price_id,
        entitled_period_start=EXCLUDED.entitled_period_start,
        entitled_period_end=EXCLUDED.entitled_period_end""",
        (snapshot['livemode'],snapshot['subscription_id'],account_id,snapshot['customer_id'],
         snapshot['price_id'],start,end,*entitled))
    return None


def complete_attempt(cur, snapshot, account_id, terminal):
    cur.execute("""UPDATE billing_checkout_attempts SET stage='complete',
        subscription_id=%s,updated_at=clock_timestamp()
        WHERE account_id=%s AND livemode=%s AND customer_id=%s
        AND stage NOT IN ('complete','expired','needs_review')
        AND (subscription_id=%s OR (subscription_id IS NULL AND NOT %s))""",
        (snapshot['subscription_id'],account_id,snapshot['livemode'],
         snapshot['customer_id'],snapshot['subscription_id'],terminal))
