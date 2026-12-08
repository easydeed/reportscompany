"""LR-026 PR 1: the browser journeys can never be pointed at a deployment.

The previous playwright.config.ts defaulted `baseURL` to the production web host,
and every spec fell back to a real personal address and a password literal. A bare
`npx playwright test` therefore ran write-capable tests against production. This
test loads the real config through Playwright itself (`--list` evaluates the
config and collects tests without starting a browser) and proves it refuses:

  * no host at all (no default),
  * the production web host and any other non-loopback host,
  * loopback look-alikes and URLs carrying credentials,

and accepts only a loopback web URL plus a loopback API URL.
"""
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLAYWRIGHT = REPO / "node_modules" / ".bin" / "playwright"


def _list(**env):
    if not PLAYWRIGHT.exists():
        pytest.fail("node_modules/.bin/playwright is missing: run `npm ci` at the repo root "
                    "(CI installs it in backend-tests.yml).")
    clean = {k: v for k, v in os.environ.items() if not k.startswith("E2E_")}
    clean.update(env)
    return subprocess.run([str(PLAYWRIGHT), "test", "--list", "--pass-with-no-tests"],
                          cwd=REPO, env=clean, capture_output=True, text=True, timeout=120)


OK_API = "http://127.0.0.1:8099"


def test_no_host_is_refused_there_is_no_default():
    result = _list()
    assert result.returncode != 0
    assert "E2E_BASE_URL is not set" in result.stdout + result.stderr


@pytest.mark.parametrize("base", [
    "https://reportscompany-web.vercel.app",      # the old default: production
    "https://www.trendyreports.io",
    "http://10.0.0.5:3000",
    "http://localhost.evil.example:3000",        # look-alike
    "http://127.0.0.1.nip.io:3000",              # look-alike
    "http://user:pass@127.0.0.1:3000",           # credentials
    "file:///etc/passwd",
])
def test_non_loopback_web_targets_are_refused(base):
    result = _list(E2E_BASE_URL=base, E2E_API_URL=OK_API)
    assert result.returncode != 0, result.stdout
    assert "E2E_BASE_URL" in result.stdout + result.stderr


@pytest.mark.parametrize("api", [None, "https://reportscompany.onrender.com", "http://192.168.1.2:8099"])
def test_the_api_target_must_be_loopback_too(api):
    env = {"E2E_BASE_URL": "http://127.0.0.1:3100"}
    if api:
        env["E2E_API_URL"] = api
    result = _list(**env)
    assert result.returncode != 0, result.stdout
    assert "E2E_API_URL" in result.stdout + result.stderr


@pytest.mark.parametrize("base", ["http://127.0.0.1:3100", "http://localhost:3100", "http://[::1]:3100"])
def test_loopback_targets_are_accepted(base):
    result = _list(E2E_BASE_URL=base, E2E_API_URL=OK_API)
    assert result.returncode == 0, result.stdout + result.stderr


def test_no_spec_carries_a_credential_fallback_or_a_deployed_host():
    """The old specs did `process.env.E2E_REGULAR_EMAIL || '<a real address>'`."""
    offenders = []
    for path in sorted((REPO / "e2e").rglob("*.ts")):
        text = path.read_text(encoding="utf-8")
        for needle in ("vercel.app", "onrender.com", "trendyreports.io", "@gmail.com",
                       "checkout.stripe.com", "billing.stripe.com"):
            if needle in text:
                offenders.append(f"{path.relative_to(REPO)}: {needle}")
    assert not offenders, offenders
