"""Boundary evidence is independent of portal-link age or callback delivery."""
import time
import pytest

from api.services import billing_events as billing
from test_billing_events_postgres import ACCOUNT, database, query, envelope, pytestmark
from test_billing_reconciliation import provider, sub, process


def observe(monkeypatch, price, start, end):
    provider(monkeypatch, [sub(price=price, current_period_start=start, current_period_end=end)])


def test_midperiod_lower_price_preserves_higher_period_before_comparison(database, monkeypatch):
    now = int(time.time())
    query(database, "UPDATE plans SET market_reports_limit=1 WHERE plan_slug='starter' RETURNING plan_slug")
    observe(monkeypatch, 'price_pro', now-100, now+100)
    assert process(envelope('evt_high', 100))['state'] == 'processed'
    observe(monkeypatch, 'price_starter', now-100, now+100)
    assert process(envelope('evt_low', 200))['state'] == 'processed'
    assert process(envelope('evt_low_again', 300))['state'] == 'processed'
    assert query(database, 'SELECT plan_slug,plan_downgrade_to,extract(epoch FROM plan_downgrade_at)::bigint FROM accounts') == [
        ('pro', 'starter', now+100)]
    assert query(database, 'SELECT entitled_price_id,entitled_period_start FROM billing_subscription_periods') == [
        ('price_pro', now-100)]


@pytest.mark.parametrize('cause', ['missed_callback', 'old_portal_link', 'dashboard_change'])
def test_later_period_lower_price_applies_once_without_portal_evidence(database, monkeypatch, cause):
    now = int(time.time())
    query(database, "UPDATE plans SET market_reports_limit=1 WHERE plan_slug='starter' RETURNING plan_slug")
    observe(monkeypatch, 'price_pro', now-200, now-100)
    assert process(envelope('evt_high', 100))['state'] == 'processed'
    observe(monkeypatch, 'price_starter', now-100, now+100)
    assert process(envelope('evt_boundary', 200))['state'] == 'processed'
    assert process(envelope('evt_repeated', 300))['state'] == 'processed'
    assert query(database, 'SELECT plan_slug,plan_downgrade_at FROM accounts') == [('starter', None)]


def test_missing_period_evidence_holds_lower_price_without_guessing(database, monkeypatch):
    query(database, "UPDATE accounts SET plan_slug='pro' RETURNING id")
    query(database, "UPDATE plans SET market_reports_limit=1 WHERE plan_slug='starter' RETURNING plan_slug")
    provider(monkeypatch, [sub(price='price_starter')])
    assert process(envelope())['reason'] == 'period_evidence_missing'
    assert query(database, 'SELECT plan_slug,plan_downgrade_at FROM accounts') == [('pro', None)]


def test_legacy_alias_keeps_paying_subscriber_after_catalog_switch(database, monkeypatch):
    query(database, "INSERT INTO billing_price_aliases VALUES (false,'price_legacy','pro') RETURNING price_id")
    provider(monkeypatch, [sub(price='price_legacy')])
    assert process(envelope())['state'] == 'processed'
    assert query(database, 'SELECT plan_slug,billing_status FROM accounts') == [('pro', 'active')]
