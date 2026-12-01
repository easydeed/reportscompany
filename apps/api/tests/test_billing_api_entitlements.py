"""Real authenticated usage response, local PostgreSQL, no Stripe requests."""
import pytest

from test_sponsored_checkout_paused import DB, account, client, psycopg, pytestmark


@pytest.mark.parametrize('status,age,expected,grace', [
    ('active', None, 'pro', False), ('trialing', None, 'pro', False),
    ('paused', None, 'free', False), ('incomplete_expired', None, 'free', False),
    ('incomplete', None, 'free', False), ('unpaid', None, 'free', False),
    ('past_due', 604740, 'pro', True), ('past_due', 604860, 'free', False),
])
def test_usage_response_matches_effective_access(client, account, monkeypatch, status, age, expected, grace):
    from api.routes import account as routes
    monkeypatch.setattr(routes, 'get_plan_catalog', lambda cur: {})
    aid, auth = account(plan='pro')
    with psycopg.connect(DB) as conn:
        conn.execute("""UPDATE accounts SET stripe_customer_id='cus_offline',
            stripe_subscription_id='sub_offline',billing_status=%s,
            billing_past_due_since=CASE WHEN %s::int IS NULL THEN NULL
                ELSE now()-%s * interval '1 second' END WHERE id=%s""", (status, age, age, aid))
    response = client.get('/v1/account/plan-usage', headers=auth)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['account']['billing_status'] == status
    assert data['account']['plan_slug'] == data['plan']['plan_slug'] == expected
    assert data['account']['has_stripe_customer'] is True
    assert data['account']['in_past_due_grace'] is grace
    assert (data['account']['past_due_grace_until'] is not None) == (age is not None)
    with psycopg.connect(DB) as conn:
        assert conn.execute('SELECT plan_slug FROM accounts WHERE id=%s', (aid,)).fetchone() == ('pro',)
