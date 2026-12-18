"""LR-026 PR 2: vendor base-URL overrides and the seed-dev allowlist (design #339 §4, §5).

Overrides are honoured only under ENVIRONMENT exactly "e2e", only for a loopback
origin, and are refused at startup naming the variable. The wiring tests run the
real code in a child process against a local socket server that records what it
receives: no vendor client is mocked, and nothing leaves the machine.
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

API = Path(__file__).resolve().parents[1]
SRC = API / "src"
WORKER_COPY = API.parent / "worker" / "src" / "worker" / "vendor_endpoints.py"

from api import vendor_endpoints as ve  # noqa: E402
from api.vendor_endpoints import VendorOverrideRefused  # noqa: E402

NAMES = ("SENDGRID_API_URL", "TWILIO_API_BASE", "STRIPE_API_BASE", "RESEND_API_URL")
GOOD = "http://127.0.0.1:8025"


# ── The environment allowlist ────────────────────────────────────────────────

@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("environment", [
    None, "", "production", "staging", "development", "test", "E2E", "e2e ", " e2e", "e2e\n", "dev",
])
def test_override_refused_unless_environment_is_exactly_e2e(name, environment):
    env = {name: GOOD}
    if environment is not None:
        env["ENVIRONMENT"] = environment
    with pytest.raises(VendorOverrideRefused) as e:
        ve.resolve(env)
    assert str(e.value).startswith(f"{name} refused:")
    assert GOOD not in str(e.value)


# ── The endpoint allowlist (under e2e) ───────────────────────────────────────

@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("value", [
    "https://127.0.0.1:8025",            # TLS to a double is not a loopback origin we serve
    "http://127.0.0.2:8025",             # loopback range, but not the allowlisted literal
    "http://[::1]:8025",
    "http://api.stripe.com:80",
    "https://api.sendgrid.com",
    "http://127.0.0.1",                  # no explicit port
    "http://localhost",
    "http://127.0.0.1:0",
    "http://127.0.0.1:99999",
    "http://user:pw@127.0.0.1:8025",
    "http://127.0.0.1:8025@evil.example:80",
    "http://127.0.0.1.evil.example:8025",
    "http://localhost.:8025",
    "http://LOCALHOST:8025",
    "http://127.0.0.1:8025/v3/mail/send",
    "http://127.0.0.1:8025/?x=1",
    "http://127.0.0.1:8025/#f",
    "127.0.0.1:8025",
    "file:///etc/passwd",
    " http://127.0.0.1:8025",
])
def test_non_loopback_origin_refused_under_e2e(name, value):
    with pytest.raises(VendorOverrideRefused) as e:
        ve.resolve({"ENVIRONMENT": "e2e", name: value})
    assert str(e.value).startswith(f"{name} refused:")


@pytest.mark.parametrize("value", ["http://127.0.0.1:8025", "http://127.0.0.1:8025/", "http://localhost:8025"])
def test_loopback_origin_accepted_under_e2e_and_pinned_to_the_literal(value):
    got = ve.resolve({"ENVIRONMENT": "e2e", **{n: value for n in NAMES}})
    assert got == {n: "http://127.0.0.1:8025" for n in NAMES}


@pytest.mark.parametrize("environment", [None, "production", "staging", "e2e"])
def test_unset_or_empty_is_not_an_override(environment):
    env = {"SENDGRID_API_URL": ""}
    if environment is not None:
        env["ENVIRONMENT"] = environment
    assert ve.resolve(env) == {n: None for n in NAMES}


def test_the_api_and_worker_copies_are_identical():
    assert (SRC / "api" / "vendor_endpoints.py").read_bytes() == WORKER_COPY.read_bytes()


# ── Startup refuses, naming the variable ─────────────────────────────────────

def _child_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if k not in NAMES and k != "ENVIRONMENT" and not k.startswith(("STRIPE_", "SENDGRID_", "TWILIO_", "RESEND_"))}
    env.update(PYTHONPATH=str(SRC), **extra)
    return env


@pytest.mark.parametrize("environment,name,value", [
    ("production", "SENDGRID_API_URL", GOOD),
    ("production", "STRIPE_API_BASE", GOOD),
    ("staging", "TWILIO_API_BASE", GOOD),
    ("e2e", "STRIPE_API_BASE", "https://api.stripe.com"),
])
def test_api_refuses_to_start(environment, name, value):
    r = subprocess.run([sys.executable, "-c", "import api.main"], cwd=API, capture_output=True, text=True,
                       timeout=120, env=_child_env(ENVIRONMENT=environment, **{name: value}))
    assert r.returncode != 0, "the API imported with a refused vendor override"
    assert f"VendorOverrideRefused: {name} refused:" in r.stderr


def test_api_starts_without_overrides_in_production():
    r = subprocess.run([sys.executable, "-c", "import api.main"], cwd=API, capture_output=True, text=True,
                       timeout=120, env=_child_env(ENVIRONMENT="production"))
    assert r.returncode == 0, r.stderr[-2000:]


# ── Wiring: each call site reaches the double, over the real transport ──────

class Recorder(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):
                length = int(handler.headers.get("Content-Length") or 0)
                body = handler.rfile.read(length).decode("utf-8", "replace")
                self.seen.append((handler.path, body))
                path = handler.path
                if path.startswith("/v3/mail/send"):
                    status, payload = 202, b""
                elif path.startswith("/2010-04-01/"):
                    status, payload = 201, json.dumps({"sid": "SM" + "0" * 32, "status": "queued",
                                                       "to": "+15555550100"}).encode()
                elif path.startswith("/v1/customers"):
                    status, payload = 200, json.dumps({"id": "cus_e2e", "object": "customer",
                                                       "livemode": False}).encode()
                else:
                    status, payload = 404, b"{}"
                handler.send_response(status)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(payload)))
                handler.end_headers()
                handler.wfile.write(payload)

            def log_message(handler, *a):
                pass

        super().__init__(("127.0.0.1", 0), Handler)


@pytest.fixture
def recorder():
    server = Recorder()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


API_CALLS = r"""
import asyncio, json, os
from api.services import email, twilio_sms, billing_provider
from api.routes import branding_tools
svc = email.EmailService()
out = {
  "sync": svc.send_email_sync("a@test-tenant.example.com", "s", "<p>h</p>"),
  "async": asyncio.run(svc.send_email("b@test-tenant.example.com", "s", "<p>h</p>")),
  "branding_url": branding_tools.SENDGRID_API_URL,
  "sms": asyncio.run(twilio_sms.send_sms("+15555550100", "hello")),
  "customer": billing_provider.create_customer("c@test-tenant.example.com", "a1", "Acct"),
}
print(json.dumps(out))
"""

CREDS = dict(SENDGRID_API_KEY="SG.e2e-not-a-key", TWILIO_ACCOUNT_SID="AC" + "0" * 32,
             TWILIO_AUTH_TOKEN="e2e-not-a-token", TWILIO_PHONE_NUMBER="+15555550199",
             STRIPE_SECRET_KEY="sk_test_e2e_not_a_key")


def test_every_api_call_site_reaches_the_double(recorder):
    origin = f"http://127.0.0.1:{recorder.server_port}"
    r = subprocess.run([sys.executable, "-c", API_CALLS], cwd=API, capture_output=True, text=True, timeout=120,
                       env=_child_env(ENVIRONMENT="e2e", SENDGRID_API_URL=origin, TWILIO_API_BASE=origin,
                                      STRIPE_API_BASE=f"http://localhost:{recorder.server_port}", **CREDS))
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["sync"] == {"ok": True} and out["async"] == {"ok": True}
    assert out["branding_url"] == origin + "/v3/mail/send"
    assert out["sms"]["message_sid"].startswith("SM")
    assert out["customer"] == "cus_e2e"
    paths = [p for p, _ in recorder.seen]
    assert paths.count("/v3/mail/send") == 2
    assert f"/2010-04-01/Accounts/{CREDS['TWILIO_ACCOUNT_SID']}/Messages.json" in paths
    assert "/v1/customers" in paths
    assert len(paths) == 4, paths


def test_without_overrides_the_real_origins_are_unchanged():
    r = subprocess.run([sys.executable, "-c", (
        "import json\n"
        "from api.services import email, twilio_sms\n"
        "from api.routes import branding_tools\n"
        "from api import vendor_endpoints as ve\n"
        "print(json.dumps([email.SENDGRID_API_URL, branding_tools.SENDGRID_API_URL,"
        " twilio_sms.TWILIO_API_BASE, ve.override('STRIPE_API_BASE')]))\n")],
        cwd=API, capture_output=True, text=True, timeout=120, env=_child_env(ENVIRONMENT="production"))
    assert r.returncode == 0, r.stderr[-2000:]
    assert json.loads(r.stdout.strip().splitlines()[-1]) == [
        "https://api.sendgrid.com/v3/mail/send", "https://api.sendgrid.com/v3/mail/send",
        "https://api.twilio.com/2010-04-01", None]


def test_stripe_client_keeps_its_default_base_without_an_override(monkeypatch):
    import asyncio
    import stripe
    from api.services import billing_provider
    monkeypatch.setattr(ve, "_resolved", {n: None for n in NAMES})
    monkeypatch.setattr(billing_provider, "STRIPE_SECRET_KEY", "sk_test_e2e_not_a_key")
    seen = {}
    real = stripe.StripeClient.__init__

    def spy(self, *a, **kw):
        seen.update(kw)
        real(self, *a, **kw)

    monkeypatch.setattr(stripe.StripeClient, "__init__", spy)

    async def build():
        async with billing_provider.bounded_client() as client:
            return client

    asyncio.run(build())
    assert "base_addresses" not in seen


# ── seed-dev: an explicit allowlist (design §5) ─────────────────────────────

class _Conn:
    def __init__(self, calls):
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return self

    def execute(self, sql, params):
        self.calls.append(params[1])


@pytest.fixture
def seed_client(monkeypatch):
    from fastapi.testclient import TestClient
    from api.main import app
    from api.routes import auth
    calls = []
    monkeypatch.setattr(auth.psycopg, "connect", lambda *a, **k: _Conn(calls))
    return TestClient(app), auth, calls


BODY = {"account_id": "00000000-0000-0000-0000-000000000001", "email": "seed@test-tenant.example.com",
        "password": "e2e-seed-password-not-real", "name": "Seed"}


@pytest.mark.parametrize("environment", ["e2e", "staging", "production", "Production", "Development", "dev",
                                         "", "test ", "local"])
def test_seed_dev_is_closed_outside_development_and_test(seed_client, monkeypatch, environment):
    client, auth, calls = seed_client
    monkeypatch.setattr(auth.settings, "ENVIRONMENT", environment)
    r = client.post("/v1/auth/seed-dev", json=BODY)
    assert r.status_code == 404
    assert calls == [], "seed-dev reached the database"


@pytest.mark.parametrize("environment", ["development", "test"])
def test_seed_dev_stays_open_for_development_and_test(seed_client, monkeypatch, environment):
    client, auth, calls = seed_client
    monkeypatch.setattr(auth.settings, "ENVIRONMENT", environment)
    r = client.post("/v1/auth/seed-dev", json=BODY)
    assert r.status_code == 201
    assert calls == [BODY["email"]]
