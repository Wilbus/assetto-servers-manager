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
from ..games import Driver, PortSpec
from ..instances import (
    LOG_MAX_MB_RANGE,
    Instance,
    InstanceError,
    InstanceStore,
    parse_log_max_mb,
)
from ..steam import is_installed
from ..util.dotpath import get_path
from .players import PlayerProbe
from .roster import RosterWatcher

RECREATE_NOTICE = ("The container will be recreated on the next Restart rather than "
                   "simply restarted, because {}.")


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
class PlayersView:
    """What the Players list shows for one server."""

    row: InstanceRow               # status, the server's own count, the cap
    supported: bool                # the game can list players from its log
    drivers: list[Driver] | None   # None: not running, or not read yet
    has_laps: bool                 # show the lap columns (not in freeroam)
    cars_advice: str | None = None  # why cars are missing, if the log says so

    @property
    def fastest_ms(self) -> int | None:
        best = [d.best_ms for d in self.drivers or [] if d.best_ms is not None]
        return min(best) if best else None

    @property
    def count_mismatch(self) -> bool:
        """The server counts a different number of players than the log names:
        someone still loading in, or an event missed while the manager was down."""
        return (self.drivers is not None and self.row.players is not None
                and self.row.players != len(self.drivers))


@dataclass
class SaveResult:
    cfg: dict                      # what was submitted, so a rejected form keeps it
    errors: list[str] = field(default_factory=list)
    notice: str | None = None
    # The Instance section as typed (display name, log size limit). Those live in
    # instance.json, not in cfg, so a rejected form needs them handed back too.
    instance_form: dict[str, str] = field(default_factory=dict)

    @property
    def saved(self) -> bool:
        return not self.errors


class InstanceService:
    def __init__(self, settings: Settings, store: InstanceStore,
                 docker: DockerController, players: PlayerProbe,
                 roster: RosterWatcher) -> None:
        self.settings = settings
        self.store = store
        self.docker = docker
        self.players = players
        self.roster = roster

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

    def players_view(self, instance: Instance) -> PlayersView:
        """Who is on a server: names from its log (followed live by the roster
        watcher), checked against the count the server itself reports."""
        row = self.row(instance)
        if not self.roster.supports(instance):
            return PlayersView(row=row, supported=False, drivers=None, has_laps=False)
        try:
            cfg = self.store.load_config(instance)
        except InstanceError:
            cfg = {}
        has_laps = bool(cfg) and instance.adapter.has_laps(cfg)

        drivers = self.roster.snapshot(instance) if row.running else None
        # Judged from the running server's own log, not the saved config: a
        # change to the config only applies from the next Restart.
        cars_advice = (instance.adapter.cars_advice(cfg) if drivers is not None
                       and self.roster.reports_cars(instance) is False else None)
        if drivers is not None and has_laps:
            # Fastest first, then drivers without a lap yet; a stable sort keeps
            # each group in join order.
            drivers = sorted(drivers, key=lambda d: (d.best_ms is None, d.best_ms or 0))
        return PlayersView(row=row, supported=True, drivers=drivers,
                           has_laps=has_laps, cars_advice=cars_advice)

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
            recreate_reason = self.docker.needs_recreate(instance, cfg)
        except DockerError:
            recreate_reason = None
        return {
            "instance": instance,
            "cfg": cfg,
            "installed": installed,
            "game_dir": game_dir,
            "row": self.row(instance),
            "recreate_reason": recreate_reason,
            "log_max_mb_range": LOG_MAX_MB_RANGE,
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
        typed = {name: form[name][0] for name in ("display_name", "log_max_mb")
                 if form.get(name)}
        saved_cfg = self.store.load_config(instance)
        try:
            cfg = instance.adapter.apply_form(deepcopy(saved_cfg), form)
        except ValueError as exc:  # a number field that is not a number
            return SaveResult(saved_cfg, [f"Invalid value: {exc}"],
                              instance_form=typed)

        # Every check runs before anything is written, so a rejected form never
        # leaves the config saved and instance.json not (or the other way round).
        errors: list[str] = []
        log_max_mb = instance.log_max_mb
        if "log_max_mb" in typed:
            try:
                log_max_mb = parse_log_max_mb(typed["log_max_mb"])
            except ValueError as exc:
                errors.append(str(exc))
        errors += self.preflight(instance, cfg)
        if errors:
            return SaveResult(cfg, errors, instance_form=typed)
        try:
            self.store.save_config(instance, cfg)
        except InstanceError as exc:
            return SaveResult(cfg, [str(exc)], instance_form=typed)

        if display := typed.get("display_name", "").strip():
            instance.name = display
        instance.log_max_mb = log_max_mb
        self.store.save_meta(instance)

        try:
            reason = self.docker.needs_recreate(instance, cfg)
        except DockerError:
            reason = None
        return SaveResult(cfg, notice=RECREATE_NOTICE.format(reason) if reason else None)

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
