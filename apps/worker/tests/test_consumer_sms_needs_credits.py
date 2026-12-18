"""A text is sent only when the agent's account can pay for it (Jerry, 2026-12-11).

Owner decision: never a free text. When the credits are gone, the visitor's
report goes by email if the request has an address, and otherwise is recorded
as not sent, with the reason. The page and the API already steer visitors to
email at 0 credits; this is the worker's own check at send time, for credits
that run out after the request was accepted.

The debit still waits for proof that the text went out (LR-020), so a text
that is sending or held for review still holds its credit: a second request
cannot spend it too.

Red on main: process_consumer_report texted at 0 credits and floored the
balance at 0 (`GREATEST(sms_credits - 1, 0)`); two requests could share the
last credit.
"""
import threading
import uuid

import pytest

from test_consumer_failures_are_recorded import (  # noqa: F401  (fixtures)
    PHONE, _sent, _twilio, db, tasks,
)
from test_consumer_delivery_ownership import Resp, _in_thread

psycopg = pytest.importorskip("psycopg")
EMAIL = "visitor.credits@example.com"


@pytest.fixture
def account(db):
    """One agent's account with a chosen number of credits, and its reports."""
    tag = uuid.uuid4().hex[:8]
    acc, user = str(uuid.uuid4()), str(uuid.uuid4())
    made = []
    with psycopg.connect(db) as conn:
        conn.execute("INSERT INTO accounts (id, name, slug, account_type, plan_slug, sms_credits) "
                     "VALUES (%s, 'Credit Test', %s, 'REGULAR', 'free', 0)", (acc, f"credit-{tag}"))
        conn.execute("INSERT INTO users (id, account_id, email, first_name, last_name, phone) "
                     "VALUES (%s, %s, %s, 'Zoe', 'Noelle', '2135550100')", (user, acc, f"agent-{tag}@example.com"))

    class Account:
        id = acc
        agent_email = f"agent-{tag}@example.com"

        def agent_phone(self, phone):
            with psycopg.connect(db) as conn:
                conn.execute("UPDATE users SET phone = %s WHERE id = %s", (phone, user))

        def credits(self, n=None):
            with psycopg.connect(db) as conn:
                if n is not None:
                    conn.execute("UPDATE accounts SET sms_credits = %s WHERE id = %s", (n, acc))
                return conn.execute("SELECT sms_credits FROM accounts WHERE id = %s", (acc,)).fetchone()[0]

        def report(self, phone=PHONE, email=None):
            rid = str(uuid.uuid4())
            with psycopg.connect(db) as conn:
                conn.execute(
                    "INSERT INTO consumer_reports (id, agent_id, agent_code, consumer_phone, consumer_email, "
                    "consent_given, property_address, property_city, property_state, property_zip, "
                    "property_data, status, delivery_method) VALUES (%s, %s, 'CRED', %s, %s, TRUE, "
                    "'1358 5th Street', 'La Verne', 'CA', '91750', %s, 'pending', 'sms')",
                    (rid, user, phone, email,
                     '{"address": "1358 5th Street", "city": "La Verne", "state": "CA", "zip": "91750"}'))
            made.append(rid)
            return rid

    yield Account()
    with psycopg.connect(db) as conn:
        for rid in made:
            conn.execute("DELETE FROM sms_logs WHERE consumer_report_id = %s", (rid,))
            conn.execute("DELETE FROM email_log WHERE report_id = %s", (rid,))
            conn.execute("DELETE FROM consumer_reports WHERE id = %s", (rid,))
        conn.execute("DELETE FROM sms_logs WHERE account_id = %s", (acc,))
        conn.execute("DELETE FROM users WHERE id = %s", (user,))
        conn.execute("DELETE FROM accounts WHERE id = %s", (acc,))


@pytest.fixture
def resend(tasks, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test_not_a_real_key_123456")
    sent = []

    def post(url, **k):
        sent.append(k["json"]["to"][0])
        return Resp(200, f"em_{len(sent)}")
    monkeypatch.setattr(tasks.httpx, "post", post)
    return sent


def _state(db, rid):
    with psycopg.connect(db) as conn:
        return conn.execute("SELECT status, delivery_method, consumer_sms_sent_at IS NOT NULL, "
                            "consumer_email_sent_at IS NOT NULL, error_message "
                            "FROM consumer_reports WHERE id = %s", (rid,)).fetchone()


def _consumer_texts(fake):
    return [c for c in fake.calls if c.endswith(PHONE)]


def _run(tasks, rid):
    return tasks.process_consumer_report.apply(args=[rid]).get(propagate=False)


def test_no_credit_and_an_email_address_goes_by_email_and_spends_nothing(tasks, account, resend, db, monkeypatch):
    fake = _twilio(monkeypatch, _sent)
    rid = account.report(email=EMAIL)
    _run(tasks, rid)
    assert _consumer_texts(fake) == [], "a text was sent with no credit to pay for it"
    status, method, sms_at, email_at, _ = _state(db, rid)
    assert (status, method, sms_at, email_at) == ("sent", "email", False, True)
    assert resend == [EMAIL, account.agent_email], "the visitor, then the agent's notice"
    assert account.credits() == 0


def test_no_credit_and_no_email_address_is_not_sent_and_says_why(tasks, account, db, monkeypatch):
    fake = _twilio(monkeypatch, _sent)
    rid = account.report(email=None)
    result = _run(tasks, rid)
    assert _consumer_texts(fake) == []
    status, method, sms_at, email_at, error = _state(db, rid)
    assert status == "failed" and not sms_at and not email_at, (status, error)
    assert "no SMS credits" in error and "no email address" in error, error
    assert "retrying" not in error, "nothing to retry: no credit will appear by itself"
    assert result.get("ok") is False
    assert account.credits() == 0


def test_with_a_credit_the_text_is_sent_and_debited_once(tasks, account, db, monkeypatch):
    fake = _twilio(monkeypatch, _sent)
    account.credits(1)
    rid = account.report(email=EMAIL)
    _run(tasks, rid)
    assert len(_consumer_texts(fake)) == 1
    assert _state(db, rid)[:4] == ("sent", "sms", True, False)
    assert account.credits() == 0


def test_two_requests_racing_for_the_last_credit_send_one_text(tasks, account, resend, db, monkeypatch):
    fake = _twilio(monkeypatch, _sent)
    account.credits(1)
    first, second = account.report(email=EMAIL), account.report(email=EMAIL)
    real_claim = tasks.consumer_delivery.claim_sms
    barrier = threading.Barrier(2, timeout=30)

    def claim_together(*a, **k):
        barrier.wait()
        return real_claim(*a, **k)
    monkeypatch.setattr(tasks.consumer_delivery, "claim_sms", claim_together)
    a, ra = _in_thread("run-a", lambda: _run(tasks, first))
    b, rb = _in_thread("run-b", lambda: _run(tasks, second))
    a.join(60)
    b.join(60)
    assert "error" not in ra and "error" not in rb, (ra, rb)
    assert len(_consumer_texts(fake)) == 1, "the last credit paid for two texts"
    methods = sorted(_state(db, r)[1] for r in (first, second))
    assert methods == ["email", "sms"], methods
    assert all(_state(db, r)[0] == "sent" for r in (first, second))
    assert account.credits() == 0


def test_a_text_held_for_review_keeps_its_credit(tasks, account, resend, db, monkeypatch):
    """Its outcome is unknown, so it is not debited yet, but it may have gone out."""
    lost = _twilio(monkeypatch, lambda n, to: (_ for _ in ()).throw(TimeoutError("lost")))
    account.credits(1)
    held = account.report(email=EMAIL)
    _run(tasks, held)
    assert _state(db, held)[0] == "needs_review"
    assert account.credits() == 1, "no debit without proof (LR-020)"

    fake = _twilio(monkeypatch, _sent)
    rid = account.report(email=EMAIL)
    _run(tasks, rid)
    assert _consumer_texts(fake) == [], "the held text's credit was spent on another text"
    assert _state(db, rid)[:2] == ("sent", "email")
    assert len(lost.calls) == 1


# ── The agent's lead notice: a text with credits, an email without (0074) ────

def _agent(db, rid):
    with psycopg.connect(db) as conn:
        return conn.execute("SELECT agent_notify_status, agent_sms_sent_at IS NOT NULL, "
                            "agent_email_sent_at IS NOT NULL, agent_email_id, agent_notify_attempt_id "
                            "FROM consumer_reports WHERE id = %s", (rid,)).fetchone()


def test_with_no_credits_the_agent_is_told_by_email_and_nothing_is_texted(
        tasks, account, resend, db, monkeypatch):
    fake = _twilio(monkeypatch, _sent)
    rid = account.report(email=EMAIL)
    result = _run(tasks, rid)
    assert fake.calls == [], "a text went out from an account with no credits"
    assert resend == [EMAIL, account.agent_email], resend
    status, sms_at, email_at, email_id, _ = _agent(db, rid)
    assert (status, sms_at, email_at, email_id) == ("sent", False, True, "em_2")
    assert result.get("agent") == "sent"
    with psycopg.connect(db) as conn:
        conn.execute("SELECT set_config('app.current_account_id', %s, false)", (account.id,))
        journal = conn.execute("SELECT status, to_emails, idempotency_key FROM email_log "
                               "WHERE report_id = %s AND idempotency_key LIKE 'agent-lead:%%'", (rid,)).fetchall()
    assert [(j[0], j[1]) for j in journal] == [("sent", [account.agent_email])], journal
    assert account.credits() == 0


def test_with_credits_the_agent_is_still_texted(tasks, account, db, monkeypatch):
    fake = _twilio(monkeypatch, _sent)
    account.credits(2)
    rid = account.report()
    _run(tasks, rid)
    assert any(c.endswith("2135550100") for c in fake.calls), fake.calls
    status, sms_at, email_at, *_ = _agent(db, rid)
    assert (status, sms_at, email_at) == ("sent", True, False)
    assert account.credits() == 1, "the visitor's text spends one; the agent's text is free (LR-021)"


def test_an_agent_with_no_phone_and_no_credits_is_still_told(tasks, account, resend, db, monkeypatch):
    _twilio(monkeypatch, _sent)
    account.agent_phone(None)
    rid = account.report(email=EMAIL)
    _run(tasks, rid)
    assert account.agent_email in resend
    assert _agent(db, rid)[:3] == ("sent", False, True)


def test_an_unknown_agent_email_is_held_and_never_sent_again(tasks, account, db, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test_not_a_real_key_123456")
    _twilio(monkeypatch, _sent)
    sent = []

    def post(url, **k):
        to = k["json"]["to"][0]
        sent.append(to)
        if to == account.agent_email:
            raise TimeoutError("read timed out")
        return Resp(200, "em_visitor")
    monkeypatch.setattr(tasks.httpx, "post", post)
    rid = account.report(email=EMAIL)
    _run(tasks, rid)
    assert _agent(db, rid)[0] == "needs_review"
    tasks._notify_agent(rid)
    tasks.process_consumer_report.apply(args=[rid]).get(propagate=False)
    assert sent.count(account.agent_email) == 1, "an agent email that may have gone out was sent again"


def test_an_operator_records_a_held_agent_email_as_sent(tasks, account, db, monkeypatch):
    from worker import consumer_delivery
    monkeypatch.setenv("RESEND_API_KEY", "re_test_not_a_real_key_123456")
    _twilio(monkeypatch, _sent)

    def post(url, **k):
        if k["json"]["to"][0] == account.agent_email:
            raise TimeoutError("read timed out")
        return Resp(200, "em_visitor")
    monkeypatch.setattr(tasks.httpx, "post", post)
    rid = account.report(email=EMAIL)
    _run(tasks, rid)
    attempt = _agent(db, rid)[4]
    with psycopg.connect(db, autocommit=True) as conn:
        consumer_delivery.resolve_sent(conn, rid, stage="agent", attempt_id=attempt,
                                       provider_id="em_found", evidence="Resend log shows delivered",
                                       operator="ops")
    status, sms_at, email_at, email_id, _ = _agent(db, rid)
    assert (status, sms_at, email_at, email_id) == ("sent", False, True, "em_found")


def test_the_monitor_sees_an_email_notice_that_never_started(tasks, account, db):
    """The homeowner got the report, then the run died before the agent's notice
    was claimed. A text needs a phone, so the monitor only watched agents with
    one; an agent with no credits is told by email and may have no phone."""
    from worker import ops_signals
    account.agent_phone(None)
    rid = account.report(email=EMAIL)
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("UPDATE consumer_reports SET status = 'sent', delivery_method = 'email', "
                     "consumer_email_sent_at = NOW() - interval '2 hours' WHERE id = %s", (rid,))
        flagged = ops_signals.consumer_delivery_stuck(conn.cursor()).identities
    assert f"consumer:{rid}" in flagged, flagged


# ── The agent's emailed notice reaches the e2e Resend double (Codex, #351) ──

def test_the_agent_email_reaches_the_resend_double(tasks, account, db, monkeypatch):
    """Under the e2e override both Resend sends (the visitor's report and the
    agent's notice) go to the local double; nothing is allowed anywhere else, so
    a send that still named the real host fails here instead of leaving."""
    import json as _json
    import httpx as _httpx
    from test_worker_vendor_endpoints import Recorder
    from worker import vendor_endpoints
    server = Recorder()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        monkeypatch.setattr(vendor_endpoints, "_resolved",
                            {**{n: None for n in vendor_endpoints.DEFAULTS}, "RESEND_API_URL": origin})
        monkeypatch.setenv("RESEND_API_KEY", "re_e2e_not_a_key")
        real_post = _httpx.post

        def only_the_double(url, **k):
            assert url.startswith(origin), f"a Resend send left for {url}"
            return real_post(url, **k)
        monkeypatch.setattr(tasks.httpx, "post", only_the_double)
        _twilio(monkeypatch, _sent)
        rid = account.report(email=EMAIL)
        _run(tasks, rid)
        sent = [(p, _json.loads(b)) for p, b in server.seen]
        assert [p for p, _ in sent] == ["/emails", "/emails"], sent
        assert [b["to"] for _, b in sent] == [[EMAIL], [account.agent_email]]
        status, sms_at, email_at, email_id, _ = _agent(db, rid)
        assert (status, sms_at, email_at, email_id) == ("sent", False, True, "re_e2e")
    finally:
        server.shutdown()
        server.server_close()
