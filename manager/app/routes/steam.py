"""Installing the dedicated servers with steamcmd, followed live over SSE; and
players' Steam avatars, for the Players list."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse

from ..auth import requires_auth
from ..games import DEFAULT_GAME, GAMES
from ..services.avatars import is_steam_id
from ..steam import Job, SteamError
from ..streams import SSE_HEADERS, drain, sse
from ..web import STATIC_DIR, Svc, Toast, is_htmx, notify, redirect, render, trigger

AVATAR_PLACEHOLDER = (STATIC_DIR / "avatar.svg").read_bytes()

router = APIRouter(dependencies=[Depends(requires_auth)])


def status_frame(job: Job | None) -> str:
    """The job's summary state, sent before anything streams so a page loaded
    mid-job (or after it finished) can render the badge and guard form."""
    if job is None:
        state, exit_code, needs_guard, title = "idle", None, False, ""
    elif job.finished:
        state, exit_code, needs_guard, title = ("finished", job.exit_code, False,
                                                job.title)
    else:
        state, exit_code, needs_guard, title = ("running", None, job.needs_guard,
                                                job.title)
    return sse("status", json.dumps({
        "title": title, "state": state,
        "exit_code": exit_code, "needs_guard": needs_guard,
    }))


@router.get("/steam", response_class=HTMLResponse)
def steam_page(request: Request, services: Svc):
    installs = []
    for key, game in GAMES.items():
        game_dir = game.game_dir_in(services.settings.library_dir)
        installs.append({"game": game, "game_dir": game_dir,
                         "installed": game.is_installed(game_dir),
                         "testid": "install" if key == DEFAULT_GAME
                         else f"install-{key}"})
    return render(request, "steam.html", installs=installs,
                  library=services.settings.host_library_dir,
                  have_credentials=bool(services.settings.steam_user))


@router.post("/steam/install")
def steam_install(request: Request, services: Svc, key: str = Form(DEFAULT_GAME, alias="game"),
                  verify_files: str = Form("")):
    settings = services.settings
    try:
        if (game := GAMES.get(key)) is None:
            raise SteamError(f"Unknown game {key!r}")
        services.steam.install_app(
            library=settings.library_dir,
            app_id=game.APP_ID,
            target=game.game_dir_in(settings.library_dir),
            username=settings.steam_user,
            password=settings.steam_pass,
            validate=bool(verify_files),
            title=f"Installing {game.DISPLAY_NAME}",
        )
    except SteamError as exc:
        toast = Toast(str(exc), "error")
        if not is_htmx(request):
            return redirect(request, "/steam", toast)
        return notify(request, PlainTextResponse("", status_code=400), toast)

    toast = Toast(f"Started installing {game.DISPLAY_NAME}.")
    if not is_htmx(request):
        return redirect(request, "/steam", toast)
    # The page reconnects its job stream on this event instead of reloading.
    response = notify(request, PlainTextResponse(""), toast)
    trigger(response, "steam-job-started")
    return response


@router.post("/steam/guard")
def steam_guard(services: Svc, code: str = Form(...)):
    """Answer the Steam Guard prompt. The form posts via HTMX into a small message
    slot; hiding the form itself rides the guard-accepted stream event, so nothing
    else on the page (input state, log scroll) is disturbed."""
    job = services.steam.job
    if job is None:
        return PlainTextResponse("No Steam job is running", status_code=400)
    try:
        job.send(code)
    except SteamError as exc:
        return PlainTextResponse(str(exc), status_code=400)
    return HTMLResponse("")


@router.post("/steam/cancel")
def steam_cancel(request: Request, services: Svc):
    if services.steam.job:
        services.steam.job.cancel()
    toast = Toast("Cancelling the Steam job.", "info")
    if not is_htmx(request):
        return redirect(request, "/steam", toast)
    return notify(request, PlainTextResponse(""), toast)


@router.get("/steam/job/stream")
async def steam_job_stream(services: Svc):
    """Steamcmd job as an SSE stream: a status frame, the buffered log, then live
    line/guard events until the job exits. The page never repaints itself, which
    is what keeps log scroll and half-typed Guard codes alive."""
    job = services.steam.job

    if job is None:
        async def idle_only():
            # The client closes the EventSource on an idle status, so ending the
            # stream here cannot turn into a reconnect loop.
            yield status_frame(None)
        return StreamingResponse(idle_only(), media_type="text/event-stream",
                                 headers=SSE_HEADERS)

    async def events():
        queue, replay = job.subscribe()
        try:
            yield status_frame(job)
            for line in replay:
                yield sse("line", line)
            # Not `if job.finished: return` -- a job finishing just after we
            # subscribed has its last lines in the queue, not in the replay.
            async for frame in drain(queue):
                yield frame
        finally:
            job.unsubscribe(queue)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers=SSE_HEADERS)


# -- avatars ------------------------------------------------------------------ #


@router.get("/steam/avatars/{steam_id}")
def avatar(steam_id: str, services: Svc) -> Response:
    """A player's Steam avatar, or a placeholder when it cannot be had right now.

    The browser keeps either for as long as the manager does, so a Players list
    re-rendered every 5 s does not ask again.
    """
    if not is_steam_id(steam_id):
        raise HTTPException(status_code=404)
    avatars = services.avatars
    found = avatars.get(steam_id)
    if found is None:
        body, media_type, max_age = AVATAR_PLACEHOLDER, "image/svg+xml", avatars.failure_ttl
    else:
        body, media_type, max_age = found.body, found.content_type, avatars.ttl
    return Response(body, media_type=media_type,
                    headers={"Cache-Control": f"private, max-age={int(max_age)}"})
