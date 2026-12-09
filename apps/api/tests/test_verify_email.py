"""POST /v1/auth/verify-email against real PostgreSQL.

`email_verification_tokens.expires_at` is TIMESTAMPTZ, so psycopg returns an aware
datetime. The route compared it with the naive `datetime.utcnow()`, which raises
TypeError: every verification link answered 500 and the customer saw
"Verification Failed". Found by LR-026 J1 in the isolated stack. A fake database
cannot reproduce this, because the bug is the type the real driver returns.
"""
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

DB = os.environ.get("DATABASE_URL")
psycopg = pytest.importorskip("psycopg")


@pytest.fixture
def client():
    if not DB:
        if os.environ.get("REQUIRE_DATABASE_TESTS") == "1":
            pytest.fail("DATABASE_URL is required")
        pytest.skip("DATABASE_URL not set")
    from fastapi.testclient import TestClient
    from api.main import app
    return TestClient(app)


@pytest.fixture
def user():
    """A fresh unverified user on its own account; removed afterwards."""
    account, uid = str(uuid.uuid4()), str(uuid.uuid4())
    email = f"verify-{uid[:8]}@test-tenant.example.com"
    with psycopg.connect(DB, autocommit=True) as c:
        c.execute("INSERT INTO accounts (id, name, slug, account_type, plan_slug, status, is_active, created_at, updated_at) "
                  "VALUES (%s, 'Verify Test', %s, 'REGULAR', 'free', 'active', true, now(), now())",
                  (account, f"verify-{uid[:8]}"))
        c.execute("INSERT INTO users (id, account_id, email, password_hash, role, email_verified, is_active, created_at, updated_at) "
                  "VALUES (%s, %s, %s, 'x', 'OWNER', false, true, now(), now())", (uid, account, email))
    try:
        yield uid, email
    finally:
        with psycopg.connect(DB, autocommit=True) as c:
            c.execute("DELETE FROM email_verification_tokens WHERE user_id = %s", (uid,))
            c.execute("DELETE FROM users WHERE id = %s", (uid,))
            c.execute("DELETE FROM accounts WHERE id = %s", (account,))


def token_for(uid, email, expires_sql):
    token = uuid.uuid4().hex
    with psycopg.connect(DB, autocommit=True) as c:
        c.execute(f"INSERT INTO email_verification_tokens (user_id, email, token, expires_at) "
                  f"VALUES (%s, %s, %s, {expires_sql})", (uid, email, token))
    return token


def verified(uid):
    with psycopg.connect(DB, autocommit=True) as c:
        return c.execute("SELECT email_verified FROM users WHERE id = %s", (uid,)).fetchone()[0]


def test_a_valid_link_verifies_the_address(client, user):
    uid, email = user
    token = token_for(uid, email, "now() + interval '1 day'")
    r = client.post("/v1/auth/verify-email", json={"token": token})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert verified(uid) is True


def test_using_the_link_again_changes_nothing(client, user):
    uid, email = user
    token = token_for(uid, email, "now() + interval '1 day'")
    assert client.post("/v1/auth/verify-email", json={"token": token}).status_code == 200
    again = client.post("/v1/auth/verify-email", json={"token": token})
    assert again.status_code == 200
    assert again.json()["message"] == "Email already verified."


def test_an_expired_link_is_refused_and_verifies_nothing(client, user):
    uid, email = user
    token = token_for(uid, email, "now() - interval '1 minute'")
    r = client.post("/v1/auth/verify-email", json={"token": token})
    assert r.status_code == 400
    assert "expired" in r.json()["detail"].lower()
    assert verified(uid) is False


def test_an_unknown_link_is_refused(client, user):
    r = client.post("/v1/auth/verify-email", json={"token": uuid.uuid4().hex})
    assert r.status_code == 400
