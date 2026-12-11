"""LR-026 §4: local doubles for SendGrid, Twilio, SimplyRETS and SiteX, one stdlib server per run.

Every request is appended to a JSONL inbox. Tests read it through
GET /__inbox (optionally ?vendor=sendgrid|twilio), and can reset it with
POST /__inbox/reset between journeys.

  POST /v3/mail/send                               SendGrid: 202, X-Message-Id
  POST /2010-04-01/Accounts/<sid>/Messages.json    Twilio:   201, a message SID
  GET  /properties                                 SimplyRETS: the fixed listings in
                                                   simplyrets_fixture.py for the area
                                                   asked for, paged, X-Total-Count
  POST /ls/apigwy/oauth2/v1/token                  SiteX: a bearer token
  GET  /realestatedata/search                      SiteX: the property in sitex_fixture.py
                                                   at the address asked for
  anything else                                    404 and recorded, so a call to a
                                                   vendor the doubles do not serve
                                                   fails visibly instead of passing

The Stripe double (§4.1) arrives with J8.

Run: python fake_vendors.py --port 18900 --inbox /path/inbox.jsonl
Binds 127.0.0.1 only.
"""
import argparse
import itertools
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import simplyrets_fixture
import sitex_fixture

TWILIO_PREFIX = "/2010-04-01/Accounts/"


class Inbox:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.counter = itertools.count(1)
        open(path, "w").close()

    def add(self, record):
        record = {"seq": next(self.counter), "at": time.time(), **record}
        with self.lock, open(self.path, "a") as f:
            f.write(json.dumps(record) + "\n")
        return record

    def read(self, vendor=None):
        with self.lock, open(self.path) as f:
            rows = [json.loads(line) for line in f if line.strip()]
        return [r for r in rows if vendor in (None, r["vendor"])]

    def reset(self):
        with self.lock:
            open(self.path, "w").close()


def _sendgrid(body):
    payload = json.loads(body or b"{}")
    to = [t["email"] for p in payload.get("personalizations", []) for t in p.get("to", [])]
    html = next((c["value"] for c in payload.get("content", []) if c.get("type") == "text/html"), None)
    text = next((c["value"] for c in payload.get("content", []) if c.get("type") == "text/plain"), None)
    # SendGrid takes the subject at the top level or per personalization (the
    # worker's provider uses the latter); a personalization's wins.
    subject = next((p["subject"] for p in payload.get("personalizations", []) if p.get("subject")),
                   payload.get("subject"))
    return {"vendor": "sendgrid", "to": to, "subject": subject,
            "from": (payload.get("from") or {}).get("email"), "html": html, "text": text}


def _twilio(path, body):
    form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
    sid = path[len(TWILIO_PREFIX):].split("/", 1)[0]
    return {"vendor": "twilio", "account": sid, "to": form.get("To"), "from": form.get("From"),
            "body": form.get("Body")}


def _simplyrets(query):
    """Rows for one GET /properties, and the record of what was asked."""
    q = parse_qs(query)
    statuses = q.get("status") or ["Active"]
    city = (q.get("cities") or q.get("q") or ["Fixture City"])[0]
    zip_code = (q.get("postalCodes") or ["92602"])[0]
    rows = simplyrets_fixture.listings(statuses, city, zip_code)
    offset, limit = int(q.get("offset", ["0"])[0]), int(q.get("limit", ["500"])[0])
    record = {"vendor": "simplyrets", "query": {k: v if len(v) > 1 else v[0] for k, v in q.items()},
              "total": len(rows)}
    return rows[offset:offset + limit], len(rows), record


def make_server(port, inbox_path):
    inbox = Inbox(inbox_path)

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status, payload=b"", headers=()):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            parts = urlsplit(self.path)
            if parts.path == "/__inbox":
                vendor = parse_qs(parts.query).get("vendor", [None])[0]
                return self._reply(200, json.dumps(inbox.read(vendor)).encode())
            if parts.path == "/__health":
                return self._reply(200, b'{"ok":true}')
            if parts.path == "/realestatedata/search":
                q = {k: v[0] for k, v in parse_qs(parts.query).items()}
                inbox.add({"vendor": "sitex", "query": q})
                if self.headers.get("Authorization") != "Bearer e2e-sitex-token":
                    return self._reply(401, b'{"error":"unauthorized"}')
                return self._reply(200, json.dumps(sitex_fixture.profile(q.get("addr"), q.get("lastLine"))).encode())
            if parts.path == "/properties":
                rows, total, record = _simplyrets(parts.query)
                inbox.add(record)
                headers = [("X-Total-Count", str(total))] if "count=true" in parts.query else []
                return self._reply(200, json.dumps(rows).encode(), headers)
            inbox.add({"vendor": "unserved", "method": "GET", "path": parts.path})
            self._reply(404, b"{}")

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            path = urlsplit(self.path).path
            if path == "/__inbox/reset":
                inbox.reset()
                return self._reply(204)
            if path == "/ls/apigwy/oauth2/v1/token":
                return self._reply(200, b'{"access_token":"e2e-sitex-token","token_type":"Bearer","expires_in":600}')
            if path == "/v3/mail/send":
                rec = inbox.add(_sendgrid(body))
                return self._reply(202, headers=[("X-Message-Id", f"e2e-msg-{rec['seq']}")])
            if path.startswith(TWILIO_PREFIX) and path.endswith("/Messages.json"):
                rec = inbox.add(_twilio(path, body))
                sid = f"SM{rec['seq']:032d}"
                return self._reply(201, json.dumps({
                    "sid": sid, "status": "queued", "to": rec["to"], "from": rec["from"],
                    "body": rec["body"], "account_sid": rec["account"]}).encode())
            inbox.add({"vendor": "unserved", "method": "POST", "path": path})
            self._reply(404, b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--inbox", required=True)
    args = ap.parse_args()
    make_server(args.port, args.inbox).serve_forever()


if __name__ == "__main__":
    main()
