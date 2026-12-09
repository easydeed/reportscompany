"""LR-026 §3.2 red tests: the e2e launcher refuses a target before connecting to it.

Each refusal test replaces the connect functions with ones that fail the test if
called, so "refused" means "nothing was attempted". The marker tests are kept
separate: they are the one bounded, read-only identity read an OWNED target
gets before any write, made against real PostgreSQL and a stand-in Redis.
"""
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "e2e"))
import targets  # noqa: E402
from targets import Run, TargetRefused  # noqa: E402


def no_connect(*a, **k):
    pytest.fail("a connection was attempted to a refused target")


RUN = Run(str(uuid.uuid4()), pg_port=15432, redis_port=16379)


# ── preflight: the launcher's own environment ───────────────────────────────

@pytest.mark.parametrize("env,named", [
    ({"DATABASE_URL": "postgresql://u:p@db.internal.example:5432/x"}, "DATABASE_URL"),
    ({"DATABASE_URL": "postgresql://u@10.0.0.5/x"}, "DATABASE_URL"),
    ({"TEST_DATABASE_URL": "postgresql://u@pg.render.com/x"}, "TEST_DATABASE_URL"),
    ({"REDIS_URL": "rediss://default:pw@redis.example:6379"}, "REDIS_URL"),
    ({"CELERY_BROKER_URL": "redis://cache.example:6379/0"}, "CELERY_BROKER_URL"),
    ({"PGHOST": "prod-db.example"}, "PGHOST"),
    ({"STRIPE_SECRET_KEY": "sk_live_" + "a" * 24}, "STRIPE_SECRET_KEY"),
    ({"ANYTHING": "rk_live_" + "b" * 24}, "ANYTHING"),
    ({"SENDGRID_API_KEY": "SG." + "c" * 22 + "." + "d" * 43}, "SENDGRID_API_KEY"),
    ({"TWILIO_ACCOUNT_SID": "AC" + "0123456789abcdef" * 2}, "TWILIO_ACCOUNT_SID"),
    ({"ENVIRONMENT": "production"}, "ENVIRONMENT"),
    ({"ENVIRONMENT": "staging"}, "ENVIRONMENT"),
    ({"ENVIRONMENT": "E2E"}, "ENVIRONMENT"),
    ({"ENVIRONMENT": "development"}, "ENVIRONMENT"),
])
def test_preflight_refuses_a_deployed_looking_shell(env, named):
    with pytest.raises(TargetRefused) as e:
        targets.preflight(env)
    assert named in str(e.value)
    for value in env.values():
        assert value not in str(e.value), "a value was echoed"


@pytest.mark.parametrize("env", [
    {},
    {"ENVIRONMENT": "e2e"},
    {"DATABASE_URL": "postgresql://postgres@127.0.0.1:5432/scratch", "REDIS_URL": "redis://localhost:6379/15"},
    {"STRIPE_SECRET_KEY": "sk_test_" + "a" * 24},
])
def test_preflight_accepts_a_local_shell(env):
    targets.preflight(env)


# ── the child environment is an allowlist ───────────────────────────────────

def test_child_env_drops_everything_not_allowlisted():
    parent = {"PATH": "/usr/bin", "HOME": "/home/x", "DATABASE_URL": "postgresql://u@127.0.0.1/other",
              "REDIS_URL": "redis://127.0.0.1:6379/0", "R2_ACCESS_KEY_ID": "k", "OPENAI_API_KEY": "o",
              "GOOGLE_MAPS_API_KEY": "g", "STRIPE_SECRET_KEY": "sk_test_x", "HTTPS_PROXY": "http://proxy:1",
              "CELERY_BROKER_URL": "redis://127.0.0.1:6379/1", "SENDGRID_API_KEY": "SG.x"}
    env = targets.child_env(parent, {"DATABASE_URL": RUN.dsn})
    assert env == {"PATH": "/usr/bin", "HOME": "/home/x", "DATABASE_URL": RUN.dsn}


def test_child_env_refuses_an_explicit_setting_that_leaves_loopback():
    with pytest.raises(TargetRefused):
        targets.child_env({}, {"REDIS_URL": "redis://cache.example:6379/0"})


# ── unowned targets: refused without connecting ─────────────────────────────

@pytest.mark.parametrize("dsn", [
    "postgresql://postgres@db.example:15432/market_reports",                 # elsewhere
    "postgresql://postgres@127.0.0.1:5432/market_reports",                   # loopback, not this run's port
    "postgresql://postgres@127.0.0.1:15432/postgres",                        # this run's server, other database
    "postgresql://postgres@localhost:15432/market_reports",                  # alias of the owned URL
    "postgresql://postgres@127.0.0.1:15432/market_reports?host=/var/run/postgresql",  # socket redirect
])
def test_unowned_database_refused_before_connecting(dsn):
    with pytest.raises(TargetRefused, match="not this run's own"):
        targets.verify_db(RUN, dsn, connect=no_connect)


@pytest.mark.parametrize("url", [
    "redis://cache.example:16379/0",
    "redis://127.0.0.1:6379/0",
    "redis://127.0.0.1:16379/15",
    "rediss://127.0.0.1:16379/0",
])
def test_unowned_redis_refused_before_connecting(url):
    with pytest.raises(TargetRefused, match="not this run's own"):
        targets.verify_redis(RUN, url, client_factory=no_connect)


# ── owned targets: the bounded marker read (real PostgreSQL) ────────────────

def scratch_admin(url, connect):
    """Admit TEST_DATABASE_URL, then connect ONLY with the canonical pinned DSN built
    from it. The original string is never passed to a driver (Codex, #346 P1)."""
    user, password, port, db = targets.admit_db_url(url)
    admin = targets.pinned_dsn(user, password, port, db)
    run = Run(str(uuid.uuid4()), pg_port=port, redis_port=16379,
              db_name=f"e2e_marker_{uuid.uuid4().hex[:12]}", user=user, password=password)
    return run, admin, connect(admin, autocommit=True)


@pytest.fixture
def owned_db():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        if os.environ.get("REQUIRE_DATABASE_TESTS") == "1":
            pytest.fail("TEST_DATABASE_URL is required")
        pytest.skip("TEST_DATABASE_URL not set")
    import psycopg
    run, admin, conn = scratch_admin(url, psycopg.connect)
    with conn:
        conn.execute(f"CREATE DATABASE {run.db_name}")
    try:
        yield run, psycopg
    finally:
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(f"DROP DATABASE {run.db_name}")


@pytest.mark.parametrize("url", [
    "postgresql://tester@127.0.0.1:15432/postgres?host=production.invalid&port=5432",  # Codex's repro
    "postgresql://tester@127.0.0.1:15432/postgres?hostaddr=10.0.0.5",
    "postgresql://tester@127.0.0.1:15432/postgres?service=prod",
    "postgresql://tester@127.0.0.1:15432/postgres?host=/var/run/postgresql",
    "postgresql://tester@127.0.0.1:15432/postgres?sslmode=disable",          # any query at all
    "postgresql://tester@127.0.0.1:15432,db.example:5432/postgres",           # several hosts
    "postgresql://tester@%2Fvar%2Frun%2Fpostgresql/postgres",                 # socket as host
    "postgresql://tester@/postgres",                                          # default socket
    "postgresql://tester@db.example:5432/postgres",
    "postgresql://tester@127.0.0.1:15432/a/b",
    "mysql://tester@127.0.0.1/postgres",
])
def test_the_scratch_fixture_refuses_a_redirectable_url_before_connecting(url):
    with pytest.raises(TargetRefused, match="nothing was connected"):
        scratch_admin(url, no_connect)


def test_the_pinned_dsn_ignores_a_redirecting_environment():
    dsn = targets.pinned_dsn("u", "p w", 15432, "market_reports")
    assert dsn == "postgresql://u:p%20w@127.0.0.1:15432/market_reports?hostaddr=127.0.0.1"
    assert RUN.dsn.endswith("?hostaddr=127.0.0.1") and RUN.admin_dsn.endswith("?hostaddr=127.0.0.1")


@pytest.mark.parametrize("env,named", [
    ({"DATABASE_URL": "postgresql://u@127.0.0.1:5432/x?host=db.example"}, "DATABASE_URL"),
    ({"TEST_DATABASE_URL": "postgresql://u@localhost/x?hostaddr=10.0.0.5"}, "TEST_DATABASE_URL"),
    ({"DATABASE_URL": "postgresql://u@127.0.0.1:5432,db.example:5432/x"}, "DATABASE_URL"),
    ({"PGHOSTADDR": "10.0.0.5"}, "PGHOSTADDR"),
])
def test_preflight_refuses_libpq_redirects(env, named):
    with pytest.raises(TargetRefused) as e:
        targets.preflight(env)
    assert named in str(e.value)


def test_owned_database_without_a_marker_is_refused(owned_db):
    run, _ = owned_db
    with pytest.raises(TargetRefused, match="no run marker"):
        targets.verify_db(run, run.dsn)


def test_owned_database_with_another_runs_marker_is_refused(owned_db):
    run, _ = owned_db
    other = Run(str(uuid.uuid4()), run.pg_port, run.redis_port, run.db_name, run.user, password=run.password)
    targets.write_db_marker(other)
    with pytest.raises(TargetRefused, match="does not match"):
        targets.verify_db(run, run.dsn)


def test_owned_database_with_this_runs_marker_passes_and_the_read_was_read_only(owned_db):
    run, psycopg = owned_db
    targets.write_db_marker(run)
    seen = {}

    def spy(dsn, **kw):
        seen.update(kw)
        return psycopg.connect(dsn, **kw)

    targets.verify_db(run, run.dsn, connect=spy)
    assert "default_transaction_read_only=on" in seen["options"]
    assert seen["connect_timeout"] <= 3


# ── owned Redis: the marker GET ─────────────────────────────────────────────

class FakeRedis:
    store = {}

    def __init__(self, url, **kw):
        self.kw = kw

    @classmethod
    def from_url(cls, url, **kw):
        return cls(url, **kw)

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, nx=False):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def close(self):
        pass


def test_owned_redis_marker(monkeypatch):
    FakeRedis.store = {}
    with pytest.raises(TargetRefused, match="marker missing"):
        targets.verify_redis(RUN, RUN.redis_url, client_factory=FakeRedis.from_url)
    targets.write_redis_marker(RUN, client_factory=FakeRedis.from_url)
    targets.verify_redis(RUN, RUN.redis_url, client_factory=FakeRedis.from_url)
    with pytest.raises(TargetRefused, match="already holds"):
        targets.write_redis_marker(Run(str(uuid.uuid4()), 15432, 16379), client_factory=FakeRedis.from_url)
    FakeRedis.store[RUN.redis_marker_key] = "someone-else"
    with pytest.raises(TargetRefused, match="does not match"):
        targets.verify_redis(RUN, RUN.redis_url, client_factory=FakeRedis.from_url)


def test_a_redirecting_PGHOSTADDR_does_not_move_the_owned_connection(owned_db, monkeypatch):
    """Real PostgreSQL: with PGHOSTADDR pointing at an unroutable address, the pinned
    DSN still reaches this run's own loopback server."""
    run, _ = owned_db
    targets.write_db_marker(run)
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.1")   # TEST-NET-1: never answers
    targets.verify_db(run, run.dsn)
