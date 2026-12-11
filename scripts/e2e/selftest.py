"""LR-026: prove the journey harness fails when it should (Codex review of #350).

Runs e2e/selftest/*.selftest.ts with Playwright's JSON reporter and checks the
outcome of each, so a harness change that starts hiding failures is caught:

  * a setup/auth failure BEFORE a known-defect marker is an unexpected failure
    (the waiver never absorbs it);
  * a known defect's own assertion is the only thing waived (an expected failure);
  * a signed-out visitor context made with newGuardedContext records an
    unexpected host and fails the test naming it.

Inside the namespace (E2E_NETNS=1, run through netns.py) it also checks that a
direct connection out fails: the guard records the attempt, the namespace is
what stops it.

Exit 0 when every check holds; 1 otherwise, with the reason.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PLAYWRIGHT = REPO / "node_modules" / ".bin" / "playwright"
CONFIG = REPO / "e2e" / "selftest" / "playwright.config.ts"
HOST = "lr026-unexpected-host.invalid"

EXPECT = {
    "setup that fails before the known-defect marker is an unexpected failure":
        ("unexpected", ["injected signup failure"]),
    "only the known defect's own assertion is waived":
        ("expected", []),
    "an unexpected host from a signed-out visitor context fails the test":
        ("unexpected", ["browser requests to non-loopback hosts", HOST]),
}


def _tests(suite):
    for spec in suite.get("specs", []):
        for t in spec.get("tests", []):
            yield spec["title"], t
    for child in suite.get("suites", []):
        yield from _tests(child)


def run():
    if not PLAYWRIGHT.exists():
        return ["node_modules/.bin/playwright is missing: install the repo's node dependencies"]
    with tempfile.TemporaryDirectory(prefix="lr026-selftest-") as out:
        env = {**os.environ, "E2E_SELFTEST_OUT": out}
        proc = subprocess.run([str(PLAYWRIGHT), "test", "-c", str(CONFIG), "--reporter=json"],
                              cwd=REPO, env=env, capture_output=True, text=True, timeout=300)
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return [f"no JSON report from Playwright (exit {proc.returncode}): {proc.stderr[-2000:]}"]
    seen, problems = {}, []
    for suite in report.get("suites", []):
        for title, t in _tests(suite):
            errors = " ".join(e.get("message", "") for r in t.get("results", []) for e in r.get("errors", []))
            seen[title] = (t.get("status"), errors)
    for title, (status, needles) in EXPECT.items():
        if title not in seen:
            problems.append(f"missing self-test: {title!r}")
            continue
        got, errors = seen[title]
        if got != status:
            problems.append(f"{title!r}: ended {got!r}, expected {status!r} ({errors[:300]})")
        for needle in needles:
            if needle not in errors:
                problems.append(f"{title!r}: error does not mention {needle!r} ({errors[:300]})")
    if proc.returncode == 0:
        problems.append("Playwright exited 0: the self-tests' unexpected failures did not fail the run")
    if os.environ.get("E2E_NETNS") == "1":
        try:
            socket.create_connection(("1.1.1.1", 443), timeout=3).close()
            problems.append("inside the namespace a direct connection out SUCCEEDED")
        except OSError:
            pass
    return problems


def main():
    problems = run()
    for p in problems:
        print(f"selftest: FAIL {p}", file=sys.stderr)
    if not problems:
        where = "inside the namespace" if os.environ.get("E2E_NETNS") == "1" else "outside a namespace"
        print(f"selftest: OK ({len(EXPECT)} outcomes as promised, {where})")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
