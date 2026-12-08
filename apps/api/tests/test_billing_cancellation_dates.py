"""Modern portal cancellation carries cancel_at without cancel_at_period_end."""
import time
import pytest

from test_billing_events_postgres import database, envelope, query, pytestmark
from test_billing_reconciliation import provider, process, sub


def modern_subscription(end, **changes):
    value = sub(cancel_at_period_end=False, cancel_at=None, **changes)
    value.pop('current_period_start')
    value.pop('current_period_end')
    value['items']['data'][0].update(current_period_start=end-3600, current_period_end=end)
    return value


def test_explicit_period_end_cancellation_persists_cutoff_without_terminal_callback(database, monkeypatch):
    end = int(time.time()) + 3600
    current = modern_subscription(end)
    provider(monkeypatch, [current])
    assert process(envelope('evt_basis', created=100))['state'] == 'processed'
    current['cancel_at'] = end
    assert process(envelope('evt_cancel', created=200))['state'] == 'processed'
    assert query(database, 'SELECT plan_slug,plan_downgrade_to,extract(epoch FROM plan_downgrade_at)::bigint FROM accounts') == [('pro', 'free', end)]
    assert query(database, 'SELECT effective_account_plan(a) FROM accounts a') == [('pro',)]
    # Model elapsed app time without a deletion callback, only in this fixture.
    query(database, "UPDATE accounts SET plan_downgrade_at=now()-interval '1 second' RETURNING id")
    assert query(database, 'SELECT effective_account_plan(a) FROM accounts a') == [('free',)]
    assert query(database, 'SELECT plan_slug,billing_status FROM accounts') == [('pro', 'active')]


@pytest.mark.parametrize('bad', [True, '1234', 0, 'off_boundary'])
def test_unsupported_explicit_cancellation_does_not_grant_access(database, monkeypatch, bad):
    end = int(time.time()) + 3600
    current = modern_subscription(end)
    current['cancel_at'] = end-1 if bad == 'off_boundary' else bad
    provider(monkeypatch, [current])
    assert process(envelope()) == {'state': 'quarantined', 'reason': 'period_shape_unsupported'}
    assert query(database, 'SELECT plan_slug,plan_downgrade_at FROM accounts') == [('free', None)]
