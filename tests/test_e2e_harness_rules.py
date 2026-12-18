"""LR-026 §2.6 and §3.1, enforced (Codex review of #350).

1. A known-defect waiver never covers setup or auth. Specs do not call
   `test.fail(` themselves; they use `knownDefect(...)` from e2e/support/test.ts,
   after their setup, around the defect's assertion only.
2. Every browser context is guarded. Specs do not call `browser.newContext(`
   (or `browser.newPage(`); they use the `newGuardedContext` fixture.
3. At runtime, scripts/e2e/selftest.py proves both: a setup failure before the
   marker stays red, only the defect assertion is waived, and an unexpected host
   from a signed-out visitor context fails the test naming it.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SPECS = sorted((REPO / "e2e").glob("*.spec.ts"))
BANNED = {
    r"\btest\.fail\s*\(": "use knownDefect(...) after setup, not test.fail()",
    r"\bbrowser\.newContext\s*\(": "use the newGuardedContext fixture",
    r"\bbrowser\.newPage\s*\(": "use the newGuardedContext fixture",
}


def _code_lines(path):
    for n, line in enumerate(path.read_text().splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("//") or stripped.startswith("*") or stripped.startswith("/*"):
            continue
        yield n, line


def test_there_are_specs_to_check():
    assert SPECS, "no e2e/*.spec.ts found"


@pytest.mark.parametrize("pattern,why", BANNED.items())
def test_no_spec_waives_setup_or_opens_an_unguarded_context(pattern, why):
    hits = [f"{p.relative_to(REPO)}:{n}: {line.strip()}"
            for p in SPECS for n, line in _code_lines(p) if re.search(pattern, line)]
    assert not hits, f"{why}:\n  " + "\n  ".join(hits)


def test_the_harness_fails_when_it_should():
    if not (REPO / "node_modules" / ".bin" / "playwright").exists():
        if os.getenv("GITHUB_ACTIONS"):
            pytest.fail("node_modules/.bin/playwright is missing in CI")
        pytest.skip("install the repo's node dependencies to run the harness self-test")
    proc = subprocess.run([sys.executable, str(REPO / "scripts" / "e2e" / "selftest.py")],
                          cwd=REPO, capture_output=True, text=True, timeout=400)
    assert proc.returncode == 0, proc.stdout + proc.stderr
