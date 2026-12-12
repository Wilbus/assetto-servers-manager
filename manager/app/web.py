"""Rendering and response helpers shared by every router.

Feedback to the user is a *toast*. How it travels depends on the request:

* an HTMX request gets it in an `HX-Trigger` header, which the page's toast
  region listens for -- nothing else on the page moves;
* a plain request that renders a page gets it in the template context;
* a redirect carries it across in a short-lived signed cookie, shown by the next
  full page load.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeSerializer

from .instances import Instance
from .services import Services
from .util.text import format_duration, format_lap

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"

templates = Jinja2Templates(directory=str(HERE / "templates"))

FLASH_COOKIE = "acevo_flash"


@dataclass(frozen=True)
class Toast:
    message: str
    kind: str = "success"  # success | error | info


# -- assets ------------------------------------------------------------------- #


@cache
def asset(path: str) -> str:
    """A static URL with a content hash, so it can be cached for good and still
    change the moment the file does."""
    digest = hashlib.sha256((STATIC_DIR / path).read_bytes()).hexdigest()[:10]
    return f"/static/{path}?v={digest}"


templates.env.globals["asset"] = asset


def _connected_for(since: datetime | None) -> str:
    if since is None:
        return "—"
    return format_duration((datetime.now(timezone.utc) - since).total_seconds())


templates.env.filters["lap"] = format_lap
templates.env.filters["connected_for"] = _connected_for


# -- dependencies ------------------------------------------------------------- #


def get_services(request: Request) -> Services:
    return request.app.state.services


Svc = Annotated[Services, Depends(get_services)]


def get_instance(instance_id: str, services: Svc) -> Instance:
    """Path-parameter lookup; an unknown id raises InstanceNotFound (a 404)."""
    return services.store.get(instance_id)


InstanceDep = Annotated[Instance, Depends(get_instance)]


# -- responses ---------------------------------------------------------------- #


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def render(request: Request, template: str, *, toasts: list[Toast] | tuple = (),
           status_code: int = 200, **context) -> HTMLResponse:
    """Render a template, delivering `toasts` the way this request can show them."""
    toasts = list(toasts)
    # Only a full page load shows the flash: an HTMX poll landing first would
    # otherwise eat it without anything on screen to show it in.
    flashed = [] if is_htmx(request) else _read_flash(request)
    response = templates.TemplateResponse(
        request, template, {**context, "toasts": flashed + toasts},
        status_code=status_code)
    # Pages pair with server-routed behaviour (an SSE stream, HTMX endpoints); a
    # cached page would keep running against endpoints that may have changed.
    response.headers["Cache-Control"] = "no-store"
    if flashed:
        response.delete_cookie(FLASH_COOKIE, path="/")
    if toasts and is_htmx(request):
        trigger(response, "toast", {"items": [asdict(t) for t in toasts]})
    return response


def redirect(request: Request, url: str, *toasts: Toast) -> Response:
    """Navigate elsewhere, carrying `toasts` to the page that loads there."""
    if is_htmx(request):
        # A 3xx would be followed inside the XHR and swapped into the target.
        response: Response = Response(status_code=200, headers={"HX-Redirect": url})
    else:
        response = RedirectResponse(url, status_code=303)
    if toasts:
        response.set_cookie(
            FLASH_COOKIE, _flash_signer(request).dumps([asdict(t) for t in toasts]),
            max_age=60, httponly=True, samesite="lax", path="/")
    return response


def notify(request: Request, response: Response, *toasts: Toast) -> Response:
    """Attach toasts to a response that is not a page render (fragments, empty)."""
    if is_htmx(request):
        trigger(response, "toast", {"items": [asdict(t) for t in toasts]})
    return response


def trigger(response: Response, event: str, detail=True) -> None:
    """Add a client event to the response's HX-Trigger header.

    JSON with ensure_ascii: header values must be Latin-1, and the messages are
    full of em dashes.
    """
    current = response.headers.get("HX-Trigger")
    events = json.loads(current) if current else {}
    events[event] = detail
    response.headers["HX-Trigger"] = json.dumps(events, ensure_ascii=True)


def _flash_signer(request: Request) -> URLSafeSerializer:
    return URLSafeSerializer(request.app.state.services.settings.session_secret,
                             salt="acevo-flash")


def _read_flash(request: Request) -> list[Toast]:
    raw = request.cookies.get(FLASH_COOKIE)
    if not raw:
        return []
    try:
        return [Toast(**item) for item in _flash_signer(request).loads(raw)]
    except (BadSignature, TypeError, ValueError):
        return []
