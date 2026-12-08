"""Route adapter/worker-thread contract; purchase semantics use real-PG tests."""
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import billing
from api.services import billing_purchase


def client():
    app = FastAPI()
    app.include_router(billing.router)
    app.dependency_overrides[billing.require_account_id] = lambda: 'fixture-account'

    @app.get('/health')
    async def health():
        return {'ok': True}
    return TestClient(app)


def test_checkout_passes_account_and_plan_to_durable_service(monkeypatch):
    calls = []
    monkeypatch.setattr(billing_purchase, 'checkout', lambda aid, slug:
        calls.append((aid, slug)) or {'url': 'https://checkout.stripe.com/fixture'})
    response = client().post('/v1/billing/checkout', json={'plan_slug': 'starter'})
    assert response.status_code == 200
    assert calls == [('fixture-account', 'starter')]


def test_portal_passes_authenticated_account(monkeypatch):
    calls = []
    monkeypatch.setattr(billing_purchase, 'portal', lambda aid:
        calls.append(aid) or {'url': 'https://billing.stripe.com/fixture'})
    assert client().get('/v1/billing/portal').status_code == 200
    assert calls == ['fixture-account']


def test_slow_checkout_does_not_block_health(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def slow(*args):
        entered.set()
        assert release.wait(3)
        return {'url': 'https://checkout.stripe.com/fixture'}
    monkeypatch.setattr(billing_purchase, 'checkout', slow)
    with client() as browser, ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(browser.post, '/v1/billing/checkout', json={'plan_slug': 'starter'})
        try:
            assert entered.wait(2)
            assert browser.get('/health').json() == {'ok': True}
            assert not pending.done()
        finally:
            release.set()
        assert pending.result(timeout=3).status_code == 200
