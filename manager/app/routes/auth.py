"""Sign-in, sign-out and the unauthenticated odds and ends."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
)

from ..web import STATIC_DIR, Svc, render

router = APIRouter()


@router.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    return "ok"


@router.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    """Browsers ask for this at the root regardless of the <link> tags."""
    return FileResponse(STATIC_DIR / "favicon.ico")


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, services: Svc):
    if services.auth.is_authenticated(request):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", error=None)


@router.post("/login", response_class=HTMLResponse)
def login(request: Request, services: Svc, password: str = Form("")):
    if not services.auth.check_password(password):
        return render(request, "login.html", error="Incorrect password.")
    response = RedirectResponse("/", status_code=303)
    services.auth.issue(response)
    return response


@router.post("/logout")
def logout(services: Svc):
    response = RedirectResponse("/login", status_code=303)
    services.auth.clear(response)
    return response
