"""Counts-only LR-013 inventory, disposable PostgreSQL; never a production read."""
import uuid
from pathlib import Path
from test_billing_events_postgres import database,ACCOUNT,pytestmark

ROOT=Path(__file__).resolve().parents[3]


def test_external_sponsors_are_not_missing_selfserve_subscriptions(database):
    with database() as (conn,cur):
        cur.execute("ALTER TABLE accounts ADD account_type text DEFAULT 'REGULAR', ADD name text DEFAULT 'Fixture'")
        cur.execute("UPDATE accounts SET plan_slug='pro',stripe_customer_id=NULL")
        cur.execute("INSERT INTO plans(plan_slug,stripe_price_id,is_active) VALUES ('affiliate','price_legacy_affiliate',true)")
        for _ in range(10):
            cur.execute("""INSERT INTO accounts(id,plan_slug,account_type,stripe_customer_id)
                VALUES (%s,'affiliate','INDUSTRY_AFFILIATE',NULL)""",(uuid.uuid4(),))
        # An externally typed account WITH a Stripe identifier must not disappear.
        cur.execute("""INSERT INTO accounts(id,plan_slug,account_type,stripe_customer_id,stripe_subscription_id)
            VALUES (%s,'affiliate','INDUSTRY_AFFILIATE',NULL,'sub_observation')""",(uuid.uuid4(),))
        conn.commit()
        conn.read_only=True
        cur.execute((ROOT/'scripts/readonly/lr012_billing_state_inventory.sql').read_text())
        sets=[]
        while True:
            if cur.description:
                sets.append(([c.name for c in cur.description],cur.fetchall()))
            if not cur.nextset(): break
        summary=dict(zip(*next((cols,rows[0]) for cols,rows in sets
            if 'selfserve_plan_without_subscription' in cols)))
        assert summary['selfserve_plan_without_subscription']==1
        assert summary['external_plan_without_stripe_binding']==10
        assert summary['subscription_without_customer']==1
        cur.execute('SHOW transaction_read_only')
        assert cur.fetchone()[0]=='on'
        cur.execute((ROOT/'scripts/readonly/lr013_pro_without_subscription.sql').read_text())
        while not cur.description: assert cur.nextset()
        assert [c.name for c in cur.description]==['id','name']
        rows=cur.fetchall()
        assert [(str(r[0]),r[1]) for r in rows]==[(ACCOUNT,'Fixture')]
