"""FastAPI application: routes and page rendering.

This module is deliberately game-agnostic. Anything that knows what a track or a
car is lives behind the adapter returned by `instance.adapter`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import acevo_args

from .auth import Auth, requires_auth
from .config import load_settings
from .docker_ctl import DockerController, DockerError
from .games import DEFAULT_GAME, all_adapters, get_adapter
from .instances import Instance, InstanceError, InstanceStore
from .steam import SteamCmd, SteamError, is_installed

HERE = Path(__file__).resolve().parent

app = FastAPI(title="Game Server Manager", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

templates = Jinja2Templates(directory=str(HERE / "templates"))

settings = load_settings()
store = InstanceStore(settings)
docker_ctl = DockerController(settings, store)
steamcmd = SteamCmd()

app.state.auth = Auth(settings)
app.state.settings = settings

guard = Depends(requires_auth)


def render(request: Request, template: str, **context) -> HTMLResponse:
    return templates.TemplateResponse(request, template, context)


def _instance(instance_id: str) -> Instance:
    return store.get(instance_id)


def _rows() -> list[dict]:
    """Instance list with live status pulled from Docker, never from memory."""
    rows = []
    for instance in store.list():
        try:
            cfg = store.load_config(instance)
        except InstanceError:
            cfg = {}
        try:
            status = docker_ctl.status(instance)
            error = None
        except DockerError as exc:
            status, error = None, str(exc)
        rows.append({
            "instance": instance,
            "status": status,
            "error": error,
            "summary": instance.adapter.summary(cfg) if cfg else {},
            "ports": instance.adapter.ports(cfg) if cfg else [],
        })
    return rows


# --------------------------------------------------------------------------- #
# auth
# --------------------------------------------------------------------------- #


@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    return "ok"


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    """Browsers ask for this at the root regardless of the <link> tags."""
    return FileResponse(HERE / "static" / "favicon.ico")


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if app.state.auth.is_authenticated(request):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", error=None)


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, password: str = Form("")):
    if not app.state.auth.check_password(password):
        return render(request, "login.html", error="Incorrect password.")
    response = RedirectResponse("/", status_code=303)
    app.state.auth.issue(response)
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    app.state.auth.clear(response)
    return response


# --------------------------------------------------------------------------- #
# instance list
# --------------------------------------------------------------------------- #


@app.get("/", response_class=HTMLResponse, dependencies=[guard])
def index(request: Request):
    return render(request, "index.html", rows=_rows(),
                  library=settings.host_library_dir,
                  job=steamcmd.job)


@app.get("/instances/rows", response_class=HTMLResponse, dependencies=[guard])
def rows_fragment(request: Request):
    """Polled by HTMX so status stays live without a websocket."""
    return render(request, "_rows.html", rows=_rows())


@app.get("/instances/new", response_class=HTMLResponse, dependencies=[guard])
def new_form(request: Request):
    return render(request, "new.html", games=all_adapters(),
                  default_game=DEFAULT_GAME, error=None,
                  library=settings.host_library_dir)


@app.post("/instances/new", dependencies=[guard])
def create_instance(request: Request, name: str = Form(...),
                    game: str = Form(DEFAULT_GAME),
                    steam_library: str = Form("")):
    try:
        adapter = get_adapter(game)
    except KeyError as exc:
        return render(request, "new.html", games=all_adapters(),
                      default_game=DEFAULT_GAME, error=str(exc),
                      library=settings.host_library_dir)

    instance = store.create(name=name, game=adapter.key,
                            steam_library=steam_library.strip() or None)
    return RedirectResponse(f"/instances/{instance.id}/edit", status_code=303)


# --------------------------------------------------------------------------- #
# editing
# --------------------------------------------------------------------------- #


@app.get("/instances/{instance_id}/edit", response_class=HTMLResponse,
         dependencies=[guard])
def edit_form(request: Request, instance_id: str, saved: bool = False):
    instance = _instance(instance_id)
    cfg = store.load_config(instance)
    return _render_edit(request, instance, cfg, saved=saved)


def _render_edit(request: Request, instance: Instance, cfg: dict, *,
                 saved: bool = False, errors: list[str] | None = None,
                 notice: str | None = None):
    adapter = instance.adapter
    game_dir = store.game_dir(instance)
    installed = is_installed(game_dir, adapter.executable)
    catalog = adapter.catalog(game_dir) if installed else {"cars": [], "events": {}}
    game_type = cfg.get("Event", {}).get("SelectedSessionTypeValue", "")

    events = catalog["events"].get(game_type, [])
    emitted = acevo_args.GAME_TYPE_SESSIONS.get(game_type, [])

    try:
        status = docker_ctl.status(instance)
        recreate = docker_ctl.needs_recreate(instance, cfg)
    except DockerError:
        status, recreate = None, False

    return render(
        request, "edit.html",
        instance=instance,
        cfg=cfg,
        fields=adapter.fields(),
        sections=["Server", "Event"],
        events=events,
        track_value=adapter.track_value,
        cars=catalog["cars"],
        car_state={c.get("name"): c for c in cfg.get("Event", {}).get("Cars", [])},
        emitted_sessions=emitted,
        session_keys=["PracticeSession", "QualifyingSession",
                      "WarmupSession", "RaceSession"],
        installed=installed,
        game_dir=game_dir,
        status=status,
        needs_recreate=recreate,
        errors=errors or [],
        saved=saved,
        notice=notice,
        get=_dotted,
    )


def _dotted(cfg: dict, path: str, default=None):
    node = cfg
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


@app.post("/instances/{instance_id}/edit", response_class=HTMLResponse,
          dependencies=[guard])
async def save_instance(request: Request, instance_id: str):
    instance = _instance(instance_id)
    form = await request.form()
    multi: dict[str, list[str]] = {}
    for key in form.keys():
        multi[key] = [v for v in form.getlist(key) if isinstance(v, str)]

    cfg = store.load_config(instance)
    cfg = instance.adapter.apply_form(cfg, multi)

    errors = instance.adapter.validate(cfg, store.game_dir(instance))
    errors += store.port_conflicts(instance, cfg)
    try:
        errors += docker_ctl.host_port_conflicts(instance, cfg)
    except DockerError:
        pass  # a daemon problem is reported elsewhere; do not block the edit
    if errors:
        # Re-render with the user's edits intact so nothing typed is lost.
        return _render_edit(request, instance, cfg, errors=errors)

    store.save_config(instance, cfg)

    if (display := multi.get("display_name", [""])[0].strip()):
        instance.name = display
        store.save_meta(instance)

    notice = None
    if docker_ctl.needs_recreate(instance, cfg):
        notice = ("Ports changed. The container will be recreated on the next "
                  "Restart rather than simply restarted.")
    return _render_edit(request, instance, cfg, saved=True, notice=notice)


@app.get("/instances/{instance_id}/preview", response_class=PlainTextResponse,
         dependencies=[guard])
def preview(instance_id: str):
    """The two documents that will actually be handed to the server."""
    instance = _instance(instance_id)
    cfg = store.load_config(instance)
    try:
        docs = acevo_args.build_documents(cfg)
    except Exception as exc:  # noqa: BLE001
        return f"Could not build launch arguments:\n{exc}"
    return "\n\n".join(
        f"=== -{name} ===\n{json.dumps(doc, indent=2, ensure_ascii=False)}"
        for name, doc in docs.items())


# --------------------------------------------------------------------------- #
# lifecycle
# --------------------------------------------------------------------------- #


@app.post("/instances/{instance_id}/{action}", dependencies=[guard])
def lifecycle(instance_id: str, action: str):
    instance = _instance(instance_id)

    if action == "delete":
        try:
            docker_ctl.stop(instance)
            docker_ctl.remove(instance)
        except DockerError:
            pass  # a missing container must not block removing the instance
        store.delete(instance)
        return RedirectResponse("/", status_code=303)

    cfg = store.load_config(instance)

    try:
        if action == "start":
            errors = instance.adapter.validate(cfg, store.game_dir(instance))
            errors += store.port_conflicts(instance, cfg)
            errors += docker_ctl.host_port_conflicts(instance, cfg)
            if errors:
                return RedirectResponse(
                    f"/instances/{instance_id}/edit", status_code=303)
            docker_ctl.create(instance, cfg)
            docker_ctl.start(instance, cfg)
        elif action == "stop":
            docker_ctl.stop(instance)
        elif action == "restart":
            docker_ctl.restart(instance, cfg)
        else:
            return RedirectResponse("/", status_code=303)
    except DockerError as exc:
        return PlainTextResponse(str(exc), status_code=500)

    return RedirectResponse("/", status_code=303)


@app.get("/instances/{instance_id}/logs", response_class=HTMLResponse,
         dependencies=[guard])
def logs_page(request: Request, instance_id: str):
    instance = _instance(instance_id)
    return render(request, "logs.html", instance=instance,
                  initial=docker_ctl.tail(instance))


@app.get("/instances/{instance_id}/logs/stream", dependencies=[guard])
async def logs_stream(instance_id: str):
    instance = _instance(instance_id)

    async def events():
        queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1000)
        loop = asyncio.get_running_loop()

        def pump() -> None:
            try:
                for line in docker_ctl.follow(instance):
                    loop.call_soon_threadsafe(queue.put_nowait, line)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        await asyncio.get_running_loop().run_in_executor(None, lambda: None)
        task = loop.run_in_executor(None, pump)
        try:
            while True:
                line = await queue.get()
                if line is None:
                    break
                yield f"data: {line}\n\n"
        finally:
            task.cancel()

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# --------------------------------------------------------------------------- #
# steam
# --------------------------------------------------------------------------- #


@app.get("/steam", response_class=HTMLResponse, dependencies=[guard])
def steam_page(request: Request):
    adapters = all_adapters()
    libraries = []
    for key, adapter in adapters.items():
        game_dir = settings.library_dir / "steamapps" / "common" / adapter.install_dir
        libraries.append({
            "adapter": adapter,
            "game_dir": game_dir,
            "installed": is_installed(game_dir, adapter.executable),
        })
    return render(request, "steam.html", libraries=libraries,
                  library=settings.host_library_dir,
                  have_credentials=bool(settings.steam_user),
                  job=steamcmd.job)


@app.post("/steam/install", dependencies=[guard])
def steam_install(game: str = Form(DEFAULT_GAME), verify_files: str = Form("")):
    adapter = get_adapter(game)
    try:
        steamcmd.install_app(
            library=settings.library_dir,
            app_id=adapter.app_id,
            install_dir=adapter.install_dir,
            username=settings.steam_user,
            password=settings.steam_pass,
            validate=bool(verify_files),
        )
    except SteamError as exc:
        return PlainTextResponse(str(exc), status_code=400)
    return RedirectResponse("/steam", status_code=303)


@app.post("/steam/guard", dependencies=[guard])
def steam_guard(code: str = Form(...)):
    job = steamcmd.job
    if job is None:
        return PlainTextResponse("No Steam job is running", status_code=400)
    try:
        job.send(code)
    except SteamError as exc:
        return PlainTextResponse(str(exc), status_code=400)
    return RedirectResponse("/steam", status_code=303)


@app.post("/steam/cancel", dependencies=[guard])
def steam_cancel():
    if steamcmd.job:
        steamcmd.job.cancel()
    return RedirectResponse("/steam", status_code=303)


@app.get("/steam/job", response_class=HTMLResponse, dependencies=[guard])
def steam_job(request: Request):
    """Polled fragment: steamcmd output plus the Guard prompt when it appears."""
    return render(request, "_job.html", job=steamcmd.job)
