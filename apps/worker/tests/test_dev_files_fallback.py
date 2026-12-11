"""Without R2 credentials, a stored report link must open (LR-026 J3).

On main every copy of the fallback returned
`http://localhost:10000/dev-files/<key>`: a port nothing listens on in the e2e
stack (or anywhere but an old local setup), and a key shape the API's
dev-files route never served. A report generated without R2 said "ready" and
its PDF link went nowhere. The fallback now copies the file under
DEV_FILES_DIR at its key and links it on this deployment's own API.
"""
import importlib

import pytest


@pytest.fixture
def no_r2(monkeypatch, tmp_path):
    for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEV_FILES_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("API_BASE_URL", "http://127.0.0.1:18000")
    src = tmp_path / "run.pdf"
    src.write_bytes(b"%PDF-1.7 fixture")
    return tmp_path, src


@pytest.mark.parametrize("module", ["worker.tasks", "worker.property_tasks.property_report"])
def test_the_link_is_on_this_api_and_the_file_is_there(no_r2, module):
    tmp_path, src = no_r2
    mod = importlib.import_module(module)
    for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        if hasattr(mod, name):
            setattr(mod, name, "")
    key = "reports/acct-1/Irvine_MarketSnapshot_2026.pdf"
    url = mod.upload_to_r2(str(src), key)
    assert url == f"http://127.0.0.1:18000/dev-files/{key}"
    assert (tmp_path / "store" / key).read_bytes() == b"%PDF-1.7 fixture"


def test_a_key_that_climbs_out_of_the_store_is_refused(no_r2):
    _, src = no_r2
    from worker.utils import dev_files
    with pytest.raises(ValueError):
        dev_files.store(str(src), "../outside.pdf")
