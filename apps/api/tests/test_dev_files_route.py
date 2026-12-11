"""The API serves what the worker's no-R2 fallback stored (LR-026 J3).

Keys look like `reports/<account>/<name>.pdf`. On main the route served only
`reports/<run_id>.pdf` from the PDF scratch directory, so the link the worker
stored 404ed. Outside production it now serves any key under DEV_FILES_DIR,
and nothing outside it; in production it is still 404 for everything.
"""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def store(monkeypatch, tmp_path):
    root = tmp_path / "store"
    (root / "reports" / "acct-1").mkdir(parents=True)
    (root / "reports" / "acct-1" / "Irvine.pdf").write_bytes(b"%PDF-1.7 fixture")
    (tmp_path / "secret.txt").write_text("outside the store")
    monkeypatch.setenv("DEV_FILES_DIR", str(root))
    from api.main import app
    return TestClient(app)


def test_a_stored_key_is_served(store):
    r = store.get("/dev-files/reports/acct-1/Irvine.pdf")
    assert r.status_code == 200
    assert r.content == b"%PDF-1.7 fixture"
    assert r.headers["content-type"] == "application/pdf"


@pytest.mark.parametrize("path", ["/dev-files/reports/acct-1/missing.pdf",
                                  "/dev-files/..%2Fsecret.txt",
                                  "/dev-files/reports/..%2F..%2Fsecret.txt"])
def test_missing_and_escaping_keys_are_404(store, path):
    assert store.get(path).status_code == 404


def test_production_serves_nothing(store, monkeypatch):
    from api.settings import settings
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    assert store.get("/dev-files/reports/acct-1/Irvine.pdf").status_code == 404
