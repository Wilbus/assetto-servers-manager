"""FastAPI application: routes and page rendering.

This module is deliberately game-agnostic. Anything that knows what a track or a
car is lives behind the adapter returned by `instance.adapter`.
"""

from __future__ import annotations

import json
import re
import tempfile
import threading
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from queue import Queue


from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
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

from . import mods
from .auth import Auth, requires_auth
from .config import load_settings
from .docker_ctl import DockerController, DockerError
from .games import DEFAULT_GAME, all_adapters, get_adapter
from .instances import Instance, InstanceError, InstanceStore
from .mods import ModError, iter_packages
from .steam import SteamCmd, SteamError, is_installed
from .streams import SSE_HEADERS, STREAM_END, drain, offer, sse

HERE = Path(__file__).resolve().parent

app = FastAPI(title="Game Server Manager", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

templates = Jinja2Templates(directory=str(HERE / "templates"))

settings = load_settings()
# The mod store has to exist before the first upload or catalog read; nothing else
# creates it, and an absent directory would silently mean "no mods installed".
settings.mods_dir.mkdir(parents=True, exist_ok=True)
store = InstanceStore(settings)
docker_ctl = DockerController(settings, store)
steamcmd = SteamCmd()

app.state.auth = Auth(settings)
app.state.settings = settings

guard = Depends(requires_auth)


def render(request: Request, template: str, **context) -> HTMLResponse:
    response = templates.TemplateResponse(request, template, context)
    # Pages pair with server-routed behaviour (e.g. an SSE stream); a cached
    # page HTML leaves the browser running against endpoints that no longer
    # exist. These responses are per-session and cheap to re-render.
    response.headers["Cache-Control"] = "no-store"
    return response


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
    # Validate on the way in, not only on save. A config can go bad without being
    # touched -- deleting a mod package is the obvious way -- and `start` bounces
    # here when it refuses to launch, so this is where the reason has to appear.
    errors = instance.adapter.validate(cfg, store.game_dir(instance),
                                       settings.mods_dir)
    return _render_edit(request, instance, cfg, saved=saved, errors=errors)


def _mode_context(instance: Instance, cfg: dict, catalog: dict) -> dict:
    """The mode-dependent part of the edit form's context.

    `cfg` may be the saved config or a view overlaid with an in-flight form, so
    the same computation serves the page load and the HTMX fragment that
    re-renders this region when the mode or the track changes.
    """
    adapter = instance.adapter
    game_type = cfg.get("Event", {}).get("SelectedSessionTypeValue", "")
    events = catalog["events"].get(game_type, [])
    emitted = acevo_args.GAME_TYPE_SESSIONS.get(game_type, [])
    freeroam = "FreeroamSession" in emitted
    # Spawns belong to the selected track; right after a mode switch the saved
    # track is still the old mode's, and the browser will preselect the first one.
    track = cfg.get("Event", {}).get("SelectedTrackValue")
    current = next((e for e in events if adapter.track_value(e) == track),
                   events[0] if events else {})
    return {
        "sections": ["Server", "Event"] + (["Freeroam"] if freeroam else []),
        "freeroam": freeroam,
        "spawns": current.get("spawns", []),
        "events": events,
        "emitted_sessions": emitted,
    }


def _render_edit(request: Request, instance: Instance, cfg: dict, *,
                 saved: bool = False, errors: list[str] | None = None,
                 notice: str | None = None, rejected: bool = False):
    adapter = instance.adapter
    game_dir = store.game_dir(instance)
    installed = is_installed(game_dir, adapter.executable)
    catalog = (adapter.catalog(game_dir, settings.mods_dir) if installed
               else {"cars": [], "events": {}})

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
        track_value=adapter.track_value,
        cars=catalog["cars"],
        car_state={c.get("name"): c for c in cfg.get("Event", {}).get("Cars", [])},
        session_keys=["PracticeSession", "QualifyingSession",
                      "WarmupSession", "RaceSession"],
        installed=installed,
        game_dir=game_dir,
        status=status,
        needs_recreate=recreate,
        errors=errors or [],
        saved=saved,
        notice=notice,
        rejected=rejected,
        get=_dotted,
        **_mode_context(instance, cfg, catalog),
    )


@app.get("/instances/{instance_id}/edit/mode-fragment", response_class=HTMLResponse,
         dependencies=[guard])
def mode_fragment(request: Request, instance_id: str):
    """The edit form's mode-dependent region, re-rendered by HTMX when the game
    mode or the track changes, so the track list follows the selection live.

    The request carries the whole form (`hx-include`), so what the user has
    typed in the region is re-rendered with it instead of reset to the saved
    values.
    """
    instance = _instance(instance_id)
    adapter = instance.adapter
    cfg = store.load_config(instance)
    form: dict[str, list[str]] = {}
    for key, value in request.query_params.multi_items():
        form.setdefault(key, []).append(value)
    # A real fragment request always carries the form's hidden marker. Without
    # it (a direct URL hit) apply_form would turn every absent checkbox into an
    # explicit "off", so the view falls back to the saved config.
    view = (adapter.apply_form(deepcopy(cfg), form) if "cars_present" in form
            else cfg)

    game_dir = store.game_dir(instance)
    installed = is_installed(game_dir, adapter.executable)
    catalog = (adapter.catalog(game_dir, settings.mods_dir) if installed
               else {"cars": [], "events": {}})

    return render(
        request, "edit_mode_fragment.html",
        cfg=view,
        fields=adapter.fields(),
        track_value=adapter.track_value,
        session_keys=["PracticeSession", "QualifyingSession",
                      "WarmupSession", "RaceSession"],
        get=_dotted,
        **_mode_context(instance, view, catalog),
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

    errors = instance.adapter.validate(cfg, store.game_dir(instance),
                                       settings.mods_dir)
    errors += store.port_conflicts(instance, cfg)
    try:
        errors += docker_ctl.host_port_conflicts(instance, cfg)
    except DockerError:
        pass  # a daemon problem is reported elsewhere; do not block the edit
    if errors:
        # Re-render with the user's edits intact so nothing typed is lost.
        return _render_edit(request, instance, cfg, errors=errors,
                            rejected=True)

    try:
        store.save_config(instance, cfg)
    except InstanceError as exc:
        return _render_edit(request, instance, cfg, errors=[str(exc)],
                            rejected=True)

    if (display := multi.get("display_name", [""])[0].strip()):
        instance.name = display
        store.save_meta(instance)

    notice = None
    try:
        if docker_ctl.needs_recreate(instance, cfg):
            notice = ("The container will be recreated on the next Restart rather "
                      "than simply restarted.")
    except DockerError:
        pass
    return _render_edit(request, instance, cfg, saved=True, notice=notice)


@app.get("/instances/{instance_id}/preview", response_class=PlainTextResponse,
         dependencies=[guard])
def preview(instance_id: str):
    """The two documents that will actually be handed to the server."""
    instance = _instance(instance_id)
    cfg = store.load_config(instance)
    try:
        docs = acevo_args.build_documents(cfg, store.game_dir(instance))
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
            errors = instance.adapter.validate(cfg, store.game_dir(instance),
                                               settings.mods_dir)
            errors += store.port_conflicts(instance, cfg)
            errors += docker_ctl.host_port_conflicts(instance, cfg)
            if errors:
                return RedirectResponse(
                    f"/instances/{instance_id}/edit", status_code=303)
            # Re-materialise here as well as on save: a mod may have been uploaded
            # or deleted since this config was last written.
            store.sync_mods(instance, cfg)
            docker_ctl.create(instance, cfg)
            docker_ctl.start(instance, cfg)
        elif action == "stop":
            docker_ctl.stop(instance)
        elif action == "restart":
            store.sync_mods(instance, cfg)
            docker_ctl.restart(instance, cfg)
        else:
            return RedirectResponse("/", status_code=303)
    except InstanceError as exc:
        return PlainTextResponse(str(exc), status_code=400)
    except DockerError as exc:
        return PlainTextResponse(str(exc), status_code=500)

    return RedirectResponse("/", status_code=303)


@app.get("/instances/{instance_id}/logs", response_class=HTMLResponse,
         dependencies=[guard])
def logs_page(request: Request, instance_id: str):
    # The log itself arrives over the stream, which starts with the recent
    # tail: rendering that tail here as well would show it twice.
    return render(request, "logs.html", instance=_instance(instance_id))


# Lines buffered per log viewer; a stalled tab drops its oldest.
_LOG_BUFFER = 1000


@app.get("/instances/{instance_id}/logs/stream", dependencies=[guard])
async def logs_stream(instance_id: str):
    """Container log as SSE: `line` events, then `end` when the container
    stops. Docker is read on a thread of its own, and leaving the page closes
    the Docker stream under it so that thread exits too."""
    instance = _instance(instance_id)
    follower = docker_ctl.follow(instance)
    queue: Queue = Queue(maxsize=_LOG_BUFFER)

    def pump() -> None:
        try:
            for line in follower:
                offer(queue, {"event": "line", "data": line})
        except Exception as exc:  # noqa: BLE001 - surface it in the pane
            offer(queue, {"event": "line", "data": f"(log stream failed: {exc})"})
        finally:
            offer(queue, {"event": "end"})
            offer(queue, STREAM_END)

    async def events():
        threading.Thread(target=pump, daemon=True,
                         name=f"logs-{instance.id}").start()
        try:
            async for frame in drain(queue):
                yield frame
        finally:
            follower.close()

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers=SSE_HEADERS)


# --------------------------------------------------------------------------- #
# steam
# --------------------------------------------------------------------------- #


def _status_frame(job) -> str:
    """The job's summary state, sent before anything streams so a page loaded
    mid-job (or after it finished) can render the badge and guard form."""
    if job is None:
        state, exit_code, needs_guard, title = "idle", None, False, ""
    elif job.finished:
        state, exit_code = "finished", job.exit_code
        needs_guard, title = False, job.title
    else:
        state, exit_code, needs_guard, title = "running", None, job.needs_guard, job.title
    return sse("status", json.dumps({
        "title": title, "state": state,
        "exit_code": exit_code, "needs_guard": needs_guard,
    }))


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
                  have_credentials=bool(settings.steam_user))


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
    """Answer the Steam Guard prompt. The form posts via HTMX into a small
    message slot; hiding the form itself rides the guard-accepted stream event,
    so nothing else on the page (input state, log scroll) is disturbed."""
    job = steamcmd.job
    if job is None:
        return PlainTextResponse("No Steam job is running", status_code=400)
    try:
        job.send(code)
    except SteamError as exc:
        return PlainTextResponse(str(exc), status_code=400)
    return HTMLResponse("")


@app.post("/steam/cancel", dependencies=[guard])
def steam_cancel():
    if steamcmd.job:
        steamcmd.job.cancel()
    return RedirectResponse("/steam", status_code=303)


@app.get("/steam/job/stream", dependencies=[guard])
async def steam_job_stream():
    """Steamcmd job as an SSE stream: a status frame, the buffered log, then
    live line/guard events until the job exits. The page never repaints itself,
    which is what keeps log scroll and half-typed Guard codes alive."""
    job = steamcmd.job

    if job is None:
        async def idle_only():
            # The client closes the EventSource on an idle status, so ending
            # the stream here cannot turn into a reconnect loop.
            yield _status_frame(None)
        return StreamingResponse(idle_only(), media_type="text/event-stream",
                                 headers=SSE_HEADERS)

    async def events():
        queue, replay = job.subscribe()
        try:
            yield _status_frame(job)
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


# --------------------------------------------------------------------------- #
# mods
# --------------------------------------------------------------------------- #


def _prepare_package(package, fallback_id: str,
                     car_ids: list[str] | None = None) -> dict:
    """Inspect a freshly installed package and, if it needs one, give it a car file.

    A mod's `.json` is produced by the SDK and plenty of mods circulate without it,
    even though the server -- which reads only the `.kspkg` -- would load them
    perfectly well. Rather than leave such a package inert, read the car straight
    out of the packfile and write the definition ourselves.

    The ids come from the packfile's `.mechanicalcarpreset` assets. That is what a
    server allows and what a client sends as `choosen_car_mech`: every id in the
    game's own cars.json ends `_mech_<n>`. The content folder name is *not* a car
    id, and offering one gets the joining player "Wrong car selected".

    Returns the provenance record, which is also written into the package.
    """
    adapter = get_adapter(DEFAULT_GAME)
    record: dict = {
        "generated": False,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "warnings": [],
    }

    described = adapter.describe_packfile(package.path)
    if not described:
        record["car_ids"] = car_ids or [fallback_id]
        return record  # a .json-only package: nothing to read, nothing to check

    found = described.get("cars") or []
    ids = described.get("car_ids") or {}
    presets = described.get("mech_presets") or []
    record["packfile"] = described.get("packfile")
    record["found_cars"] = found
    record["candidate_ids"] = sorted(ids, key=lambda k: -ids[k])[:8]
    record["mech_presets"] = presets

    chosen = car_ids or presets or [fallback_id]
    record["car_ids"] = chosen

    existing = package.car_json
    if existing is None:
        if not found:
            record["warnings"].append(
                "No car definition was found in the packfile, so none could be "
                "generated. Upload the mod's SDK-generated .json alongside it.")
            return record
        (package.path / f"{package.name}.json").write_text(
            json.dumps(adapter.mod_json_for(chosen, found[0]), indent=2,
                       ensure_ascii=False))
        record["generated"] = True
        record["display_name"] = found[0].get("display_name")
        record["brand"] = found[0].get("brand")
        record["year"] = found[0].get("year")
        if not car_ids and not presets:
            record["warnings"].append(
                "No mechanical preset was found in the packfile, so the car id "
                f"fell back to the file name ({fallback_id!r}). A real id ends "
                "'_mech_<n>' — expect \"Wrong car selected\" on joining until it "
                "is corrected below.")
        if len(found) > 1:
            record["warnings"].append(
                f"The packfile describes {len(found)} cars; the metadata of the "
                "first was applied to every preset. Upload the mod's "
                "SDK-generated .json if they should differ.")
    else:
        # Someone shipped a .json. Trust it, but check it belongs to this content.
        declared = {car["name"] for car in adapter.mod_cars(package.path)}
        if presets and declared and not (declared & set(presets)):
            record["warnings"].append(
                f"The .json declares {', '.join(sorted(declared))}, but the "
                f"packfile's mechanical presets are {', '.join(presets)}. A server "
                "can only allow a preset id, so this mod is unlikely to be joinable "
                "as it stands.")
        elif ids and declared and not (declared & set(ids)) and not presets:
            record["warnings"].append(
                f"The .json declares {', '.join(sorted(declared))}, which the "
                "packfile's own asset paths never mention — the .json and the "
                ".kspkg may be from different mods.")
    return record


def _mods_page(request: Request, error: str | None = None,
               notice: str | None = None) -> HTMLResponse:
    """One row per installed package, with the cars it declares and who uses it.

    Usage is derived rather than stored: a package is in play for an instance when
    that instance has selected one of its cars.
    """
    selections = {}
    for instance in store.list():
        try:
            cfg = store.load_config(instance)
        except InstanceError:
            continue
        selections[instance.name] = {
            car.get("name") for car in cfg.get("Event", {}).get("Cars", [])
            if car.get("is_selected")}

    packages = []
    for package in iter_packages(settings.mods_dir):
        cars = get_adapter(DEFAULT_GAME).mod_cars(package.path)
        names = {car["name"] for car in cars}
        # Read back what install time recorded rather than rescanning: a packfile
        # is hundreds of megabytes and this page is not worth that.
        record = package.provenance
        packages.append({
            "name": package.name,
            "cars": cars,
            "files": len(package.files),
            "size": package.size,
            "used_by": sorted(n for n, sel in selections.items() if names & sel),
            "generated": record.get("generated", False),
            "warnings": record.get("warnings", []),
            "brand": record.get("brand"),
            "year": record.get("year"),
            # Read off the definition itself, so a hand-edited or SDK-supplied file
            # shows what it actually says rather than what we once recorded.
            "categories": (cars[0].get("sub_categories") if cars else None) or [],
        })

    return render(request, "mods.html", packages=packages,
                  store_dir=f"{settings.host_data_dir.rstrip('/')}/mods",
                  error=error, notice=notice)


@app.get("/mods", response_class=HTMLResponse, dependencies=[guard])
def mods_page(request: Request):
    return _mods_page(request)


@app.post("/mods/upload", response_class=HTMLResponse, dependencies=[guard])
async def mods_upload(request: Request, archive: UploadFile = File(...)):
    if not archive.filename:
        return _mods_page(request, error="No file was selected.")

    # Spool to disk first: a car pack is far too big to hold in memory, and the
    # zip checks need to seek.
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        staged = Path(tmp.name)
        while chunk := await archive.read(1024 * 1024):
            tmp.write(chunk)
    try:
        package = mods.install(settings.mods_dir, archive.filename, staged)
    except ModError as exc:
        return _mods_page(request, error=str(exc))
    finally:
        staged.unlink(missing_ok=True)

    record = _prepare_package(package, mods.package_name(archive.filename))
    package.write_provenance(record)
    mods.chown_tree(package.path, settings.server_uid)

    cars = get_adapter(DEFAULT_GAME).mod_cars(package.path)
    if not cars:
        return _mods_page(request, error=(
            f"Uploaded {package.name!r}, but it declares no cars and none could be "
            "read from its content, so no server can use it."))
    if record.get("generated"):
        listed = ", ".join(car["name"] for car in cars)
        return _mods_page(request, notice=(
            f"Uploaded {package.name!r} and generated a definition for it: "
            f"{cars[0]['display_name']} ({listed}). Select it on an instance and "
            "restart that server."))
    return _mods_page(request, notice=(
        f"Uploaded {package.name!r} ({len(cars)} car(s)). Select its cars on an "
        "instance, then restart that server."))


@app.post("/mods/rescan", response_class=HTMLResponse, dependencies=[guard])
def mods_rescan(request: Request, name: str = Form(...)):
    """Re-read a generated definition from its packfile.

    Worth having because the decoder learns: a definition written by an earlier
    version records less -- and may name the car wrongly, which is the difference
    between a joinable server and "Wrong car selected". Only generated definitions
    are touched; one supplied with the mod is authoritative.
    """
    try:
        package = mods.get_package(settings.mods_dir, name)
    except ModError as exc:
        return _mods_page(request, error=str(exc))

    previous = package.provenance
    # `generated` is false in two different situations: the mod shipped its own
    # `.json`, which is authoritative and must not be clobbered, or generation was
    # attempted and failed. Only the first is a reason to refuse -- a package with no
    # `.json` at all is exactly the one worth retrying, and refusing it means
    # re-uploading hundreds of megabytes to pick up a decoder fix.
    if not previous.get("generated") and package.car_json is not None:
        return _mods_page(request, error=(
            f"{name!r} has a car definition supplied with the mod, so there is "
            "nothing to regenerate."))

    # Confirm there is something to replace it with before removing what works.
    if not (get_adapter(DEFAULT_GAME).describe_packfile(package.path).get("cars")):
        return _mods_page(request, error=(
            f"No car could be read from {name!r}'s packfile, so its existing "
            "definition was left alone."))

    existing = package.car_json
    if existing is not None:
        existing.unlink()
    # Ids are re-derived, not carried over: a rescan exists to pick up what the
    # decoder has since learned, and the ids are the main thing it learned.
    record = _prepare_package(package, name)
    package.write_provenance(record)
    mods.chown_tree(package.path, settings.server_uid)

    for instance in store.list():
        try:
            store.sync_mods(instance, store.load_config(instance))
        except InstanceError:
            continue

    cars = get_adapter(DEFAULT_GAME).mod_cars(package.path)
    return _mods_page(request, notice=(
        f"Re-read {name!r} from its packfile: "
        f"{cars[0]['display_name'] if cars else 'no car found'}."))


@app.post("/mods/edit", response_class=HTMLResponse, dependencies=[guard])
def mods_edit(request: Request, name: str = Form(...), car_id: str = Form(...),
              display_name: str = Form("")):
    """Correct a generated car definition.

    The id is inferred from the packfile's name, and inference can be wrong. Only
    generated definitions are editable: a .json the mod author shipped is
    authoritative and is left alone.
    """
    try:
        package = mods.get_package(settings.mods_dir, name)
    except ModError as exc:
        return _mods_page(request, error=str(exc))

    record = package.provenance
    if not record.get("generated"):
        return _mods_page(request, error=(
            f"{name!r} has a car definition supplied with the mod, so it is not "
            "edited here. Delete the package and re-upload it to change it."))

    # Several ids may be given, comma separated: one mod can ship several
    # mechanical presets and each is a separately selectable car.
    ids = [part.strip() for part in car_id.split(",") if part.strip()]
    if not ids or any(not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", one) for one in ids):
        return _mods_page(request, error=(
            "A car id must be 1-80 characters of letters, digits, underscore, dot "
            "or dash. Separate several with commas."))

    adapter = get_adapter(DEFAULT_GAME)
    found = (record.get("found_cars") or [{}])[0]
    if display_name.strip():
        found = {**found, "display_name": display_name.strip()}

    old = package.car_json
    if old is not None:
        old.unlink()
    (package.path / f"{package.name}.json").write_text(
        json.dumps(adapter.mod_json_for(ids, found), indent=2, ensure_ascii=False))
    package.write_provenance({**record, "car_ids": ids,
                              "display_name": found.get("display_name")})
    mods.chown_tree(package.path, settings.server_uid)

    # The materialised copies key off which cars an instance selects, so a renamed
    # car has to be re-derived everywhere. An instance that still selects the old
    # id now fails validate(), which is exactly the report the user needs.
    for instance in store.list():
        try:
            store.sync_mods(instance, store.load_config(instance))
        except InstanceError:
            continue

    return _mods_page(request, notice=(
        f"{name!r} now declares {', '.join(ids)}. Any server that had selected the "
        "previous id must select this one and be restarted."))


@app.post("/mods/delete", response_class=HTMLResponse, dependencies=[guard])
def mods_delete(request: Request, name: str = Form(...)):
    try:
        mods.delete(settings.mods_dir, name)
    except ModError as exc:
        return _mods_page(request, error=str(exc))
    return _mods_page(request, notice=(
        f"Deleted {name!r}. Any server still selecting its cars will refuse to "
        "start until those cars are deselected."))
