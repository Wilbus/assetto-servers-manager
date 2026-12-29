"""What can be done to an instance, independent of how the request arrived.

Routes translate HTTP into calls here and results back into pages; everything that
decides something -- whether a config may be saved or started, what a card shows --
lives in this module so it is decided the same way everywhere.
"""

from __future__ import annotations

import logging
import time
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..config import Settings
from ..docker_ctl import MISSING, DockerController, DockerError, Status
from ..games import DEFAULT_GAME, acevo
from ..games.acevo_log import Driver
from ..games.base import PortSpec
from ..instances import (
    DAY_LABELS,
    LOG_MAX_MB_RANGE,
    RESTART_MESSAGE_MAX,
    RESTART_WARN_MAX,
    SCHEDULE_FORM_FIELDS,
    Instance,
    InstanceError,
    InstanceNotFound,
    InstanceStore,
    parse_log_max_mb,
    parse_restart_schedule,
    ticked_days,
)
from ..util import zones
from ..util.dotpath import get_path
from . import history as hist
from . import schedule as sched
from . import settings_file
from .history import HistoryError, PlayerHistory
from .players import PlayerProbe
from .roster import RosterWatcher

log = logging.getLogger(__name__)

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
    next_restart: sched.NextRestart | None = None   # None: no schedule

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
class HistoryView:
    """What the History tab shows for one server."""

    row: InstanceRow               # for the header both tabs share
    window: hist.Window
    points: list[tuple[int, int]]  # (bucket start, peak); a missing bucket is a gap
    error: str | None = None       # the history file could not be read

    @property
    def range(self) -> str:
        return self.window.range

    @property
    def ranges(self) -> list[tuple[str, str]]:
        return [(key, label) for key, (label, _span, _bucket) in hist.RANGES.items()]

    @property
    def peak(self) -> int | None:
        return max((players for _t, players in self.points), default=None)

    @property
    def step(self) -> str:
        """How long one step of the graph is, in words."""
        return hist.bucket_label(self.window.bucket)

    @property
    def chart(self) -> dict:
        """What history-chart.js draws: unix seconds throughout."""
        return {"start": self.window.start, "end": self.window.end,
                "bucket": self.window.bucket, "range": self.window.range,
                "points": [[t, players] for t, players in self.points]}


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
                 roster: RosterWatcher, history: PlayerHistory) -> None:
        self.settings = settings
        self.store = store
        self.docker = docker
        self.players = players
        self.roster = roster
        self.history = history

    # -- reading -------------------------------------------------------------

    def rows(self, instances: list[Instance] | None = None) -> list[InstanceRow]:
        """Rows with live status from Docker and live counts from the servers."""
        instances = self.store.list() if instances is None else instances
        try:
            statuses, docker_error = self.docker.statuses(), None
        except DockerError as exc:
            statuses, docker_error = None, str(exc)

        loaded: list[tuple[Instance, dict, Status | None, str | None]] = []
        for instance in instances:
            try:
                cfg, problem = self.store.load_config(instance), None
            except InstanceError as exc:
                cfg, problem = {}, str(exc)
            status = (None if statuses is None else
                      statuses.get(self.docker.container_name(instance), MISSING))
            loaded.append((instance, cfg, status, problem))

        counts = self.players.counts(
            (instance, cfg) for instance, cfg, status, _ in loaded
            if cfg and status is not None and status.running)

        # One clock for the whole page, so every card counts down from the same
        # moment; the schedule is read from instance.json, so this costs no calls.
        now = datetime.now(timezone.utc)
        default_zone = self.zone()
        return [InstanceRow(
            instance=instance,
            status=status,
            error=docker_error or problem,
            summary=instance.adapter.summary(cfg) if cfg else {},
            ports=instance.adapter.ports(cfg) if cfg else [],
            players=counts.get(instance.id),
            max_players=instance.adapter.max_players(cfg) if cfg else None,
            # Only a running server has a restart coming: the schedule says
            # nothing about starting one, so a stopped server's card would be
            # counting down to something that will not happen.
            next_restart=(sched.view(instance.restart_schedule, default_zone, now)
                          if status is not None and status.running else None),
        ) for instance, cfg, status, problem in loaded]

    def zone(self):
        """The manager's own zone: what a schedule with no zone of its own means."""
        return zones.fallback(self.settings.tz)

    def zone_hint(self, name: str) -> tuple[str, bool]:
        """What the schedule card says about a typed zone, for the edit page and
        the hint it re-renders as the field is typed."""
        return sched.zone_hint(name, self.zone(), datetime.now(timezone.utc))

    def row(self, instance: Instance) -> InstanceRow:
        return self.rows([instance])[0]

    def players_view(self, instance: Instance) -> PlayersView:
        """Who is on an AC EVO server: names from its log (followed live by the
        roster watcher), checked against the count the server itself reports."""
        row = self.row(instance)
        try:
            cfg = self.store.load_config(instance)
        except InstanceError:
            cfg = {}
        has_laps = bool(cfg) and acevo.has_laps(cfg)

        drivers = self.roster.snapshot(instance) if row.running else None
        # Judged from the running server's own log, not the saved config: a
        # change to the config only applies from the next Restart.
        cars_advice = (acevo.cars_advice(cfg) if drivers is not None
                       and self.roster.reports_cars(instance) is False else None)
        if drivers is not None and has_laps:
            # Fastest first, then drivers without a lap yet; a stable sort keeps
            # each group in join order.
            drivers = sorted(drivers, key=lambda d: (d.best_ms is None, d.best_ms or 0))
        return PlayersView(row=row, drivers=drivers, has_laps=has_laps,
                           cars_advice=cars_advice)

    def history_view(self, instance: Instance, range_key: str,
                     now: float | None = None) -> HistoryView:
        """A server's recorded player counts over one of hist.RANGES; an
        unknown range is the default one."""
        now = time.time() if now is None else now
        row = self.row(instance)
        try:
            first = (self.history.first_sample(instance.id)
                     if range_key == "all" else None)
            window = hist.window(range_key, now, first)
            points = self.history.series(instance.id, window.start, window.end,
                                         window.bucket)
        except HistoryError as exc:
            return HistoryView(row=row, window=hist.window(range_key, now, None),
                               points=[], error=str(exc))
        return HistoryView(row=row, window=window, points=points)

    def preflight(self, instance: Instance, cfg: dict) -> list[str]:
        """Every reason this config should not be saved or started.

        The one validation path: the edit page, a save and a start all ask this,
        so a start refused for a port clash shows the same reason on the page it
        bounces to.
        """
        game = instance.adapter
        errors = game.validate(cfg, self.store.game_dir(instance),
                               game.mods_dir(self.settings))
        errors += self.store.port_conflicts(instance, cfg)
        try:
            errors += self.docker.host_port_conflicts(instance, cfg)
        except DockerError:
            pass  # an unreachable daemon is reported on its own; never block an edit
        return errors

    # -- editing -------------------------------------------------------------

    def edit_view(self, instance: Instance, cfg: dict) -> dict:
        """Template context for the edit page, from `cfg` as given (saved or not)."""
        game = instance.adapter
        game_dir = self.store.game_dir(instance)
        installed = game.is_installed(game_dir)
        try:
            recreate_reason = self.docker.needs_recreate(instance)
        except DockerError:
            recreate_reason = None
        return {
            "instance": instance,
            "cfg": cfg,
            "installed": installed,
            "game": game,
            "game_dir": game_dir,
            "row": self.row(instance),
            "recreate_reason": recreate_reason,
            "log_max_mb_range": LOG_MAX_MB_RANGE,
            "zone_names": zones.names(),
            "day_labels": DAY_LABELS,
            "restart_warn_max": RESTART_WARN_MAX,
            "restart_message_max": RESTART_MESSAGE_MAX,
            "zone_hint_for": self.zone_hint,
            "get": get_path,
            **game.edit_context(cfg, self._catalog(instance)),
        }

    def fragment_view(self, instance: Instance, form: dict[str, list[str]]) -> dict:
        """Context for the mode-dependent region of the AC EVO form, with an
        in-flight form applied.

        A real fragment request carries the form's hidden `cars_present` marker.
        Without it (a direct URL hit) apply_form would read every absent checkbox
        as "off", so the view falls back to the saved config.
        """
        if instance.game != acevo.KEY:
            raise InstanceNotFound(f"{instance.name} has no mode-dependent settings")
        cfg = self.store.load_config(instance)
        view = (acevo.apply_form(deepcopy(cfg), form)
                if "cars_present" in form else cfg)
        return {"cfg": view, "get": get_path,
                **acevo.edit_context(view, self._catalog(instance))}

    def save(self, instance: Instance, form: dict[str, list[str]]) -> SaveResult:
        typed = {name: form[name][0] for name in ("display_name", "log_max_mb")
                 if form.get(name)}

        # The schedule is the manager's own, not the game's, so it is read from a
        # marker rather than from the config: a form saved from elsewhere must not
        # clear one by leaving the section out. Read and checked before anything
        # that can bail out, so a rejected form comes back as it was typed.
        schedule = instance.restart_schedule
        schedule_errors: list[str] = []
        if "restart_present" in form:
            typed.update({name: form[name][0] for name in SCHEDULE_FORM_FIELDS
                          if form.get(name)})
            # Always, even with nothing ticked: the page falls back to the saved
            # schedule for a field it is not given, and every day unticked is a
            # different schedule from the saved one.
            typed["restart_days"] = ",".join(str(day) for day in ticked_days(form))
            # Whether the box was ticked, not only that it was.
            typed["restart_enabled"] = "1" if "restart_enabled" in form else "0"
            try:
                schedule = parse_restart_schedule(form)
            except ValueError as exc:
                schedule_errors.append(str(exc))

        saved_cfg = self.store.load_config(instance)
        try:
            cfg = instance.adapter.apply_form(deepcopy(saved_cfg), form)
        except ValueError as exc:  # a number field that is not a number
            return SaveResult(saved_cfg,
                              [f"Invalid value: {exc}", *schedule_errors],
                              instance_form=typed)

        # Every check runs before anything is written, so a rejected form never
        # leaves the config saved and instance.json not (or the other way round).
        errors: list[str] = list(schedule_errors)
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
        instance.restart_schedule = schedule
        self.store.save_meta(instance)

        try:
            reason = self.docker.needs_recreate(instance)
        except DockerError:
            reason = None
        return SaveResult(cfg, notice=RECREATE_NOTICE.format(reason) if reason else None)

    def preview(self, instance: Instance) -> str:
        game = instance.adapter
        return game.preview(self.store.load_config(instance),
                            self.store.game_dir(instance),
                            game.mods_dir(self.settings))

    # -- lifecycle -----------------------------------------------------------

    def create(self, name: str, steam_library: str | None,
               game: str = DEFAULT_GAME) -> Instance:
        instance = self.store.create(name=name, steam_library=steam_library or None,
                                     game=game)
        # Ids are made from names, so a new server can take a deleted one's id; a
        # directory removed by hand never had its history forgotten either.
        self._forget_history(instance)
        return instance

    def export(self, instance: Instance) -> str:
        """The server's saved settings, as a file for import_settings to read."""
        return settings_file.dump(instance, self.store.load_config(instance))

    def import_settings(self, data: bytes, name: str = "",
                        steam_library: str | None = None) -> Instance:
        """A new server with the settings in an exported file. `name` replaces the
        one in it."""
        settings = settings_file.load(data)
        instance = self.store.create(
            name=name.strip() or settings.name or "Imported server",
            cfg=settings.config, steam_library=steam_library or None,
            game=settings.game)
        instance.log_max_mb = settings.log_max_mb
        instance.restart_schedule = settings.restart_schedule
        self.store.save_meta(instance)
        self._forget_history(instance)
        return instance

    def start(self, instance: Instance) -> None:
        self._prepare_start(instance)
        self.docker.start(instance)  # creates, or recreates if it drifted

    def restart(self, instance: Instance) -> None:
        self._prepare_start(instance)
        self.docker.restart(instance)

    def stop(self, instance: Instance) -> None:
        self.docker.stop(instance)

    def delete(self, instance: Instance) -> None:
        """Remove the container, then the config. A container that will not go
        keeps the server listed: without its directory nothing would show it."""
        with suppress(DockerError):
            self.docker.stop(instance)  # gracefully if it can; remove() forces it
        try:
            self.docker.remove(instance)
        except DockerError:
            if self._has_container(instance):
                raise
        self.store.delete(instance)
        # After the directory has gone: see PlayerHistory.record.
        self._forget_history(instance)

    def _forget_history(self, instance: Instance) -> None:
        try:
            self.history.forget(instance.id)
        except HistoryError:
            # Not worth failing a create or a delete over: the next create to
            # reuse this id tries again.
            log.exception("could not forget the player history of %s", instance.id)

    def _has_container(self, instance: Instance) -> bool:
        try:
            return self.docker.status(instance).exists
        except DockerError:
            return False  # an unreachable daemon must not block removing a server

    def _prepare_start(self, instance: Instance) -> None:
        """Refuse a saved config that would not run, and put its files in place.

        They are placed on every start as well as on save: a mod may have been
        uploaded or deleted since this config was last written.
        """
        cfg = self.store.load_config(instance)
        if errors := self.preflight(instance, cfg):
            raise PreflightError(errors)
        self.store.sync_files(instance, cfg)

    def _catalog(self, instance: Instance) -> dict:
        game, game_dir = instance.adapter, self.store.game_dir(instance)
        if game.NEEDS_INSTALL and not game.is_installed(game_dir):
            return {"cars": [], "events": {}}
        return game.catalog(game_dir, game.mods_dir(self.settings))
