"""Single-admin password auth backed by a signed cookie.

There is no user database on purpose: one operator, one password from the
environment. The cookie carries nothing but an issue timestamp -- it is a bearer
token, not a claims document.
"""

from __future__ import annotations

import secrets

from fastapi import HTTPException, Request, status
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .config import Settings

COOKIE_NAME = "acevo_session"
PUBLIC_PATHS = ("/login", "/static", "/healthz")


class Auth:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._serializer = URLSafeTimedSerializer(
            settings.session_secret, salt="acevo-manager-session")

    def check_password(self, candidate: str) -> bool:
        # Constant-time so the response time does not leak the prefix length.
        return secrets.compare_digest(candidate, self.settings.admin_password)

    def issue(self, response) -> None:
        token = self._serializer.dumps("admin")
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=self.settings.session_max_age,
            httponly=True,
            samesite="lax",
            # Not `secure`: this is typically served over plain HTTP on a LAN and a
            # secure cookie would simply never be sent back. Put TLS on the proxy.
        )

    def clear(self, response) -> None:
        response.delete_cookie(COOKIE_NAME)

    def is_authenticated(self, request: Request) -> bool:
        token = request.cookies.get(COOKIE_NAME)
        if not token:
            return False
        try:
            self._serializer.loads(token, max_age=self.settings.session_max_age)
        except (BadSignature, SignatureExpired):
            return False
        return True


def requires_auth(request: Request) -> None:
    """Route dependency. Redirects browsers, 401s anything else."""
    auth: Auth = request.app.state.auth
    if auth.is_authenticated(request):
        return
    if request.headers.get("hx-request"):
        # Let HTMX bounce the whole page rather than swapping a login form into a
        # fragment slot.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"HX-Redirect": "/login"},
        )
    raise HTTPException(
        status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        headers={"Location": "/login"},
    )


def login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
