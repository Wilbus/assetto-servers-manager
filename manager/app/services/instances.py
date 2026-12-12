"""What can be done to an instance, independent of how the request arrived.

Routes translate HTTP into calls here and results back into pages; everything that
decides something -- whether a config may be saved or started, what a card shows --
lives in this module so it is decided the same way everywhere.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field

from ..config import Settings
from ..docker_ctl import MISSING, DockerController, DockerError, Status
from ..games import PortSpec
from ..instances import Instance, InstanceError, InstanceStore
from ..steam import is_installed
from ..util.dotpath import get_path
from .players import PlayerProbe

RECREATE_NOTICE = ("The container will be recreated on the next Restart rather than "
                   "simply restarted.")


class PreflightError(InstanceError):
    """The config would not run; `errors` says why, one problem per entry."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass
class InstanceRow:
    """One instance as the list page shows it. Status and players are live."""

    instance: Instance
    status: Status | None          # None when Docker could not be asked
    error: str | None
    summary: dict[str, str] = field(default_factory=dict)
    ports: list[PortSpec] = field(default_factory=list)
    players: int | None = None     # None: not running, or it did not answer
    max_players: int | None = None

    @property
    def running(self) -> bool:
        return bool(self.status and self.status.running)

    @property
    def players_label(self) -> str:
        if not self.running:
            return "—"
        cap = f" / {self.max_players}" if self.max_players else ""
        return f"{'?' if self.players is None else self.players}{cap}"


@dataclass
class SaveResult:
    cfg: dict                      # what was submitted, so a rejected form keeps it
    errors: list[str] = field(default_factory=list)
    notice: str | None = None

    @property
    def saved(self) -> bool:
        return not self.errors


class InstanceService:
    def __init__(self, settings: Settings, store: InstanceStore,
                 docker: DockerController, players: PlayerProbe) -> None:
        self.settings = settings
        self.store = store
        self.docker = docker
        self.players = players

    # -- reading -------------------------------------------------------------

    def rows(self, instances: list[Instance] | None = None) -> list[InstanceRow]:
        """Rows with live status from Docker and live counts from the servers."""
        instances = self.store.list() if instances is None else instances
        try:
            statuses, docker_error = self.docker.statuses(), None
        except DockerError as exc:
            statuses, docker_error = None, str(exc)

        loaded: list[tuple[Instance, dict, Status | None]] = []
        for instance in instances:
            try:
                cfg = self.store.load_config(instance)
            except InstanceError:
                cfg = {}
            status = (None if statuses is None else
                      statuses.get(self.docker.container_name(instance), MISSING))
            loaded.append((instance, cfg, status))

        counts = self.players.counts(
            (instance, cfg) for instance, cfg, status in loaded
            if cfg and status is not None and status.running)

        return [InstanceRow(
            instance=instance,
            status=status,
            error=docker_error,
            summary=instance.adapter.summary(cfg) if cfg else {},
            ports=instance.adapter.ports(cfg) if cfg else [],
            players=counts.get(instance.id),
            max_players=instance.adapter.max_players(cfg) if cfg else None,
        ) for instance, cfg, status in loaded]

    def row(self, instance: Instance) -> InstanceRow:
        return self.rows([instance])[0]

    def preflight(self, instance: Instance, cfg: dict) -> list[str]:
        """Every reason this config should not be saved or started.

        The one validation path: the edit page, a save and a start all ask this,
        so a start refused for a port clash shows the same reason on the page it
        bounces to.
        """
        errors = instance.adapter.validate(cfg, self.store.game_dir(instance),
                                           self.settings.mods_dir)
        errors += self.store.port_conflicts(instance, cfg)
        try:
            errors += self.docker.host_port_conflicts(instance, cfg)
        except DockerError:
            pass  # an unreachable daemon is reported on its own; never block an edit
        return errors

    # -- editing -------------------------------------------------------------

    def edit_view(self, instance: Instance, cfg: dict) -> dict:
        """Template context for the edit page, from `cfg` as given (saved or not)."""
        game_dir = self.store.game_dir(instance)
        installed = is_installed(game_dir, instance.adapter.executable)
        try:
            needs_recreate = self.docker.needs_recreate(instance, cfg)
        except DockerError:
            needs_recreate = False
        return {
            "instance": instance,
            "cfg": cfg,
            "installed": installed,
            "game_dir": game_dir,
            "row": self.row(instance),
            "needs_recreate": needs_recreate,
            "get": get_path,
            **instance.adapter.edit_context(cfg, self._catalog(instance, installed)),
        }

    def fragment_view(self, instance: Instance, form: dict[str, list[str]]) -> dict:
        """Context for the mode-dependent region, with an in-flight form applied.

        A real fragment request carries the form's hidden `cars_present` marker.
        Without it (a direct URL hit) apply_form would read every absent checkbox
        as "off", so the view falls back to the saved config.
        """
        cfg = self.store.load_config(instance)
        view = (instance.adapter.apply_form(deepcopy(cfg), form)
                if "cars_present" in form else cfg)
        installed = is_installed(self.store.game_dir(instance),
                                 instance.adapter.executable)
        return {"cfg": view, "get": get_path,
                **instance.adapter.edit_context(view, self._catalog(instance,
                                                                     installed))}

    def save(self, instance: Instance, form: dict[str, list[str]]) -> SaveResult:
        saved_cfg = self.store.load_config(instance)
        try:
            cfg = instance.adapter.apply_form(deepcopy(saved_cfg), form)
        except ValueError as exc:  # a number field that is not a number
            return SaveResult(saved_cfg, [f"Invalid value: {exc}"])

        if errors := self.preflight(instance, cfg):
            return SaveResult(cfg, errors)
        try:
            self.store.save_config(instance, cfg)
        except InstanceError as exc:
            return SaveResult(cfg, [str(exc)])

        if display := (form.get("display_name") or [""])[0].strip():
            instance.name = display
            self.store.save_meta(instance)

        try:
            notice = RECREATE_NOTICE if self.docker.needs_recreate(instance, cfg) \
                else None
        except DockerError:
            notice = None
        return SaveResult(cfg, notice=notice)

    def preview(self, instance: Instance) -> str:
        return instance.adapter.preview(self.store.load_config(instance),
                                        self.store.game_dir(instance))

    # -- lifecycle -----------------------------------------------------------

    def create(self, name: str, game: str, steam_library: str | None) -> Instance:
        return self.store.create(name=name, game=game,
                                 steam_library=steam_library or None)

    def start(self, instance: Instance) -> None:
        cfg = self._checked_config(instance)
        self.docker.start(instance, cfg)  # creates, or recreates if it drifted

    def restart(self, instance: Instance) -> None:
        cfg = self._checked_config(instance)
        self.docker.restart(instance, cfg)

    def stop(self, instance: Instance) -> None:
        self.docker.stop(instance)

    def delete(self, instance: Instance) -> None:
        try:
            self.docker.stop(instance)
            self.docker.remove(instance)
        except DockerError:
            pass  # a missing container or daemon must not block removing the instance
        self.store.delete(instance)

    def _checked_config(self, instance: Instance) -> dict:
        """The saved config, refused if it would not run, with its mods in place.

        Mods are re-materialised on every start as well as on save: a package may
        have been uploaded or deleted since this config was last written.
        """
        cfg = self.store.load_config(instance)
        if errors := self.preflight(instance, cfg):
            raise PreflightError(errors)
        self.store.sync_mods(instance, cfg)
        return cfg

    def _catalog(self, instance: Instance, installed: bool) -> dict:
        if not installed:
            return {"cars": [], "events": {}}
        return instance.adapter.catalog(self.store.game_dir(instance),
                                        self.settings.mods_dir)
