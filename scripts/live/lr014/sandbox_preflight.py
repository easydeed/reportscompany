"""Read-only readiness checks for LR-014's isolated Stripe acceptance run.

Never creates a Stripe object or changes a database. This is preparation,
not proof that checkout, portal, payment or webhook acceptance has passed.
"""
import argparse
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[3]
PRICES = ('STRIPE_PRICE_GROWTH_MONTH', 'STRIPE_PRICE_GROWTH_PLUS_MONTH')


class SandboxStop(ValueError):
    """Allowlisted diagnostics only; never render raw provider/decoder errors."""


def validate(values):
    """Refuse production targets before importing the app or opening a socket."""
    key = values.get('STRIPE_SECRET_KEY', '')
    if not re.fullmatch(r'(?:rk|sk)_test_[A-Za-z0-9]+', key):
        raise SandboxStop('A new sandbox test-mode key is required; live keys are refused.')
    database = urlsplit(values.get('DATABASE_URL', ''))
    if (database.scheme not in ('postgres', 'postgresql')
            or database.hostname != '127.0.0.1' or database.port != 55475
            or database.path != '/lr014_acceptance_20261203' or database.query
            or database.fragment):
        raise SandboxStop('Database must be the dedicated local LR-014 acceptance database.')
    if values.get('WEB_BASE') != 'http://127.0.0.1:3014':
        raise SandboxStop('WEB_BASE must be http://127.0.0.1:3014.')
    if values.get('ENVIRONMENT') != 'development':
        raise SandboxStop('ENVIRONMENT must be development.')
    if values.get('REDIS_URL') != 'redis://127.0.0.1:6379/14':
        raise SandboxStop('Use only the dedicated local Redis database 14.')
    for name in PRICES:
        if not re.fullmatch(r'price_[A-Za-z0-9]+', values.get(name, '')):
            raise SandboxStop('Both sandbox price IDs are required.')
    if values[PRICES[0]] == values[PRICES[1]]:
        raise SandboxStop('Growth and Growth Plus need distinct sandbox prices.')
    if not re.fullmatch(r'bpc_[A-Za-z0-9]+', values.get('STRIPE_PORTAL_CONFIGURATION_ID', '')):
        raise SandboxStop('The explicitly selected sandbox portal configuration is required.')
    if not values.get('STRIPE_WEBHOOK_SECRET', '').startswith('whsec_'):
        raise SandboxStop('The local sandbox webhook forwarding secret is required.')


def load(path):
    from dotenv import dotenv_values

    path = Path(path).absolute()
    if path.is_symlink() or not path.is_file():
        raise SandboxStop('Expected a regular, ignored sandbox credential file.')
    ignored = subprocess.run(['git', '-C', str(path.parent), 'check-ignore', '-q',
                              '--', path.name], capture_output=True)
    if ignored.returncode:
        raise SandboxStop('Sandbox credential file must be git-ignored before reading.')
    raw = path.read_bytes()
    encoding = 'utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    values = dotenv_values(stream=io.StringIO(raw.decode(encoding)), interpolate=False)
    validate(values)
    return values


def check(values):
    # Explicit selection only. Never source worker/.env or any production file.
    validate(values)
    for name in ('DATABASE_URL', 'STRIPE_SECRET_KEY', 'STRIPE_WEBHOOK_SECRET',
                 'STRIPE_PORTAL_CONFIGURATION_ID', 'WEB_BASE', 'ENVIRONMENT',
                 'REDIS_URL', *PRICES):
        os.environ[name] = values[name]
    sys.path.insert(0, str(ROOT / 'apps/api/src'))
    from api.db import db_conn
    from api.services.billing_lock import Budget
    from api.services.billing_purchase_evidence import configuration
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    with db_conn() as (_, cur):
        cur.execute('SET TRANSACTION READ ONLY')
        cur.execute("SET LOCAL statement_timeout='5s'")
        cur.execute("SET LOCAL app.current_user_role='ADMIN'")
        cur.execute('SET LOCAL row_security=off')
        cur.execute('SELECT current_database()')
        if cur.fetchone()[0] != 'lr014_acceptance_20261203':
            raise SandboxStop('Unexpected database identity.')
        cur.execute("SELECT 1 FROM schema_migrations WHERE filename='0073_single_subscription_checkout.sql'")
        if not cur.fetchone():
            raise SandboxStop('Disposable database must be migrated through 0073.')
        cur.execute("SELECT plan_slug,stripe_price_id FROM plans WHERE is_active AND plan_slug IN ('starter','pro')")
        catalog = dict(cur.fetchall())
        if catalog != {'starter': values[PRICES[0]], 'pro': values[PRICES[1]]}:
            raise SandboxStop('Disposable database must map to the two sandbox prices.')
        for table in ('billing_checkout_attempts', 'billing_subscription_periods',
                      'billing_price_aliases', 'billing_webhook_events'):
            cur.execute('SELECT count(*) FROM ' + table + ' WHERE livemode')
            if cur.fetchone()[0]:
                raise SandboxStop('Live-mode data found in the disposable database.')
    with Redis.from_url(values['REDIS_URL'], socket_connect_timeout=1,
                        socket_timeout=1, retry=Retry(NoBackoff(), 0)) as local_redis:
        local_redis.ping()
    # Reuse production validation: two GET prices and one GET configuration.
    # It requires livemode=False, USD 1900/2900 monthly and exact portal policy.
    configuration(Budget(25), False, catalog)
    return {'test_mode': True, 'local_database': True, 'local_redis': True, 'schema': '0073',
            'sandbox_prices_and_portal_valid': True, 'writes_performed': 0,
            'payment_acceptance': 'NOT RUN'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', required=True)
    args = parser.parse_args()
    try:
        values = load(args.env_file)
        # Prevent BaseSettings from falling back to an unrelated .env file.
        if (Path.cwd() / '.env').exists():
            raise SandboxStop('Run from the clean acceptance worktree without a .env file.')
        print(json.dumps(check(values), indent=2))
    except SandboxStop as error:
        print('STOP: ' + str(error), file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        # Provider exceptions may contain credentials, contact data or URLs.
        print('STOP: sandbox preflight incomplete (' + type(error).__name__ + ').', file=sys.stderr)
        sys.exit(1)
