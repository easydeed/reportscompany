"""LR-026 launcher: a cleanup failure is never a successful run (Codex, #346).

Narrow and process-free: a fake stack's down() reports survivors, as the real
Stack.down() does when TERM and KILL could not finish (it then keeps the run
directory as evidence). The real-process teardown checks are in
scripts/e2e/teardown_checks.py and run inside the namespace.
"""
import signal
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "e2e"))
import stack as st  # noqa: E402


class FakeStack:
    def __init__(self, survivors):
        self.survivors = survivors
        self.dir = Path("/nonexistent/lr026-run-fake")
        self.downs = 0

    def down(self, grace=20.0):
        self.downs += 1
        return list(self.survivors)


@pytest.fixture(autouse=True)
def no_subreaper(monkeypatch):
    # Do not make the pytest process a subreaper; nothing here starts a process.
    monkeypatch.setattr(st, "become_subreaper", lambda: None)


@pytest.fixture
def handlers():
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    yield before
    for s, h in before.items():
        signal.signal(s, h)


def assert_restored(before):
    for s, h in before.items():
        assert signal.getsignal(s) == h, f"{signal.Signals(s).name} handler not restored"


@pytest.mark.parametrize("command_status", [0, 3])
def test_survivors_fail_the_launch_even_when_the_command_passed(handlers, command_status):
    fake = FakeStack(survivors=[4242])
    status = st.run_and_tear_down(fake, lambda: command_status)
    assert status == st.TEARDOWN_FAILED_STATUS != 0
    assert fake.downs == 1
    assert_restored(handlers)


def test_survivors_fail_the_launch_when_the_command_crashed(handlers):
    def boom():
        raise RuntimeError("command blew up")
    fake = FakeStack(survivors=[4242])
    # The teardown failure supersedes the crash: still a failed launch, never success.
    assert st.run_and_tear_down(fake, boom) == st.TEARDOWN_FAILED_STATUS
    assert fake.downs == 1
    assert_restored(handlers)


def test_survivors_win_over_a_termination(handlers):
    def terminated():
        raise st.Terminated("SIGTERM")
    fake = FakeStack(survivors=[4242])
    assert st.run_and_tear_down(fake, terminated) == st.TEARDOWN_FAILED_STATUS
    assert_restored(handlers)


def test_owned_teardown_raises_on_survivors(handlers):
    with pytest.raises(st.TeardownFailed, match="1 owned process"):
        with st.owned_teardown(FakeStack(survivors=[4242])):
            pass
    assert_restored(handlers)


@pytest.mark.parametrize("command_status", [0, 5])
def test_a_clean_teardown_keeps_the_command_status(handlers, command_status):
    assert st.run_and_tear_down(FakeStack(survivors=[]), lambda: command_status) == command_status
    assert_restored(handlers)


def test_a_clean_terminated_run_reports_the_signal(handlers):
    def terminated():
        raise st.Terminated("SIGTERM")
    assert st.run_and_tear_down(FakeStack(survivors=[]), terminated) == 128 + signal.SIGTERM
    assert_restored(handlers)


def test_the_real_down_keeps_the_run_directory_when_processes_survive(tmp_path, monkeypatch, handlers):
    monkeypatch.setattr(st, "stop_descendants", lambda grace=20.0: [4242])
    stack = st.Stack(tmp_path / "logs")
    try:
        assert stack.down(grace=0.1) == [4242]
        assert stack.dir.exists(), "evidence must be kept when teardown failed"
    finally:
        import shutil
        shutil.rmtree(stack.dir, ignore_errors=True)


def test_the_real_down_removes_the_run_directory_when_nothing_survives(tmp_path, monkeypatch, handlers):
    monkeypatch.setattr(st, "stop_descendants", lambda grace=20.0: [])
    stack = st.Stack(tmp_path / "logs")
    assert stack.down(grace=0.1) == []
    assert not stack.dir.exists()
