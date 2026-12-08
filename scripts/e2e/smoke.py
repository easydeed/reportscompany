"""LR-026 stack smoke: run by `stack.py run -- python scripts/e2e/smoke.py` inside the fence.

It proves the launched stack is whole before any journey depends on it:
  1. /ready: database, redis, ticker and worker all ok;
  2. the production web build serves its root and /login;
  3. a real API flow (sign-up) sends its verification email, and it lands at
     the SendGrid double, addressed to the new user, carrying a verify link to
     this run's own web origin;
  4. the test runner's environment holds no database or Redis URL.
"""
import json
import os
import sys
import time
import urllib.request
import uuid

API, WEB, INBOX = os.environ["E2E_API_URL"], os.environ["E2E_BASE_URL"], os.environ["E2E_INBOX_URL"]


def get(url):
    with urllib.request.urlopen(url, timeout=15) as r:
        return r.status, r.read()


def post(url, payload):
    req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, r.read()


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        sys.exit(1)


status, body = get(f"{API}/ready")
checks = json.loads(body)["checks"]
check(status == 200 and all(c["status"] == "ok" for c in checks.values()), f"/ready all ok: {checks}")

for path in ("/", "/login"):
    status, _ = get(WEB + path)
    check(status == 200, f"web {path} -> {status}")

email = f"e2e+smoke-{uuid.uuid4().hex[:8]}@test-tenant.example.com"
status, _ = post(f"{API}/v1/auth/register", {"name": "Smoke Test", "email": email,
                                              "password": f"e2e-{uuid.uuid4().hex}"})
check(status in (200, 201), f"register -> {status}")
mail = []
for _ in range(40):
    mail = [m for m in json.loads(get(f"{INBOX}/__inbox?vendor=sendgrid")[1]) if email in m["to"]]
    if mail:
        break
    time.sleep(0.25)
check(len(mail) >= 1, f"verification email at the SendGrid double ({len(mail)} message(s))")
html = mail[0]["html"] or ""
check(f"{WEB}/" in html and "verify" in html.lower(), "it links to this run's web origin")

unserved = json.loads(get(f"{INBOX}/__inbox?vendor=unserved")[1])
check(unserved == [], f"no vendor call went unserved: {unserved}")
check(not any(k in os.environ for k in ("DATABASE_URL", "REDIS_URL")), "runner env has no DB/Redis URL")
print("smoke: all checks passed")
