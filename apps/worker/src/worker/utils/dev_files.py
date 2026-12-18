"""Where a file goes when R2 is not configured: local dev and the LR-026 stack.

Every copy of the old fallback returned `http://localhost:10000/dev-files/<key>`,
a port nothing listens on there and a key shape the API's dev-files route never
served, so a report generated without R2 said "ready" and its link went nowhere.

Now the file is copied under DEV_FILES_DIR at its object key, and the link is on
this deployment's own API (API_BASE_URL), which serves that directory outside
production (api/routes/devfiles.py, the same containment rule). Production has
R2 credentials and never reaches this.
"""
import os
import shutil
from urllib.parse import quote

DEFAULT_DIR = "/tmp/mr_reports/dev-files"
DEFAULT_API_BASE = "http://localhost:10000"


def root() -> str:
    return os.path.realpath(os.getenv("DEV_FILES_DIR") or DEFAULT_DIR)


def path_for(key: str):
    """The file for `key` inside the store, or None if the key would leave it."""
    base = root()
    path = os.path.realpath(os.path.join(base, key))
    return path if path.startswith(base + os.sep) else None


def store(local_path: str, key: str) -> str:
    dest = path_for(key)
    if dest is None:
        raise ValueError(f"dev-files key leaves the store: {key!r}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copyfile(local_path, dest)
    api = (os.getenv("API_BASE_URL") or DEFAULT_API_BASE).rstrip("/")
    return f"{api}/dev-files/{quote(key)}"
