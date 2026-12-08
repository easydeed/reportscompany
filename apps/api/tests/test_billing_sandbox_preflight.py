"""Acceptance harness must reject production inputs before any network access."""
from pathlib import Path
from types import SimpleNamespace
import pytest
from scripts.live.lr014 import sandbox_preflight as preflight
from scripts.live.lr014.sandbox_preflight import validate


def config():
    return {'STRIPE_SECRET_KEY': 'rk_test_fixture',
            'DATABASE_URL': 'postgresql://postgres@127.0.0.1:55475/lr014_acceptance_20261203',
            'WEB_BASE': 'http://127.0.0.1:3014', 'ENVIRONMENT': 'development',
            'REDIS_URL': 'redis://127.0.0.1:6384/14',
            'STRIPE_PRICE_GROWTH_MONTH': 'price_growth',
            'STRIPE_PRICE_GROWTH_PLUS_MONTH': 'price_plus',
            'STRIPE_PORTAL_CONFIGURATION_ID': 'bpc_sandbox',
            'STRIPE_WEBHOOK_SECRET': 'whsec_fixture'}


@pytest.mark.parametrize('name,value', [
    ('STRIPE_SECRET_KEY', 'rk_live_fixture'),
    ('STRIPE_SECRET_KEY', 'sk_live_fixture'),
    ('STRIPE_SECRET_KEY', 'rk_test_fixture\nextra'),
    ('DATABASE_URL', 'postgresql://postgres@production.example/lr014_acceptance_20261203'),
    ('DATABASE_URL', 'postgresql://postgres@127.0.0.1:55475/mr_staging_db'),
    ('DATABASE_URL', config()['DATABASE_URL'] + '?host=production.example'),
    ('WEB_BASE', 'https://trendyreports.io'),
    ('REDIS_URL', 'redis://production.example/14'),
    ('ENVIRONMENT', 'production'),
    ('STRIPE_PRICE_GROWTH_MONTH', 'prod_wrong'),
    ('STRIPE_PORTAL_CONFIGURATION_ID', ''),
    ('STRIPE_WEBHOOK_SECRET', ''),
])
def test_refuses_unsafe_acceptance_configuration(name, value):
    values = config()
    values[name] = value
    with pytest.raises(ValueError):
        preflight.check(values)


def test_accepts_explicit_local_sandbox_configuration():
    validate(config())


def test_prices_must_be_distinct():
    values = config()
    values['STRIPE_PRICE_GROWTH_PLUS_MONTH'] = values['STRIPE_PRICE_GROWTH_MONTH']
    with pytest.raises(ValueError, match='distinct'):
        validate(values)


@pytest.mark.parametrize('encoding', ['utf-8-sig', 'utf-16'])
def test_ignored_file_supports_windows_encodings(tmp_path, monkeypatch, encoding):
    path = tmp_path / '.env.lr014-sandbox'
    path.write_text('\n'.join(f'{name}={value}' for name, value in config().items()),
                    encoding=encoding)
    monkeypatch.setattr(preflight.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=0))
    assert preflight.load(path) == config()


def test_unignored_file_is_refused_before_reading(tmp_path, monkeypatch):
    path = tmp_path / '.env.lr014-sandbox'
    path.touch()
    monkeypatch.setattr(preflight.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1))
    def forbidden_read(*args):
        pytest.fail('Unignored credential contents must never be read')
    monkeypatch.setattr(Path, 'read_bytes', forbidden_read)
    with pytest.raises(ValueError, match='git-ignored'):
        preflight.load(path)
