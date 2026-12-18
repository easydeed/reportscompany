"""LR-026 PR 2: the worker's SendGrid and Twilio overrides (design #339 §4).

The guard table itself is tested in apps/api/tests/test_vendor_endpoints.py,
which also holds the two copies of vendor_endpoints.py byte-identical. Here: the
worker and the ticker refuse to start, each worker call site reaches the double
over the real transport, and without an override nothing changes.
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

WORKER = Path(__file__).resolve().parents[1]
SRC = WORKER / "src"
NAMES = ("SENDGRID_API_URL", "TWILIO_API_BASE", "STRIPE_API_BASE", "RESEND_API_URL")
GOOD = "http://127.0.0.1:8025"
SID = "AC" + "0" * 32
CREDS = dict(SENDGRID_API_KEY="SG.e2e-not-a-key", TWILIO_ACCOUNT_SID=SID,
             TWILIO_AUTH_TOKEN="e2e-not-a-token", TWILIO_PHONE_NUMBER="+15555550199")


def _child_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if k not in NAMES and k != "ENVIRONMENT" and not k.startswith(("STRIPE_", "SENDGRID_", "TWILIO_", "RESEND_"))}
    env.update(PYTHONPATH=str(SRC), **extra)
    return env


def _run(code, **env):
    return subprocess.run([sys.executable, "-c", code], cwd=WORKER, capture_output=True, text=True,
                          timeout=120, env=_child_env(**env))


@pytest.mark.parametrize("module", ["worker.app", "worker.schedules_tick"])
@pytest.mark.parametrize("environment,name,value", [
    ("production", "SENDGRID_API_URL", GOOD),
    ("production", "TWILIO_API_BASE", GOOD),
    ("staging", "SENDGRID_API_URL", GOOD),
    ("e2e", "TWILIO_API_BASE", "https://api.twilio.com"),
    ("production", "RESEND_API_URL", GOOD),
    ("e2e", "RESEND_API_URL", "https://api.resend.com"),
])
def test_worker_and_ticker_refuse_to_start(module, environment, name, value):
    r = _run(f"import {module}", ENVIRONMENT=environment, **{name: value})
    assert r.returncode != 0, f"{module} imported with a refused vendor override"
    assert f"VendorOverrideRefused: {name} refused:" in r.stderr


class Recorder(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):
                length = int(handler.headers.get("Content-Length") or 0)
                self.seen.append((handler.path, handler.rfile.read(length).decode("utf-8", "replace")))
                if handler.path.startswith("/v3/mail/send"):
                    status, payload = 202, b""
                elif handler.path == "/emails":
                    status, payload = 200, json.dumps({"id": "re_e2e"}).encode()
                else:
                    status, payload = 201, json.dumps({
                        "sid": "SM" + "1" * 32, "status": "queued", "to": "+15555550100",
                        "account_sid": SID, "body": "x"}).encode()
                handler.send_response(status)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(payload)))
                if status == 202:
                    handler.send_header("X-Message-Id", "e2e-message")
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


WORKER_CALLS = r"""
import json
from worker.email.providers import sendgrid
from worker.sms import send as sms_send
from worker import ops_notify
attempt = sendgrid._one_attempt({"personalizations": [{"to": [{"email": "a@test-tenant.example.com"}]}],
                                 "from": {"email": "noreply@test-tenant.example.com"}, "subject": "s",
                                 "content": [{"type": "text/html", "value": "<p>h</p>"}]},
                                {"Authorization": "Bearer x", "Content-Type": "application/json"})
lead = sms_send.send_sms("+15555550100", "lead")
client, sender = ops_notify._twilio_client()
alert = client.messages.create(to="+15555550101", from_=sender, body="alert")
print(json.dumps({"email": attempt.outcome, "lead": lead, "alert": alert.sid}))
"""


def test_every_worker_call_site_reaches_the_double(recorder):
    origin = f"http://127.0.0.1:{recorder.server_port}"
    r = _run(WORKER_CALLS, ENVIRONMENT="e2e", SENDGRID_API_URL=origin,
             TWILIO_API_BASE=f"http://localhost:{recorder.server_port}", **CREDS)
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["email"] == "accepted"
    assert out["lead"].get("success") is True, out["lead"]
    assert out["alert"].startswith("SM")
    paths = [p for p, _ in recorder.seen]
    messages = f"/2010-04-01/Accounts/{SID}/Messages.json"
    assert paths == ["/v3/mail/send", messages, messages], paths


def test_without_overrides_the_real_clients_are_unchanged():
    r = _run(
        "import json\n"
        "from twilio.http.http_client import TwilioHttpClient\n"
        "from worker.email.providers import sendgrid\n"
        "from worker.sms import send as sms_send\n"
        "from worker import ops_notify\n"
        "lead = sms_send.get_twilio_client()\n"
        "alert, _ = ops_notify._twilio_client()\n"
        "print(json.dumps([sendgrid.SENDGRID_API_URL, type(lead.http_client) is TwilioHttpClient,"
        " type(alert.http_client) is TwilioHttpClient]))\n",
        ENVIRONMENT="production", **CREDS)
    assert r.returncode == 0, r.stderr[-2000:]
    assert json.loads(r.stdout.strip().splitlines()[-1]) == ["https://api.sendgrid.com/v3/mail/send", True, True]


# ── Resend (LR-026 J5: the homeowner's CMA email; the agent's notices) ──────

RESEND_CALLS = r"""
import json
from worker import tasks
url = __import__("worker.vendor_endpoints", fromlist=["x"]).resend_emails_url()
resp, error = tasks._post_consumer_email({
    "url": url, "headers": {"Authorization": "Bearer re_e2e_not_a_key", "Content-Type": "application/json"},
    "json": {"from": "noreply@test-tenant.example.com", "to": ["h@test-tenant.example.com"],
             "subject": "s", "html": "<p>h</p>"}})
print(json.dumps({"url": url, "status": getattr(resp, "status_code", None), "error": repr(error)}))
"""


def test_the_resend_sends_reach_the_double(recorder):
    origin = f"http://127.0.0.1:{recorder.server_port}"
    r = _run(RESEND_CALLS, ENVIRONMENT="e2e", RESEND_API_URL=f"http://localhost:{recorder.server_port}")
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out == {"url": origin + "/emails", "status": 200, "error": "None"}, out
    assert [p for p, _ in recorder.seen] == ["/emails"]


def test_without_an_override_resend_is_the_real_origin():
    r = _run("from worker import vendor_endpoints as ve; print(ve.resend_emails_url())", ENVIRONMENT="production")
    assert r.returncode == 0, r.stderr[-2000:]
    assert r.stdout.strip().splitlines()[-1] == "https://api.resend.com/emails"


def test_no_worker_code_names_the_resend_host_itself():
    """Every Resend send goes through vendor_endpoints, so the override reaches all
    of them; a hard-coded URL would quietly bypass the double."""
    hits = [f"{p.relative_to(SRC)}:{n}"
            for p in SRC.rglob("*.py") if p.name != "vendor_endpoints.py"
            for n, line in enumerate(p.read_text().splitlines(), 1) if "api.resend.com" in line]
    assert hits == [], hits
