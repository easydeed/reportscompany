"""The Home Value Page offers a text only while the agent has SMS credits (Jerry, 2026-12-11).

Owner decision: with no credits the text option is hidden and the visitor gets
email only; a request that reaches the API as a text when the credits are gone
falls back to email, and nothing is ever texted for free.

Red on main: GET /v1/cma/{code} says nothing about texting, and a text request
for an agent with 0 credits is accepted as a text (the worker then sends it and
floors the balance at 0).
"""
import os
import uuid

import pytest

DB_URL = os.getenv("DATABASE_URL")
psycopg = pytest.importorskip("psycopg", reason="psycopg is required for integration tests")


@pytest.fixture
def agent_with():
    if not DB_URL:
        if os.getenv("GITHUB_ACTIONS"):
            pytest.fail("DATABASE_URL is not set in CI; this test must not skip there")
        pytest.skip("Set DATABASE_URL to run the SMS credit tests")
    made = []

    def make(credits):
        tag = uuid.uuid4().hex[:8]
        account, user, code = str(uuid.uuid4()), str(uuid.uuid4()), f"s{tag}"[:8]
        with psycopg.connect(DB_URL) as conn:
            conn.execute("INSERT INTO accounts (id, name, slug, account_type, plan_slug, sms_credits) "
                         "VALUES (%s, 'SMS Credit Test', %s, 'REGULAR', 'free', %s)",
                         (account, f"smscredit-{tag}", credits))
            conn.execute("INSERT INTO users (id, account_id, email, first_name, last_name, agent_code) "
                         "VALUES (%s, %s, %s, 'Dana', 'Ortiz', %s)",
                         (user, account, f"agent-{tag}@example.com", code))
        made.append((account, user))
        return {"account": account, "user": user, "code": code}

    yield make
    with psycopg.connect(DB_URL) as conn:
        for account, user in made:
            conn.execute("DELETE FROM leads WHERE account_id = %s", (account,))
            conn.execute("DELETE FROM consumer_reports WHERE agent_id = %s", (user,))
            conn.execute("DELETE FROM users WHERE id = %s", (user,))
            conn.execute("DELETE FROM accounts WHERE id = %s", (account,))


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient
    from api.main import app
    # Each request a different visitor address: the page rate-limits per IP.
    return TestClient(app, raise_server_exceptions=False, client=("198.51.100.8", 50000))


def _request(client, code, monkeypatch, **extra):
    from celery import Celery
    queued = []
    # On the class: `celery.current_app` is a proxy, and whichever app the route
    # resolves is the one that would send.
    monkeypatch.setattr(Celery, "send_task", lambda self, name, args=None, **k: queued.append((name, args)))
    body = {"phone": "6265550199", "delivery_method": "sms", "consent_given": True,
            "consent_text": "I agree to receive my report and to be contacted by Dana Ortiz about my property.",
            "property_apn": "8381-021-001", "property_fips": "06037", "property_address": "1358 5th Street",
            "property_city": "La Verne", "property_state": "CA", "property_zip": "91750", **extra}
    return client.post(f"/v1/cma/{code}/request", json=body), queued


def _rows(agent):
    with psycopg.connect(DB_URL) as conn:
        reports = conn.execute("SELECT delivery_method, consumer_phone, consumer_email FROM consumer_reports "
                               "WHERE agent_id = %s", (agent["user"],)).fetchall()
        leads = conn.execute("SELECT count(*) FROM leads WHERE account_id = %s", (agent["account"],)).fetchone()[0]
    return reports, leads


def test_the_page_is_told_texting_is_available_only_with_credits(client, agent_with):
    assert client.get(f"/v1/cma/{agent_with(3)['code']}").json()["sms_available"] is True
    assert client.get(f"/v1/cma/{agent_with(0)['code']}").json()["sms_available"] is False


def test_a_text_request_with_no_credits_and_no_email_is_refused_and_nothing_is_stored(
        client, agent_with, monkeypatch):
    agent = agent_with(0)
    r, queued = _request(client, agent["code"], monkeypatch)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "sms_unavailable", detail
    assert "email" in detail["message"].lower(), detail
    assert _rows(agent) == ([], 0), "a request the page must redo by email was stored"
    assert queued == [], "nothing may be queued for a text that cannot be paid for"


def test_a_text_request_with_no_credits_but_an_email_goes_by_email(client, agent_with, monkeypatch):
    agent = agent_with(0)
    r, queued = _request(client, agent["code"], monkeypatch, email="visitor@example.com")
    assert r.status_code == 200, r.text
    assert "email" in r.json()["message"].lower(), r.json()
    reports, leads = _rows(agent)
    assert [m for m, *_ in reports] == ["email"], reports
    assert leads == 1 and len(queued) == 1


def test_a_text_request_with_credits_is_still_a_text(client, agent_with, monkeypatch):
    agent = agent_with(2)
    r, _ = _request(client, agent["code"], monkeypatch)
    assert r.status_code == 200, r.text
    reports, leads = _rows(agent)
    assert [m for m, *_ in reports] == ["sms"] and leads == 1
