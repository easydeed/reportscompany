"""LR-026 §3: the isolated stack. One command, the same locally and in CI.

    python scripts/e2e/stack.py build                     # next build, outside the fence
    python scripts/e2e/stack.py run [--user U] [--logs DIR] -- <command...>

`run` refuses a suspicious environment (targets.preflight), then re-executes
itself through `netns.py`: a fresh network namespace with only `lo`, as an
unprivileged user. Inside, it creates everything it uses in a new run directory:

  PostgreSQL   initdb + postgres on 127.0.0.1:15432, then a run marker table
  Redis        its own redis-server on 127.0.0.1:16379, persistence off, a marker key
  Doubles      fake_vendors.py on 127.0.0.1:18900 (SendGrid, Twilio, SimplyRETS, SiteX)
  API          uvicorn on 127.0.0.1:18000, ENVIRONMENT=e2e, a random JWT_SECRET
  Worker       celery worker (PDF_ENGINE=playwright, PRINT_BASE = the web)
  Ticker       python -m worker.schedules_tick, TICK_INTERVAL=5
  Bridge       worker.tasks.run_redis_consumer_forever: moves market reports from
               the API's Redis list to Celery (a separate service in production)
  Web          next start on 127.0.0.1:13000 (production build from `build`)

Fixed ports are safe: the namespace is new, so nothing else can be listening,
and the web build needs the API origin at build time.

It waits for GET /ready to report database, redis, ticker and worker ok and for
the web root, then runs <command> with E2E_BASE_URL, E2E_API_URL and
E2E_INBOX_URL set, and exits with its status. Shutdown stops only the processes
it started and deletes only the run directory it created (checked against the
run id). It never drops a database or flushes a Redis it did not create.
"""
import argparse
import ctypes
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import targets  # noqa: E402

PG_PORT, REDIS_PORT, VENDORS_PORT, API_PORT, WEB_PORT = 15432, 16379, 18900, 18000, 13000
API = f"http://127.0.0.1:{API_PORT}"
# `next start` builds middleware redirect URLs with the host "localhost", whatever
# the request's Host; serving the browser on that same origin keeps the session
# cookie across those redirects. Still loopback (§4), resolved by /etc/hosts.
WEB = f"http://localhost:{WEB_PORT}"
VENDORS = f"http://127.0.0.1:{VENDORS_PORT}"
BUILD_STAMP = ROOT / "apps" / "web" / ".next" / "e2e-api-base"
# pnpm links `next` into the web package, not the root.
NEXT = next((p for p in (ROOT / "apps" / "web" / "node_modules" / ".bin" / "next",
                         ROOT / "node_modules" / ".bin" / "next") if p.exists()),
            ROOT / "apps" / "web" / "node_modules" / ".bin" / "next")
READY_TIMEOUT_S = 240


def log(msg):
    print(f"[e2e stack] {msg}", flush=True)


def refuse(msg, code=2):
    print(f"[e2e stack] REFUSED: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


# ── outside the fence ────────────────────────────────────────────────────────

def pg_bindir():
    explicit = os.environ.get("E2E_PG_BIN")
    candidates = [Path(explicit)] if explicit else sorted(
        Path("/usr/lib/postgresql").glob("*/bin"), key=lambda p: int(p.parent.name), reverse=True)
    for c in candidates:
        if (c / "initdb").exists() and (c / "postgres").exists():
            return c
    refuse("no PostgreSQL server binaries (set E2E_PG_BIN to the directory holding initdb)")


def cmd_build(args):
    targets.preflight(dict(os.environ))
    env = {k: v for k, v in os.environ.items()}
    env.update(NEXT_PUBLIC_API_BASE=API, NEXT_TELEMETRY_DISABLED="1")
    log(f"next build with NEXT_PUBLIC_API_BASE={API}")
    subprocess.run([str(NEXT), "build"], cwd=ROOT / "apps" / "web",
                   env=env, check=True)
    BUILD_STAMP.write_text(API)


def cmd_run(args):
    try:
        targets.preflight(dict(os.environ))
    except targets.TargetRefused as e:
        refuse(str(e))
    if not BUILD_STAMP.exists() or BUILD_STAMP.read_text() != API:
        refuse(f"no web build for {API}; run `stack.py build` first")
    for tool in ("redis-server",):
        if not shutil.which(tool):
            refuse(f"{tool} not found on PATH")
    pg_bindir()
    user = args.user or os.environ.get("SUDO_USER") or os.environ.get("USER")
    if not user or user == "root":
        refuse("name an unprivileged user with --user; the stack never runs as root")
    # sudo's secure_path would drop node and the venv from PATH; carry the caller's.
    inner = [sys.executable, str(Path(__file__).resolve()), "_inside", "--logs", str(Path(args.logs).resolve()),
             "--path", os.environ.get("PATH", ""), "--", *args.command]
    launcher = [sys.executable, str(HERE / "netns.py"), "--user", user, "--", *inner]
    if os.geteuid() != 0:
        launcher = ["sudo", "-E", *launcher]
    Path(args.logs).mkdir(parents=True, exist_ok=True)
    shutil.chown(args.logs, user=user)
    os.execvp(launcher[0], launcher)


# ── inside the fence ─────────────────────────────────────────────────────────

# ── owned-process teardown (Codex, #346 P2) ──────────────────────────────────
#
# Every process the stack starts, and everything they start, stays a descendant of
# this launcher: it is a child subreaper, so an orphan (a child whose leader exited,
# or one that left its group with setsid) is reparented here instead of to init.
# Teardown signals by verified ancestry, never by a process-group number that could
# by then belong to someone else: TERM, a bounded wait, then KILL, until nothing
# remains. TERM, INT and HUP turn into that teardown. Only SIGKILL of the launcher
# itself can skip it; that also ends the CI job that started it.

PR_SET_CHILD_SUBREAPER = 36


class Terminated(BaseException):
    """A termination signal arrived; `finally` blocks still run."""


class TeardownFailed(RuntimeError):
    """Owned processes survived TERM and KILL; the run directory was kept as evidence."""

# The launcher's exit status when teardown failed, whatever the command returned.
TEARDOWN_FAILED_STATUS = 70


def become_subreaper():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_CHILD_SUBREAPER)")


def _proc_stat(pid):
    """(ppid, state) from /proc, or None if the process is gone."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        return int(fields[1]), fields[0]
    except (OSError, IndexError, ValueError):
        return None


def descendants(root=None):
    """Live (non-zombie) descendants of `root` (default: this process)."""
    root = os.getpid() if root is None else root
    children = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            st = _proc_stat(int(entry))
            if st:
                children.setdefault(st[0], []).append((int(entry), st[1]))
    out, todo = [], [root]
    while todo:
        for pid, state in children.get(todo.pop(), []):
            todo.append(pid)
            if state != "Z":
                out.append(pid)
    return out


def _signal_descendant(pid, sig):
    """Signal `pid` only if it is still our descendant; pidfd closes the reuse race."""
    try:
        fd = os.pidfd_open(pid)
    except (ProcessLookupError, OSError):
        return
    try:
        if pid in descendants():
            signal.pidfd_send_signal(fd, sig)
    except ProcessLookupError:
        pass
    finally:
        os.close(fd)


def _reap():
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def stop_descendants(grace=20.0, kill_wait=10.0):
    """TERM every descendant, wait up to `grace`, KILL what remains. Returns survivors."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, kill_wait)):
        deadline = time.monotonic() + wait
        sent = set()
        while True:
            _reap()
            alive = descendants()
            if not alive:
                return []
            for pid in alive:
                if pid not in sent:   # also catches anything forked meanwhile
                    _signal_descendant(pid, sig)
                    sent.add(pid)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
    _reap()
    return descendants()


@contextmanager
def owned_teardown(stack, grace=20.0):
    """Translate TERM/INT/HUP into a normal exit, and always run stack.down()."""
    def on_signal(signum, _frame):
        raise Terminated(signal.Signals(signum).name)
    become_subreaper()
    previous = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        yield
    finally:
        try:
            survivors = stack.down(grace=grace)
        finally:
            for s, h in previous.items():
                signal.signal(s, h)
        # Fail closed (Codex, #346): a cleanup failure is never a successful run.
        if survivors:
            raise TeardownFailed(f"{len(survivors)} owned process(es) survived teardown; "
                                 f"run directory kept at {stack.dir}")


def run_and_tear_down(stack, run_command, grace=20.0):
    """Exit status for one launch: the command's status, unless the run was
    terminated (128 + signal) or teardown failed (TEARDOWN_FAILED_STATUS, which
    wins over everything, including a passing command)."""
    status = 1
    try:
        with owned_teardown(stack, grace=grace):
            status = run_command()
    except Terminated as t:
        log(f"terminated by {t}; the stack was torn down")
        status = 128 + getattr(signal, str(t), signal.SIGTERM)
    except TeardownFailed as e:
        log(f"TEARDOWN FAILED: {e}")
        status = TEARDOWN_FAILED_STATUS
    return status


class Stack:
    def __init__(self, logs_dir):
        self.run = targets.Run.new(PG_PORT, REDIS_PORT)
        self.dir = Path(tempfile.mkdtemp(prefix="lr026-run-"))
        (self.dir / ".e2e-run").write_text(self.run.run_id)
        self.logs = self.dir / "logs"
        self.logs.mkdir()
        self.keep_logs = Path(logs_dir)
        self.procs = []
        self.jwt = uuid.uuid4().hex + uuid.uuid4().hex
        # Shared secrets are made ONCE per run: each process must hold the same
        # value (web -> API render token; API and worker sign unsubscribe links).
        self.render_token = uuid.uuid4().hex
        self.unsub_secret = uuid.uuid4().hex
        self.identities = self.dir / "identities.json"

    def spawn(self, name, argv, env, cwd=ROOT, log_to_file=True):
        out = open(self.logs / f"{name}.log", "w") if log_to_file else None
        p = subprocess.Popen(argv, cwd=cwd, env=env, stdout=out,
                             stderr=subprocess.STDOUT if log_to_file else None, start_new_session=True)
        self.procs.append((name, p))
        return p

    def wait_port(self, port, name, proc, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"{name} exited with {proc.returncode}; see {name}.log")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                return
            except OSError:
                time.sleep(0.25)
        raise RuntimeError(f"{name} did not listen on {port} within {timeout}s")

    def env(self, **extra):
        base = dict(
            ENVIRONMENT="e2e",
            DATABASE_URL=self.run.dsn, REDIS_URL=self.run.redis_url, CELERY_RESULT_URL=self.run.redis_url,
            JWT_SECRET=self.jwt, ALLOWED_ORIGINS=json.dumps([WEB]),
            APP_BASE=WEB, WEB_BASE=WEB, FRONTEND_URL=WEB, APP_URL=WEB, PRINT_BASE=WEB, ASSETS_BASE_URL=WEB,
            API_BASE_URL=API, NEXT_PUBLIC_API_BASE=API,
            INTERNAL_RENDER_TOKEN=self.render_token, EMAIL_UNSUB_SECRET=self.unsub_secret,
            SENDGRID_API_URL=VENDORS, SENDGRID_API_KEY="SG.e2e-not-a-key",
            TWILIO_API_BASE=VENDORS, TWILIO_ACCOUNT_SID="AC_e2e_not_a_sid",
            TWILIO_AUTH_TOKEN="e2e-not-a-token", TWILIO_PHONE_NUMBER="+15555550100",
            SIMPLYRETS_BASE_URL=VENDORS, SITEX_BASE_URL=VENDORS,
            # Not the demo username: the worker's demo mode drops city search
            # (query_builders.IS_DEMO), and production never runs in it.
            SIMPLYRETS_USERNAME="e2e-double", SIMPLYRETS_PASSWORD="e2e-not-a-password",
            SITEX_CLIENT_ID="e2e-double", SITEX_CLIENT_SECRET="e2e-not-a-secret", SITEX_FEED_ID="100001",
            PDF_ENGINE="playwright", AI_INSIGHTS_ENABLED="false", TICK_INTERVAL="5",
            # No R2: the worker copies files here and links them on the API (dev_files.py).
            DEV_FILES_DIR=str(self.dir / "dev-files"),
            PYTHONPATH=os.pathsep.join([str(ROOT / "apps" / "api" / "src"), str(ROOT / "apps" / "worker" / "src")]),
            PYTHONUNBUFFERED="1", NEXT_TELEMETRY_DISABLED="1",
        )
        base.update(extra)
        return targets.child_env(os.environ, base)

    def up(self):
        bindir = pg_bindir()
        log(f"run {self.run.run_id} in {self.dir}")
        subprocess.run([str(bindir / "initdb"), "-D", str(self.dir / "pg"), "-U", "postgres", "--auth=trust",
                        "-E", "UTF8", "--no-sync"], check=True, stdout=open(self.logs / "initdb.log", "w"),
                       stderr=subprocess.STDOUT)
        pg = self.spawn("postgres", [str(bindir / "postgres"), "-D", str(self.dir / "pg"), "-p", str(PG_PORT),
                                     "-c", "listen_addresses=127.0.0.1", "-c", f"unix_socket_directories={self.dir}",
                                     "-c", "fsync=off", "-c", "full_page_writes=off"], self.env())
        self.wait_port(PG_PORT, "postgres", pg)
        import psycopg
        for _ in range(40):
            try:
                with psycopg.connect(self.run.admin_dsn, autocommit=True, connect_timeout=2) as c:
                    c.execute(f"CREATE DATABASE {self.run.db_name}")
                break
            except psycopg.OperationalError:
                time.sleep(0.25)
        targets.write_db_marker(self.run)
        targets.verify_db(self.run, self.run.dsn)

        (self.dir / "redis").mkdir()
        rd = self.spawn("redis", ["redis-server", "--bind", "127.0.0.1", "--port", str(REDIS_PORT),
                                  "--save", "", "--appendonly", "no", "--dir", str(self.dir / "redis")], self.env())
        self.wait_port(REDIS_PORT, "redis", rd)
        targets.write_redis_marker(self.run)
        targets.verify_redis(self.run, self.run.redis_url)

        targets.verify_db(self.run, self.run.dsn)
        subprocess.run([sys.executable, str(ROOT / "scripts" / "run_migrations.py")], env=self.env(), check=True,
                       stdout=open(self.logs / "migrations.log", "w"), stderr=subprocess.STDOUT)
        # §5: per-run passwords; identities stay in the run directory (deleted at shutdown).
        subprocess.run([sys.executable, str(HERE / "seed.py")], check=True,
                       env=self.env(E2E_RUN_ID=self.run.run_id, E2E_PG_PORT=str(PG_PORT),
                                     E2E_REDIS_PORT=str(REDIS_PORT), E2E_IDENTITIES=str(self.identities)),
                       stdout=open(self.logs / "seed.log", "w"), stderr=subprocess.STDOUT)

        v = self.spawn("vendors", [sys.executable, str(HERE / "fake_vendors.py"), "--port", str(VENDORS_PORT),
                                   "--inbox", str(self.dir / "inbox.jsonl")], self.env())
        self.wait_port(VENDORS_PORT, "vendors", v)

        targets.verify_db(self.run, self.run.dsn)
        targets.verify_redis(self.run, self.run.redis_url)
        api = self.spawn("api", [sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1",
                                 "--port", str(API_PORT)], self.env(), cwd=ROOT / "apps" / "api")
        self.spawn("worker", [sys.executable, "-m", "celery", "-A", "worker.app", "worker", "--loglevel=INFO",
                              "--concurrency=2", "--without-gossip", "--without-mingle"], self.env(),
                   cwd=ROOT / "apps" / "worker")
        self.spawn("ticker", [sys.executable, "-m", "worker.schedules_tick"], self.env(), cwd=ROOT / "apps" / "worker")
        # POST /v1/reports pushes onto a Redis list, not to Celery; without the
        # bridge no market report ever starts.
        self.spawn("bridge", [sys.executable, "-c", "from worker.tasks import run_redis_consumer_forever as c; c()"],
                   self.env(), cwd=ROOT / "apps" / "worker")
        web = self.spawn("web", [str(NEXT), "start", "-H", "127.0.0.1",
                                 "-p", str(WEB_PORT)], self.env(PORT=str(WEB_PORT)), cwd=ROOT / "apps" / "web")
        self.wait_port(API_PORT, "api", api, timeout=90)
        self.wait_port(WEB_PORT, "web", web, timeout=90)
        self.wait_ready()

    def wait_ready(self):
        deadline, last = time.monotonic() + READY_TIMEOUT_S, None
        while time.monotonic() < deadline:
            for name, p in self.procs:
                if p.poll() is not None:
                    raise RuntimeError(f"{name} exited with {p.returncode}; see {name}.log")
            try:
                with urllib.request.urlopen(f"{API}/ready", timeout=5) as r:
                    body = json.loads(r.read())
                    if r.status == 200:
                        with urllib.request.urlopen(f"{WEB}/", timeout=10) as w:
                            if w.status == 200:
                                log(f"ready: {body}")
                                return
            except urllib.error.HTTPError as e:
                last = e.read()[:300]
            except OSError as e:
                last = repr(e)
            time.sleep(2)
        raise RuntimeError(f"stack not ready within {READY_TIMEOUT_S}s; last /ready: {last}")

    def down(self, grace=20.0):
        # Teardown must finish: further termination signals are ignored from here on.
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)
        survivors = stop_descendants(grace=grace)
        for _, p in self.procs:
            if p.returncode is None:
                try:
                    p.wait(timeout=0)
                except (subprocess.TimeoutExpired, ChildProcessError):
                    pass
        if survivors:
            # Never delete a run directory something we started may still be using.
            log(f"teardown left {len(survivors)} process(es) running; keeping {self.dir}")
            return survivors
        try:
            shutil.copytree(self.logs, self.keep_logs / self.run.run_id, dirs_exist_ok=True)
            shutil.copy(self.dir / "inbox.jsonl", self.keep_logs / self.run.run_id / "inbox.jsonl")
        except OSError as e:
            log(f"could not keep logs: {e}")
        # Delete only the directory this run created, identified by its own run id.
        if (self.dir / ".e2e-run").read_text() == self.run.run_id:
            shutil.rmtree(self.dir)
        return []


def inside(args):
    if os.environ.get("E2E_NETNS") != "1" or sorted(n for _, n in socket.if_nameindex()) != ["lo"]:
        refuse("not inside the LR-026 namespace; use `stack.py run`")
    if os.geteuid() == 0:
        refuse("the stack must not run as root")
    if args.path:
        os.environ["PATH"] = args.path
    stack = Stack(args.logs)

    def run_command():
        try:
            stack.up()
            env = stack.env(E2E_BASE_URL=WEB, E2E_API_URL=API, E2E_INBOX_URL=VENDORS,
                            E2E_RUN_ID=stack.run.run_id, E2E_LOGS=str(stack.keep_logs),
                            E2E_IDENTITIES=str(stack.identities))
            # The command is the test runner; it gets no database or Redis URL.
            for name in ("DATABASE_URL", "REDIS_URL", "CELERY_RESULT_URL"):
                env.pop(name, None)
            log(f"running: {' '.join(args.command)}")
            # Tracked like every service: its own children are torn down with it.
            return stack.spawn("command", args.command, env, log_to_file=False).wait()
        except Exception as e:  # noqa: BLE001 - reported, then the stack is torn down
            log(f"FAILED: {e}")
            for name, _ in stack.procs:
                path = stack.logs / f"{name}.log"
                if path.exists():
                    print(f"----- {name}.log (tail) -----\n{path.read_text(errors='replace')[-1500:]}",
                          flush=True)
            return 1

    sys.exit(run_and_tear_down(stack, run_command))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build")
    r = sub.add_parser("run")
    r.add_argument("--user")
    r.add_argument("--logs", default=str(ROOT / "e2e-logs"))
    r.add_argument("command", nargs=argparse.REMAINDER)
    i = sub.add_parser("_inside")
    i.add_argument("--logs", required=True)
    i.add_argument("--path", default="")
    i.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    if getattr(args, "command", None) and args.command[:1] == ["--"]:
        args.command = args.command[1:]
    if args.cmd in ("run", "_inside") and not args.command:
        ap.error("give the command to run after --")
    {"build": cmd_build, "run": cmd_run, "_inside": inside}[args.cmd](args)


if __name__ == "__main__":
    main()
