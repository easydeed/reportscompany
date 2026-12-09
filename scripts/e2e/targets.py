"""LR-026 §3.2: the e2e launcher only ever writes to targets it created for this run.

Three layers, each refusing BEFORE any connection is made:

1. `preflight(env)` refuses the launcher's own environment if it carries a live
   credential shape, a DATABASE_URL/REDIS_URL-style setting naming a
   non-loopback host, or an ENVIRONMENT other than unset/"e2e". An operator who
   runs this from a production shell gets a refusal, not a run.
2. `child_env(run, extra)` builds every child process's environment from an
   explicit allowlist. Inherited database, Redis, Celery, R2 and vendor
   settings never reach the stack.
3. `Run` owns exactly one Postgres DSN and one Redis URL. `verify_db` and
   `verify_redis` refuse any other target without connecting, then make one
   bounded, read-only identity read of the run marker before a write proceeds.

The launcher also runs inside a network namespace with only `lo`
(`netns.py`), so even a target that slipped past all three is unreachable
unless it listens on this run's loopback.
"""
import os
import re
import uuid
from dataclasses import dataclass, field
from urllib.parse import parse_qs, quote, unquote, urlsplit

LOOPBACK = ("127.0.0.1", "localhost", "::1")

# Values that look like a real credential. Test-mode Stripe keys are not here on
# purpose: the per-PR stack uses none, and the live-contract lane is separate.
LIVE_SHAPES = (
    ("a live Stripe key", re.compile(r"\b(sk|rk|pk)_live_[A-Za-z0-9]")),
    ("a SendGrid API key", re.compile(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}")),
    ("a Twilio account SID", re.compile(r"\bAC[0-9a-f]{32}\b")),
)

# Settings whose value names a stateful target. Any of these pointing off this
# machine means the shell belongs to a deployed environment.
TARGET_NAMES = re.compile(
    r"^(DATABASE_URL|TEST_DATABASE_URL|.*_DATABASE_URL|REDIS_URL|TEST_REDIS_URL|.*_REDIS_URL|"
    r"CELERY_[A-Z_]*URL|BROKER_URL|PG(HOST|HOSTADDR|SERVICE))$")

# The only variables a child inherits from the launcher. Everything else in the
# child's environment is set explicitly by the launcher.
INHERITED = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "TERM",
             "PLAYWRIGHT_BROWSERS_PATH", "E2E_CHROMIUM_EXECUTABLE", "E2E_NETNS", "CI", "GITHUB_ACTIONS")


class TargetRefused(RuntimeError):
    """Nothing was connected to and nothing was written."""


# libpq lets a URL's query (and its environment) override the authority: a URL whose
# host is 127.0.0.1 can still connect elsewhere through ?host=, ?hostaddr=, ?port=,
# ?service= or a socket path, or name several hosts. Codex, #346 review.
REDIRECT_KEYS = {"host", "hostaddr", "port", "service", "servicefile", "passfile",
                 "unix_socket_path", "path", "socket"}


def _redirects(value):
    """Why a target URL could connect somewhere other than its visible host, or None."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return "unparseable"
    if "," in parts.netloc:
        return "names several hosts"
    query = {k.lower(): v for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
    # pinned_dsn's own `hostaddr=127.0.0.1` pins TCP to loopback; any other override redirects.
    if query.get("hostaddr") == ["127.0.0.1"]:
        query.pop("hostaddr")
    if set(query) & REDIRECT_KEYS:
        return "carries a host, port, service or socket override in its query"
    return None


def pinned_dsn(user, password, port, db):
    """The only DSN shape this launcher connects with: TCP to 127.0.0.1, with hostaddr
    pinned so a PGHOSTADDR in the environment cannot redirect it."""
    auth = quote(user, safe="") + (":" + quote(password, safe="") if password else "")
    return f"postgresql://{auth}@127.0.0.1:{int(port)}/{quote(db, safe='')}?hostaddr=127.0.0.1"


def admit_db_url(url):
    """(user, password, port, database) from an operator-supplied PostgreSQL URL, or
    TargetRefused. Never connects. Callers connect only with pinned_dsn(...) built
    from the result, never with the original string."""
    try:
        parts = urlsplit(url or "")
        port = parts.port or 5432
    except ValueError:
        raise TargetRefused("database URL is not valid; nothing was connected") from None
    if parts.scheme not in ("postgres", "postgresql"):
        raise TargetRefused("database URL is not a postgresql:// URL; nothing was connected")
    if parts.query or parts.fragment or _redirects(url):
        raise TargetRefused("database URL carries query parameters that can redirect libpq; "
                            "nothing was connected")
    if parts.hostname not in ("127.0.0.1", "localhost"):
        raise TargetRefused("database URL is not a loopback TCP host; nothing was connected")
    db = unquote(parts.path.lstrip("/")) or "postgres"
    if "/" in db:
        raise TargetRefused("database URL path is not a single database name; nothing was connected")
    return unquote(parts.username or "postgres"), unquote(parts.password or ""), port, db


def _host(value):
    try:
        parts = urlsplit(value)
        return parts.hostname if parts.scheme else None
    except ValueError:
        return "<unparseable>"


def preflight(env):
    """Refuse a launcher environment that could belong to a deployed system."""
    problems = []
    environment = env.get("ENVIRONMENT")
    if environment not in (None, "", "e2e"):
        problems.append("ENVIRONMENT is set to something other than 'e2e'")
    for name, value in sorted(env.items()):
        for label, shape in LIVE_SHAPES:
            if shape.search(value or ""):
                problems.append(f"{name} holds {label}")
        if TARGET_NAMES.match(name) and value:
            host = _host(value) if "://" in value else value
            if host not in LOOPBACK:
                problems.append(f"{name} names a non-loopback target")
            elif "://" in value and _redirects(value):
                problems.append(f"{name} {_redirects(value)}")
    if problems:
        # Names only: values are never echoed.
        raise TargetRefused("e2e stack refused, nothing was started: " + "; ".join(problems))


@dataclass(frozen=True)
class Run:
    run_id: str
    pg_port: int
    redis_port: int
    db_name: str = "market_reports"
    user: str = "postgres"
    password: str = field(default="", repr=False)
    marker_table: str = field(default="e2e_run_identity", repr=False)

    @classmethod
    def new(cls, pg_port, redis_port):
        return cls(str(uuid.uuid4()), pg_port, redis_port)

    @property
    def admin_dsn(self):
        return pinned_dsn(self.user, self.password, self.pg_port, "postgres")

    @property
    def dsn(self):
        return pinned_dsn(self.user, self.password, self.pg_port, self.db_name)

    @property
    def redis_url(self):
        return f"redis://127.0.0.1:{self.redis_port}/0"

    @property
    def redis_marker_key(self):
        return "e2e:run_identity"


def _require_owned(kind, url, owned):
    # Exact match only: no host aliases, no extra parameters, no other database.
    if url != owned:
        raise TargetRefused(f"{kind} target is not this run's own; nothing was connected")


def verify_db(run, dsn, connect=None):
    """Refuse an unowned DSN without connecting; then a bounded, read-only marker read."""
    _require_owned("database", dsn, run.dsn)
    if connect is None:
        import psycopg
        connect = psycopg.connect
    with connect(dsn, connect_timeout=3, autocommit=True,
                 options="-c default_transaction_read_only=on -c statement_timeout=2000") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (run.marker_table,))
            if not cur.fetchone()[0]:
                raise TargetRefused("database has no run marker; refusing to write to it")
            cur.execute(f"SELECT run_id::text FROM {run.marker_table}")
            rows = [r[0] for r in cur.fetchall()]
    if rows != [run.run_id]:
        raise TargetRefused("database run marker does not match this run; refusing to write to it")


def verify_redis(run, url, client_factory=None):
    """Refuse an unowned URL without connecting; then a bounded marker GET."""
    _require_owned("redis", url, run.redis_url)
    if client_factory is None:
        import redis
        client_factory = redis.Redis.from_url
    client = client_factory(url, socket_connect_timeout=2, socket_timeout=2, decode_responses=True)
    try:
        if client.get(run.redis_marker_key) != run.run_id:
            raise TargetRefused("redis run marker missing or does not match this run; refusing to use it")
    finally:
        client.close()


def write_db_marker(run, connect=None):
    """Called once, on the database this run's own initdb just created."""
    if connect is None:
        import psycopg
        connect = psycopg.connect
    with connect(run.dsn, connect_timeout=3, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE TABLE {run.marker_table} (run_id uuid PRIMARY KEY, "
                        "created_at timestamptz NOT NULL DEFAULT now())")
            cur.execute(f"INSERT INTO {run.marker_table} (run_id) VALUES (%s)", (run.run_id,))


def write_redis_marker(run, client_factory=None):
    if client_factory is None:
        import redis
        client_factory = redis.Redis.from_url
    client = client_factory(run.redis_url, socket_connect_timeout=2, socket_timeout=2)
    try:
        if not client.set(run.redis_marker_key, run.run_id, nx=True):
            raise TargetRefused("redis already holds a run marker; it is not this run's fresh instance")
    finally:
        client.close()


def child_env(parent, extra):
    """Allowlisted inheritance plus explicit settings; nothing else crosses."""
    env = {k: parent[k] for k in INHERITED if k in parent}
    env.update(extra)
    preflight({k: v for k, v in env.items() if k != "ENVIRONMENT"})
    return env
