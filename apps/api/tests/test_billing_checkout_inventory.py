"""Price-switch preflight counts only; fake GETs, no provider/account writes."""
from contextlib import contextmanager
import pytest
from scripts.readonly import lr014_price_inventory as inventory


@pytest.mark.parametrize('alias,price,unmapped,ambiguous', [
    ([], 'price_legacy', 1, 0),
    ([('price_legacy', 'pro')], 'price_legacy', 0, 0),
    ([(inventory.PLANNED['pro'], 'starter')], inventory.PLANNED['pro'], 1, 1),
])
def test_price_buckets_preserve_legacy_and_detect_conflicts(monkeypatch, alias, price, unmapped, ambiguous):
    statements = []
    class Cursor:
        def execute(self, statement, *args):
            statements.append(statement)
        def fetchone(self):
            return (True,)
        def fetchall(self):
            query = statements[-1]
            if 'FROM accounts' in query: return [('cus_fixture', 'sub_one')]
            if 'FROM plans' in query: return [('pro', 'price_legacy')]
            if 'FROM billing_price_aliases' in query: return alias
            raise AssertionError(query)
    @contextmanager
    def connection():
        yield None, Cursor()
    def call(budget, resource, method, params):
        assert method == 'list'
        if resource == 'subscriptions':
            return [{'id': sub, 'customer': 'cus_fixture', 'livemode': False,
                'status': 'active', 'items': {'has_more': False,
                    'data': [{'price': {'id': price}}]}} for sub in ('sub_one', 'sub_two')]
        assert resource == 'checkout.sessions'
        return [{'customer': 'cus_fixture', 'livemode': False} for _ in range(2)]
    monkeypatch.setattr(inventory, 'db_conn', connection)
    monkeypatch.setattr(inventory, 'call', call)
    monkeypatch.setattr(inventory, 'STRIPE_SECRET_KEY', 'sk_test_offline')
    result = inventory.inventory()
    assert statements[0] == 'SET TRANSACTION READ ONLY'
    assert result['unmapped_after_planned_switch'] == unmapped * 2
    assert result['ambiguous_price_mappings'] == ambiguous
    assert result['bound_accounts_by_current_price'] == {price: 1}
    assert result['customers_with_multiple_ongoing_subscriptions'] == 1
    assert result['customers_with_multiple_open_checkouts'] == 1
