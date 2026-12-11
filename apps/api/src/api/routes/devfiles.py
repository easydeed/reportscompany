from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
import mimetypes
import os
from ..settings import settings

router = APIRouter()
BASE = "/tmp/mr_reports"


def _refuse_in_production():
    """S2: every dev-files route is 404 in production, so probes can't confirm it exists."""
    if settings.ENVIRONMENT == "production":
        raise HTTPException(status_code=404, detail="Not Found")

@router.get("/dev-files/reports/{run_id}.pdf")
def dev_pdf(run_id: str):
    """Dev-only route: serves PDFs without auth for easy browser testing.

    S2 — Disabled entirely in production. Returns 404 so production probes
    can't confirm the route exists. The middleware (_PUBLIC_PREFIXES) still
    skips auth for /dev-files/, but this handler will refuse to serve in
    production (defense-in-depth).
    """
    _refuse_in_production()
    path = os.path.join(BASE, f"{run_id}.pdf")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path, media_type="application/pdf", filename=f"report-{run_id}.pdf")


# LR-026: the worker's no-R2 fallback (worker/utils/dev_files.py) copies a file to
# DEV_FILES_DIR at its object key and stores a link to this route. Same default
# directory and the same containment rule as the worker.
DEV_FILES_DEFAULT_DIR = "/tmp/mr_reports/dev-files"


@router.get("/dev-files/{key:path}")
def dev_file(key: str):
    """Dev-only, like the route above: 404 in production, and nothing outside the store."""
    _refuse_in_production()
    root = os.path.realpath(os.getenv("DEV_FILES_DIR") or DEV_FILES_DEFAULT_DIR)
    path = os.path.realpath(os.path.join(root, key))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="File not found")
    media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=os.path.basename(path))
