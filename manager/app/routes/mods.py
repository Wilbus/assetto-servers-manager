"""The mod store page and its actions.

Every action answers with the whole page and a toast. HTMX forms select just the
package list out of it, so the upload form (and a file still picked in it) stays
put; without JavaScript the same response is simply the next page.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse

from ..auth import requires_auth
from ..mods import ModError
from ..services.mods import Outcome
from ..web import Svc, Toast, render

router = APIRouter(dependencies=[Depends(requires_auth)])

UPLOAD_CHUNK = 1024 * 1024


def _page(request: Request, services: Svc, outcome: Outcome | None = None):
    toasts = [Toast(outcome.message, outcome.kind)] if outcome else []
    return render(request, "mods.html", packages=services.mods.packages(),
                  store_dir=services.mods.store_dir, toasts=toasts)


def _run(request: Request, services: Svc, action, *args) -> HTMLResponse:
    try:
        outcome = action(*args)
    except ModError as exc:
        outcome = Outcome(str(exc), "error")
    return _page(request, services, outcome)


@router.get("/mods", response_class=HTMLResponse)
def mods_page(request: Request, services: Svc):
    return _page(request, services)


@router.post("/mods/upload", response_class=HTMLResponse)
async def mods_upload(request: Request, services: Svc,
                      archive: UploadFile = File(...)):
    if not archive.filename:
        return _page(request, services, Outcome("No file was selected.", "error"))

    # Spool to disk first: a car pack is far too big to hold in memory, and the
    # zip checks need to seek.
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        staged = Path(tmp.name)
        while chunk := await archive.read(UPLOAD_CHUNK):
            tmp.write(chunk)
    try:
        return _run(request, services, services.mods.upload, archive.filename,
                    staged)
    finally:
        staged.unlink(missing_ok=True)


@router.post("/mods/rescan", response_class=HTMLResponse)
def mods_rescan(request: Request, services: Svc, name: str = Form(...)):
    return _run(request, services, services.mods.rescan, name)


@router.post("/mods/edit", response_class=HTMLResponse)
def mods_edit(request: Request, services: Svc, name: str = Form(...),
              car_id: str = Form(...), display_name: str = Form("")):
    return _run(request, services, services.mods.edit, name, car_id, display_name)


@router.post("/mods/delete", response_class=HTMLResponse)
def mods_delete(request: Request, services: Svc, name: str = Form(...)):
    return _run(request, services, services.mods.delete, name)
