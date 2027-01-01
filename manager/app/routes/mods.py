"""The mod stores, a tab of the Mods page for each game, and their actions.

Every action answers with the whole page and a toast. HTMX forms select just the
package list out of it, so the upload form (and a file still picked in it) stays
put; without JavaScript the same response is simply the next page.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import HTMLResponse, Response

from ..auth import requires_auth
from ..games import DEFAULT_GAME, GAMES, ac
from ..mods import ModError
from ..services.mods import Outcome
from ..web import Svc, Toast, render

router = APIRouter(dependencies=[Depends(requires_auth)])

UPLOAD_CHUNK = 1024 * 1024


def _page(request: Request, services: Svc, outcome: Outcome | None = None,
          game: str = DEFAULT_GAME):
    toasts = [Toast(outcome.message, outcome.kind)] if outcome else []
    store, template = ((services.ac_mods, "mods_ac.html") if game == ac.KEY
                       else (services.mods, "mods.html"))
    return render(request, template, packages=store.packages(), games=GAMES,
                  tab=game, store_dir=store.store_dir, toasts=toasts)


def _run(request: Request, services: Svc, action, *args,
         game: str = DEFAULT_GAME) -> HTMLResponse:
    try:
        outcome = action(*args)
    except ModError as exc:
        outcome = Outcome(str(exc), "error")
    return _page(request, services, outcome, game)


@router.get("/mods", response_class=HTMLResponse)
def mods_page(request: Request, services: Svc, game: str = Query(DEFAULT_GAME)):
    return _page(request, services, game=game if game in GAMES else DEFAULT_GAME)


@router.get("/mods/picture")
def mods_picture(services: Svc, package: str, kind: str, id: str, layout: str = ""):
    """An Assetto Corsa car's or track's own picture."""
    if (found := services.ac_mods.picture(package, kind, id, layout)) is None:
        raise HTTPException(404, "No such picture")
    content, content_type = found
    return Response(content, media_type=content_type, headers={
        "Cache-Control": "private, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff"})


@router.post("/mods/upload", response_class=HTMLResponse)
async def mods_upload(request: Request, services: Svc,
                      archive: UploadFile = File(...),
                      game: str = Form(DEFAULT_GAME)):
    if not archive.filename:
        return _page(request, services, Outcome("No file was selected.", "error"),
                     game)
    store = services.ac_mods if game == ac.KEY else services.mods

    # Spool to disk first: a car pack is far too big to hold in memory, and the
    # zip checks need to seek.
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        staged = Path(tmp.name)
        while chunk := await archive.read(UPLOAD_CHUNK):
            tmp.write(chunk)
    try:
        return _run(request, services, store.upload, archive.filename, staged,
                    game=game)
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
def mods_delete(request: Request, services: Svc, name: str = Form(...),
                game: str = Form(DEFAULT_GAME)):
    store = services.ac_mods if game == ac.KEY else services.mods
    return _run(request, services, store.delete, name, game=game)
