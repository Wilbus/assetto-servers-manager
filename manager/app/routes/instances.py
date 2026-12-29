"""The instance list, the edit form and the lifecycle actions."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

from ..auth import requires_auth
from ..docker_ctl import DockerError
from ..games import DEFAULT_GAME, GAMES
from ..instances import Instance, InstanceError
from ..services import settings_file
from ..services.instances import PreflightError
from ..web import InstanceDep, Svc, Toast, is_htmx, redirect, render

router = APIRouter(dependencies=[Depends(requires_auth)])


def _multi(items) -> dict[str, list[str]]:
    """A form or query string as name -> every value, which is what apply_form
    reads (a car table submits one `cars` value per ticked box)."""
    form: dict[str, list[str]] = {}
    for key, value in items:
        if isinstance(value, str):  # skip file uploads
            form.setdefault(key, []).append(value)
    return form


# -- list --------------------------------------------------------------------- #


@router.get("/", response_class=HTMLResponse)
def index(request: Request, services: Svc):
    return render(request, "index.html", rows=services.instances.rows(),
                  library=services.settings.host_library_dir)


@router.get("/instances/status", response_class=HTMLResponse)
def statuses(request: Request, services: Svc):
    """Polled by the list page: one out-of-band status block per card, so only
    the live parts of each card change."""
    return render(request, "_status_oob.html", rows=services.instances.rows())


@router.get("/instances/{instance_id}/status", response_class=HTMLResponse)
def status(request: Request, instance: InstanceDep, services: Svc):
    """Polled by the edit page: the same block, for one instance."""
    return render(request, "_status_oob.html",
                  rows=[services.instances.row(instance)])


@router.get("/instances/{instance_id}/players", response_class=HTMLResponse)
def players(request: Request, instance: InstanceDep, services: Svc):
    """Who is on the server. HTMX gets the list alone, for the dialog on the
    server list, which re-fetches it while open; a plain request gets a page. For a
    game that does not say who is on, that is its history."""
    if not instance.adapter.HAS_ROSTER:
        return history(request, instance, services, "")
    view = services.instances.players_view(instance)
    template = "_players.html" if is_htmx(request) else "players.html"
    return render(request, template, instance=instance, view=view)


@router.get("/instances/{instance_id}/history", response_class=HTMLResponse)
def history(request: Request, instance: InstanceDep, services: Svc,
            range_key: str = Query("", alias="range")):
    """The player count over time: the Players dialog's other tab. HTMX gets the
    tab alone (its own poll, the range buttons, the tab link); a plain request
    gets a page, where the tab links go without JavaScript."""
    view = services.instances.history_view(instance, range_key)
    template = "_history.html" if is_htmx(request) else "history.html"
    return render(request, template, instance=instance, view=view)


# -- create ------------------------------------------------------------------- #


def _new_page(request: Request, services: Svc, error: str | None = None,
              import_error: str | None = None, picked: str = DEFAULT_GAME):
    return render(request, "new.html", error=error, import_error=import_error,
                  games=GAMES, picked=picked,
                  library=services.settings.host_library_dir)


@router.get("/instances/new", response_class=HTMLResponse)
def new_form(request: Request, services: Svc):
    return _new_page(request, services)


@router.post("/instances/new")
def create_instance(request: Request, services: Svc, name: str = Form(...),
                    steam_library: str = Form(""), game: str = Form(DEFAULT_GAME)):
    try:
        instance = services.instances.create(name, steam_library.strip(), game)
    except InstanceError as exc:
        return _new_page(request, services, error=str(exc), picked=game)
    return redirect(request, f"/instances/{instance.id}/edit",
                    Toast(f"Created {instance.name}. Pick a track and cars, then "
                          "save."))


@router.post("/instances/import")
def import_instance(request: Request, services: Svc,
                    settings: UploadFile = File(...), name: str = Form(""),
                    steam_library: str = Form("")):
    """A new server from a file that export_instance made, here or elsewhere."""
    if not settings.filename:
        return _new_page(request, services, import_error="No file was selected.")
    try:
        # One byte more than may be there, so a larger file is seen to be one.
        instance = services.instances.import_settings(
            settings.file.read(settings_file.MAX_BYTES + 1), name,
            steam_library.strip())
    except InstanceError as exc:
        return _new_page(request, services, import_error=str(exc))
    # That page lists what this host lacks for it, such as a mod or a free port.
    return redirect(request, f"/instances/{instance.id}/edit",
                    Toast(f"Imported {instance.name}."))


# -- edit --------------------------------------------------------------------- #


def _edit_page(request: Request, services: Svc, instance: Instance, cfg: dict, *,
               errors: list[str], rejected: bool = False,
               toasts: list[Toast] | tuple = (),
               instance_form: dict[str, str] | None = None) -> HTMLResponse:
    # instance_form: the Instance section as a rejected form typed it.
    response = render(request, "edit.html", errors=errors, rejected=rejected,
                      toasts=toasts, instance_form=instance_form or {},
                      **services.instances.edit_view(instance, cfg))
    if rejected and is_htmx(request):
        # The reasons are listed at the top of the form.
        response.headers["HX-Reswap"] = "outerHTML show:window:top"
    return response


@router.get("/instances/{instance_id}/edit", response_class=HTMLResponse)
def edit_form(request: Request, instance: InstanceDep, services: Svc):
    cfg = services.store.load_config(instance)
    # Validate on the way in, not only on save. A config can go bad without being
    # touched -- deleting a mod package is the obvious way -- and a refused start
    # bounces here, so this is where the reason has to appear.
    return _edit_page(request, services, instance, cfg,
                      errors=services.instances.preflight(instance, cfg))


@router.get("/instances/{instance_id}/edit/mode-fragment", response_class=HTMLResponse)
def mode_fragment(request: Request, instance: InstanceDep, services: Svc):
    """The edit form's mode-dependent region, re-rendered by HTMX when the game
    mode or the track changes, so the track list follows the selection live.

    The request carries the whole form (`hx-include`), so what the user has typed
    in the region is re-rendered with it instead of reset to the saved values.
    """
    form = _multi(request.query_params.multi_items())
    return render(request, "edit_mode_fragment.html",
                  **services.instances.fragment_view(instance, form))


@router.get("/instances/{instance_id}/edit/zone-hint", response_class=HTMLResponse)
def zone_hint(request: Request, instance: InstanceDep, services: Svc,
              zone: str = Query("", alias="restart_zone")):
    """What a typed time zone resolves to, for the schedule card's hint.

    Not instance-specific, but scoped to one so it stays behind the same auth and
    the same page the field lives on. The parameter is named after the field, so
    the form's own `hx-include` fills it in without a second attribute.
    """
    hint, bad = services.instances.zone_hint(zone)
    return render(request, "_zone_hint.html", hint=hint, bad=bad)


@router.post("/instances/{instance_id}/edit", response_class=HTMLResponse)
async def save_instance(request: Request, instance: InstanceDep, services: Svc):
    form = _multi((await request.form()).multi_items())
    result = services.instances.save(instance, form)
    if not result.saved:
        # Re-render with the user's edits intact so nothing typed is lost.
        return _edit_page(request, services, instance, result.cfg,
                          errors=result.errors, rejected=True,
                          toasts=[Toast("Not saved — fix the problems listed.",
                                        "error")],
                          instance_form=result.instance_form)
    toasts = [Toast("Saved. Restart the server to apply.")]
    if result.notice:
        toasts.append(Toast(result.notice, "info"))
    return _edit_page(request, services, instance, result.cfg, errors=[],
                      toasts=toasts)


@router.get("/instances/{instance_id}/preview", response_class=PlainTextResponse)
def preview(instance: InstanceDep, services: Svc):
    """What will actually be handed to the server."""
    return services.instances.preview(instance)


@router.get("/instances/{instance_id}/export")
def export_instance(instance: InstanceDep, services: Svc):
    """The saved settings as a download. They include the server's passwords."""
    return Response(
        services.instances.export(instance), media_type="application/json",
        headers={"Cache-Control": "no-store", "Content-Disposition":
                 f'attachment; filename="{instance.id}-settings.json"'})


# -- lifecycle ---------------------------------------------------------------- #


def _act(request: Request, services: Svc, instance: Instance,
         action: Callable[[Instance], None], done: str) -> Response:
    """Run a lifecycle action and answer with the card's fresh status block.

    The block is re-read from Docker afterwards whatever happened, so what the
    page shows is the state the server is really in, not the one asked for.
    """
    try:
        action(instance)
    except PreflightError:
        return redirect(request, f"/instances/{instance.id}/edit",
                        Toast(f"{instance.name} cannot start until the problems "
                              "below are fixed.", "error"))
    except (InstanceError, DockerError) as exc:
        toast = Toast(str(exc), "error")
    else:
        toast = Toast(done)

    if not is_htmx(request):
        return redirect(request, "/", toast)
    return render(request, "_status.html", row=services.instances.row(instance),
                  toasts=[toast])


@router.post("/instances/{instance_id}/start")
def start(request: Request, instance: InstanceDep, services: Svc):
    return _act(request, services, instance, services.instances.start,
                f"Started {instance.name}.")


@router.post("/instances/{instance_id}/stop")
def stop(request: Request, instance: InstanceDep, services: Svc):
    return _act(request, services, instance, services.instances.stop,
                f"Stopped {instance.name}.")


@router.post("/instances/{instance_id}/restart")
def restart(request: Request, instance: InstanceDep, services: Svc):
    return _act(request, services, instance, services.instances.restart,
                f"Restarted {instance.name}.")


@router.post("/instances/{instance_id}/delete")
def delete(request: Request, instance: InstanceDep, services: Svc):
    services.instances.delete(instance)
    toast = Toast(f"Deleted {instance.name}.")
    if not is_htmx(request):
        return redirect(request, "/", toast)
    # The card is removed by swapping in nothing; the last one leaves the empty
    # state in its place.
    return render(request, "_deleted.html", remaining=services.store.list(),
                  toasts=[toast])
