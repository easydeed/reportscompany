"""LR-026 §3: owned-process teardown, proven with real Linux processes (Codex, #346 P2).

Run inside the LR-026 namespace like fence_checks.py:

    sudo -E python scripts/e2e/netns.py --user <user> -- \\
        python -m pytest -c /dev/null --rootdir scripts/e2e scripts/e2e/teardown_checks.py

A harness process runs the real `stack.Stack` and `stack.owned_teardown` and
spawns three hostile children:
  * a "command" whose leader exits and leaves a child running;
  * a child that ignores SIGTERM;
  * a grandchild that leaves its session with setsid().
The test process itself holds unrelated sentinels, outside the harness's tree,
which must survive. Afterwards: no owned process and no run directory remain.
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent

HARNESS = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import stack as st
pids, logs, mode = sys.argv[2], sys.argv[3], sys.argv[4]
s = st.Stack(logs)
env, py = dict(os.environ), sys.executable
try:
    with st.owned_teardown(s, grace=1.0):
        s.spawn("command", ["sh", "-c", f"sleep 300 & echo $! > {pids}/orphan; exit 0"], env,
                log_to_file=False)
        s.spawn("stubborn", [py, "-c",
            "import os,signal,time,sys; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
            f"open('{pids}/stubborn','w').write(str(os.getpid())); time.sleep(300)"], env)
        s.spawn("escaper", [py, "-c",
            "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',"
            f"\"import os,time; os.setsid(); open('{pids}/escaped','w').write(str(os.getpid())); time.sleep(300)\"]);"
            "time.sleep(300)"], env)
        deadline = time.time() + 20
        while time.time() < deadline and not all(os.path.exists(f"{pids}/{n}") for n in ("orphan", "stubborn", "escaped")):
            time.sleep(0.05)
        print(json.dumps({"dir": str(s.dir)}), flush=True)
        if mode == "terminate":
            time.sleep(300)
except st.Terminated:
    sys.exit(143)
'''


def gone(pid, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open(f"/proc/{pid}/stat") as f:
                if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
        except FileNotFoundError:
            return True
        time.sleep(0.1)
    return False


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.fixture
def sentinels():
    """Unrelated processes outside the harness's tree: one in our group, one in its own."""
    plain = subprocess.Popen(["sleep", "300"])
    own_group = subprocess.Popen(["sleep", "300"], start_new_session=True)
    yield [plain.pid, own_group.pid]
    for p in (plain, own_group):
        p.kill()
        p.wait()


def run_harness(tmp_path, mode):
    pids, logs = tmp_path / "pids", tmp_path / "logs"
    pids.mkdir()
    logs.mkdir()
    proc = subprocess.Popen([sys.executable, "-c", HARNESS, str(HERE), str(pids), str(logs), mode],
                            stdout=subprocess.PIPE, text=True)
    first = proc.stdout.readline()
    assert first, "harness did not start its children"
    run_dir = Path(json.loads(first)["dir"])
    owned = {n: int((pids / n).read_text()) for n in ("orphan", "stubborn", "escaped")}
    for name, pid in owned.items():
        assert alive(pid), f"{name} was not running before teardown"
    return proc, run_dir, owned


@pytest.mark.parametrize("mode", ["normal", "terminate"])
def test_teardown_leaves_no_owned_process_or_run_directory(tmp_path, sentinels, mode):
    proc, run_dir, owned = run_harness(tmp_path, mode)
    assert run_dir.exists()
    if mode == "terminate":
        time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=60) == (143 if mode == "terminate" else 0)
    for name, pid in owned.items():
        assert gone(pid), f"{name} (pid {pid}) survived teardown"
    assert not run_dir.exists(), "the run directory was left behind"
    for pid in sentinels:
        assert alive(pid), "an unrelated process was killed"
