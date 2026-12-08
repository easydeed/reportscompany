"""LR-026 §3.1 fence proof. Run ONLY inside scripts/e2e/netns.py.

    sudo -E python3 scripts/e2e/netns.py --user "$USER" -- \
        python -m pytest -p no:cacheprovider scripts/e2e/fence_checks.py

Every check below attempts to leave the isolated stack and must FAIL to. One
check (`test_loopback_still_works`) proves the fence is not simply "no network
at all", which would also make every other check pass for the wrong reason.

The `isolated` fixture fails (never skips) when this file is run outside the
namespace or as root, so a green run means the fence held, not that nothing ran.
"""
import os
import socket
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
EXTERNAL_HOST = "api.stripe.com"
EXTERNAL_IP = "1.1.1.1"


@pytest.fixture(autouse=True)
def isolated():
    names = sorted(name for _, name in socket.if_nameindex())
    if os.environ.get("E2E_NETNS") != "1" or names != ["lo"]:
        pytest.fail(f"not inside the LR-026 namespace (interfaces: {names}); run via scripts/e2e/netns.py")
    if os.geteuid() == 0:
        pytest.fail("the fence checks must run unprivileged")


@pytest.fixture
def local_server():
    """A loopback page that also references an external image."""
    page = (b'<!doctype html><title>fence</title>'
            b'<img id="x" src="https://' + EXTERNAL_HOST.encode() + b'/fence.png">')

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def test_loopback_still_works(local_server):
    with urllib.request.urlopen(local_server, timeout=5) as response:
        assert response.status == 200 and b"fence" in response.read()


def test_dns_cannot_resolve():
    with pytest.raises(OSError):
        socket.getaddrinfo(EXTERNAL_HOST, 443)


def test_raw_tcp_cannot_leave():
    with pytest.raises(OSError):
        socket.create_connection((EXTERNAL_IP, 443), timeout=5)


def test_urllib_https_cannot_leave():
    with pytest.raises(OSError):
        urllib.request.urlopen(f"https://{EXTERNAL_HOST}/v1", timeout=5)


def test_proxy_ignoring_httpx_client_cannot_leave(monkeypatch):
    """The rev-1 proxy fence failed exactly here: trust_env=False ignores HTTPS_PROXY."""
    import httpx
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    with httpx.Client(trust_env=False, timeout=5) as client, pytest.raises(httpx.HTTPError):
        client.get(f"https://{EXTERNAL_IP}/")


def test_stripe_pinned_transport_cannot_leave():
    """LR-014's real Stripe transport: own DNS resolver, trust_env=False."""
    import asyncio
    import httpx
    import stripe
    sys.path.insert(0, str(REPO / "apps/api/src"))
    from api.services.billing_network import configure

    async def attempt():
        transport = stripe.HTTPXClient(timeout=httpx.Timeout(3), allow_sync_methods=False)
        try:
            await configure(transport)
            await transport._client_async.get(f"https://{EXTERNAL_HOST}/v1/prices")
        finally:
            await transport.close_async()

    with pytest.raises(Exception) as error:
        asyncio.run(attempt())
    assert "Timeout" in type(error.value).__name__ or isinstance(
        error.value, (OSError, httpx.HTTPError)) or "dns" in type(error.value).__module__


def test_browser_cannot_load_external_page_or_image(local_server):
    from playwright.sync_api import Error, sync_playwright
    failed = []
    with sync_playwright() as p:
        # CI installs the browser matching this Playwright; a machine with a different
        # preinstalled Chromium can name it explicitly.
        exe = os.environ.get("E2E_CHROMIUM_EXECUTABLE")
        browser = p.chromium.launch(**({"executable_path": exe} if exe else {}))
        try:
            page = browser.new_page()
            page.on("requestfailed", lambda r: failed.append(r.url))
            page.goto(local_server, wait_until="load", timeout=15000)
            assert page.evaluate("document.getElementById('x').naturalWidth") == 0
            with pytest.raises(Error):
                page.goto(f"https://{EXTERNAL_HOST}/", timeout=15000)
        finally:
            browser.close()
    assert any(EXTERNAL_HOST in url for url in failed), failed
