"""The application factory: settings and services in, a FastAPI app out.

    uvicorn --factory app.main:create_app

Nothing is built at import time, so tests can create an app around a temporary
data directory and fake Docker / steamcmd / player probes without touching the
environment. Anything that knows what a track or a car is lives in `games/`.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from .auth import Auth
from .config import Settings, load_settings
from .docker_ctl import DockerController, DockerError
from .instances import InstanceError, InstanceNotFound, InstanceStore
from .mods import ModError
from .routes import ROUTERS
from .services import Services
from .services import history as player_history
from .services.ac_mods import AcModService
from .services.avatars import SteamAvatars
from .services.history import HistoryRecorder, PlayerHistory
from .services.instances import InstanceService
from .services.mods import ModService
from .services.players import PlayerProbe
from .services.roster import RosterWatcher
from .services.schedule import RestartScheduler
from .steam import SteamCmd, SteamError
from .web import STATIC_DIR, Toast, is_htmx, notify, render

# Errors a user can act on: shown to them rather than turned into a 500.
USER_ERRORS = (InstanceError, ModError, SteamError, DockerError)


def build_services(settings: Settings, *, docker: DockerController | None = None,
                   steam: SteamCmd | None = None,
                   players: PlayerProbe | None = None,
                   roster: RosterWatcher | None = None,
                   avatars: SteamAvatars | None = None,
                   history: PlayerHistory | None = None,
                   scheduler: RestartScheduler | None = None) -> Services:
    # The mod stores have to exist before the first upload or catalog read; nothing
    # else creates them, and an absent directory would silently mean "no mods".
    settings.mods_dir.mkdir(parents=True, exist_ok=True)
    settings.ac_mods_dir.mkdir(parents=True, exist_ok=True)
    store = InstanceStore(settings)
    docker = docker or DockerController(settings, store)
    players = players or PlayerProbe(settings.game_host)
    roster = roster or RosterWatcher(store, docker)
    history = history or PlayerHistory(settings.data_dir / player_history.FILENAME)
    instances = InstanceService(settings, store, docker, players, roster, history)
    return Services(
        settings=settings,
        auth=Auth(settings),
        store=store,
        docker=docker,
        steam=steam or SteamCmd(),
        players=players,
        roster=roster,
        avatars=avatars or SteamAvatars(api_key=settings.steam_api_key),
        history=history,
        recorder=HistoryRecorder(instances, history),
        scheduler=scheduler or RestartScheduler(instances, docker),
        instances=instances,
        mods=ModService(settings, store),
        ac_mods=AcModService(settings, store),
    )


def create_app(settings: Settings | None = None, *,
               docker: DockerController | None = None,
               steam: SteamCmd | None = None,
               players: PlayerProbe | None = None,
               roster: RosterWatcher | None = None,
               avatars: SteamAvatars | None = None,
               history: PlayerHistory | None = None,
               scheduler: RestartScheduler | None = None) -> FastAPI:
    services = build_services(settings or load_settings(), docker=docker,
                              steam=steam, players=players, roster=roster,
                              avatars=avatars, history=history,
                              scheduler=scheduler)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Follow running servers' logs for as long as the manager runs, so the
        # Players list never depends on a log Docker may have rotated away. Player
        # counts are recorded the same way: whether or not a page is open. Servers
        # whose time has come are restarted the same way too.
        services.roster.start()
        services.recorder.start()
        services.scheduler.start()
        try:
            yield
        finally:
            services.scheduler.close()
            services.recorder.close()
            services.roster.close()
            services.history.close()

    app = FastAPI(title="Assetto Server Manager", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.state.services = services
    app.state.auth = services.auth  # read by the requires_auth dependency

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    for router in ROUTERS:
        app.include_router(router)

    @app.middleware("http")
    async def cache_versioned_assets(request: Request, call_next) -> Response:
        response = await call_next(request)
        # asset() stamps every static URL with a content hash, so a versioned
        # request can be cached for good: a changed file gets a new URL.
        if request.url.path.startswith("/static/") and "v" in request.query_params:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    blocked = services.settings.blocked_client
    if blocked:
        # Added last, so it runs first: nothing is served to a blocked client.
        @app.middleware("http")
        async def refuse_blocked_client(request: Request, call_next) -> Response:
            if request.client and request.client.host == blocked:
                return Response("Forbidden", status_code=403)
            return await call_next(request)

    async def not_found(request: Request, exc: Exception) -> Response:
        return _error(request, exc, 404, "Not found")

    async def user_error(request: Request, exc: Exception) -> Response:
        return _error(request, exc, 400, "Something went wrong")

    # Handlers are matched by walking the exception's MRO, so the more specific
    # InstanceNotFound wins over InstanceError.
    app.add_exception_handler(InstanceNotFound, not_found)
    for error_class in USER_ERRORS:
        app.add_exception_handler(error_class, user_error)
    return app


def _error(request: Request, exc: Exception, status_code: int, title: str) -> Response:
    if is_htmx(request):
        # Nothing to swap: say what happened and leave the page as it is.
        response = Response(status_code=status_code, headers={"HX-Reswap": "none"})
        return notify(request, response, Toast(str(exc), "error"))
    return render(request, "error.html", status_code=status_code, title=title,
                  message=str(exc))
