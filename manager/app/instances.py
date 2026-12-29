"""Instance storage: one directory per server, no database.

Config is the source of truth on disk; *runtime* state is never stored here, it is
read back from Docker (see docker_ctl). That split is what lets the manager be
restarted, or crash, without losing track of running servers.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import shutil
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .games import DEFAULT_GAME, GAMES
from .games.base import Game
from .mods import ModError
from .util import zones
from .util.fs import chown_paths, write_atomic

log = logging.getLogger(__name__)

META_FILENAME = "instance.json"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}[a-z0-9]$")
# What a lookup accepts: anything that is a plain directory name. Looser than
# ID_RE on purpose -- an instance directory made by hand must still be listed --
# but it can never be "..", a hidden file or a path.
LOOKUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

# How much console log Docker keeps per server, in MB. Without a cap a server's
# log grows until the disk is full; Trace-level logging can get there fast.
DEFAULT_LOG_MAX_MB = 1000
LOG_MAX_MB_RANGE = (10, 100_000)


def parse_log_max_mb(raw) -> int:
    """A log cap in MB, or ValueError saying why it is not one."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"Log size limit must be a whole number of MB, "
                         f"not {raw!r}") from None
    low, high = LOG_MAX_MB_RANGE
    if not low <= value <= high:
        raise ValueError(f"Log size limit must be between {low} and {high} MB")
    return value


def _log_max_mb(raw) -> int:
    """The saved cap, or the default for a server saved before it existed (or a
    hand-edited value that is not one)."""
    try:
        return parse_log_max_mb(raw)
    except ValueError:
        return DEFAULT_LOG_MAX_MB


# -- scheduled restarts -------------------------------------------------------- #
#
# The one thing about a server that is neither its configuration nor its runtime
# state: when the *manager* restarts it. So it lives here, in instance.json,
# rather than in server_launcher.json (which the stock launcher also reads) or in
# the container (which is rebuilt). See services/schedule.py for what happens.

DEFAULT_RESTART_MESSAGE = "Scheduled restart in {minutes} minutes."
DEFAULT_WARN_MINUTES = 5
RESTART_MESSAGE_MAX = 200
RESTART_WARN_MAX = 1440          # a day: the longest lead worth offering

# 0 is Monday, as datetime.date.weekday() counts them.
DAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# The same days as the form's field names, `restart_days.<n>`.
DAY_NAMES = frozenset(str(day) for day in range(7))

# The edit form's schedule fields as typed: single-valued, unlike the days, which
# are one checkbox each. This is what SaveResult.instance_form carries back.
SCHEDULE_FORM_FIELDS = ("restart_times", "restart_zone", "restart_warn_minutes",
                        "restart_message")

# 24-hour, and no more: the hour alternatives cover 0-19 and 20-23, so 24:00 and
# 99:00 are not it.
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _as_list(raw) -> list:
    if isinstance(raw, list | tuple):
        return list(raw)
    return [raw] if raw not in (None, "") else []


def one_line(text: str, limit: int = RESTART_MESSAGE_MAX) -> str:
    """Text as one printable line, however it was typed.

    A restart message ends up in a server's log beside the server's own lines,
    where a newline would let it forge one. Being told "no" costs more than being
    shortened, so this cuts rather than refuses.
    """
    printable = "".join(char if char.isprintable() else " " for char in text)
    return " ".join(printable.split())[:limit]


def parse_times(raw) -> list[str]:
    """Comma- or space-separated "HH:MM" times, normalised, deduped and sorted.

    "4:00" and "04:00" are the same time; anything else is a ValueError saying
    so, naming what it could not read.
    """
    if isinstance(raw, str):
        raw = raw.replace(";", ",")
    if not isinstance(raw, list | tuple):
        raw = [raw]
    times: list[str] = []
    for entry in raw:
        for part in str(entry).replace(",", " ").split():
            if not (match := _TIME.match(part)):
                raise ValueError(f"Restart time {part!r} is not a 24-hour HH:MM time")
            if (normalised := f"{int(match[1]):02d}:{match[2]}") not in times:
                times.append(normalised)
    return sorted(times)


@dataclass
class RestartSchedule:
    """When a server restarts itself, and what it is told first.

    `times` are wall-clock "HH:MM" read in `zone`; an empty zone is the manager's
    own. `days` empty means every day. Nothing here is derived from the server:
    it is what the manager does, which is why it is not in the game's config.
    """

    enabled: bool = False
    times: list[str] = field(default_factory=list)
    days: list[int] = field(default_factory=list)
    zone: str = ""
    warn_minutes: int = DEFAULT_WARN_MINUTES
    message: str = DEFAULT_RESTART_MESSAGE

    @property
    def active(self) -> bool:
        """Whether there is anything for the scheduler to do."""
        return self.enabled and bool(self.times)

    def to_meta(self) -> dict:
        return {"enabled": self.enabled, "times": list(self.times),
                "days": list(self.days), "zone": self.zone,
                "warn_minutes": self.warn_minutes, "message": self.message}

    @classmethod
    def from_meta(cls, raw) -> RestartSchedule:
        """A schedule as stored, tolerating anything: these files are edited by
        hand, and one wrong field must not stop a server being listed."""
        if not isinstance(raw, dict):
            return cls()
        try:
            times = parse_times(raw.get("times") or [])
        except ValueError:
            times = []
            log.warning("ignoring restart times in %r", raw.get("times"))
        # Not a bool: True is 1, which would quietly become Tuesday.
        days = sorted({day for day in _as_list(raw.get("days"))
                       if isinstance(day, int) and not isinstance(day, bool)
                       and 0 <= day <= 6})
        try:
            warn = int(raw.get("warn_minutes", DEFAULT_WARN_MINUTES))
        except (TypeError, ValueError):
            warn = DEFAULT_WARN_MINUTES
        message = raw.get("message")
        return cls(enabled=bool(raw.get("enabled")), times=times, days=days,
                   zone=str(raw.get("zone") or ""),
                   warn_minutes=max(0, min(warn, RESTART_WARN_MAX)),
                   message=one_line(message) if isinstance(message, str)
                   and message.strip() else DEFAULT_RESTART_MESSAGE)


def parse_restart_schedule(form: dict[str, list[str]]) -> RestartSchedule:
    """The schedule an edit form submitted; ValueError says why it is unusable.

    Called only when the form says it carried the section (`restart_present`), so
    a form saved from elsewhere cannot clear a schedule by omitting it.
    """
    def first(name: str) -> str:
        values = form.get(name)
        return values[0].strip() if values and values[0] else ""

    times = parse_times(first("restart_times"))
    enabled = "restart_enabled" in form
    if enabled and not times:
        raise ValueError("Enter at least one restart time, as HH:MM")

    zone = first("restart_zone")
    if zone and not zones.known(zone):
        raise ValueError(f"Unknown time zone {zone!r} — pick one from the list")

    warn = first("restart_warn_minutes")
    try:
        warn_minutes = int(warn) if warn else 0
    except ValueError:
        raise ValueError(f"Warn must be a whole number of minutes, not {warn!r}") from None
    if not 0 <= warn_minutes <= RESTART_WARN_MAX:
        raise ValueError(f"Warn must be between 0 and {RESTART_WARN_MAX} minutes")

    return RestartSchedule(
        enabled=enabled,
        times=times,
        days=ticked_days(form),
        zone=zone,
        warn_minutes=warn_minutes,
        message=one_line(first("restart_message")) or DEFAULT_RESTART_MESSAGE,
    )


def ticked_days(form: dict[str, list[str]]) -> list[int]:
    """The days an edit form ticked. One checkbox per day, named after it, so
    "ticked" is the only thing that has to be read: an unticked box submits
    nothing and is indistinguishable from one that was never rendered.

    Anything else named `restart_days.<something>` is not a day this manager
    renders and is ignored rather than trusted: the form cannot produce it, and a
    day outside 0-6 would leave a schedule that never fires. Matched against the
    seven names rather than parsed, because `isdigit` also accepts ² -- and
    `int("²")` raises.
    """
    tails = {name.removeprefix("restart_days.") for name in form
             if name.startswith("restart_days.")}
    return sorted(int(day) for day in tails & DAY_NAMES)


class InstanceError(Exception):
    """A problem the user can fix, safe to render in the UI."""


class InstanceNotFound(InstanceError):
    """No instance has that id (a stale link, or one deleted in another tab)."""


def _read_object(path: Path) -> dict:
    """The JSON object in one of an instance's files. These get edited by hand, so
    a broken one is an InstanceError that names it, not a crash."""
    name = f"{path.parent.name}/{path.name}"
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise InstanceError(f"Cannot read {name}: {exc}") from exc
    if not isinstance(doc, dict):
        raise InstanceError(f"Cannot read {name}: it is not a JSON object")
    return doc


@dataclass
class Instance:
    id: str
    name: str
    created: str
    game: str = DEFAULT_GAME        # a key of games.GAMES
    autostart: bool = False
    steam_library: str | None = None  # host path; None means the default library
    # Docker's log cap for this server's container (see docker_ctl.log_config).
    log_max_mb: int = DEFAULT_LOG_MAX_MB
    # When the manager restarts this server, and what it says first.
    restart_schedule: RestartSchedule = field(default_factory=RestartSchedule)
    meta: dict = field(default_factory=dict)

    @property
    def adapter(self) -> Game:
        """The module that knows this server's game."""
        return GAMES[self.game]

    def to_meta(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "created": self.created,
            "game": self.game,
            "autostart": self.autostart,
            "steam_library": self.steam_library,
            "log_max_mb": self.log_max_mb,
            "restart_schedule": self.restart_schedule.to_meta(),
            **self.meta,
        }


def slugify(name: str) -> str:
    """A container-name-safe id derived from a display name."""
    ascii_name = (unicodedata.normalize("NFKD", name)
                  .encode("ascii", "ignore").decode())
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")
    return slug[:40].strip("-") or "server"


class InstanceStore:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = settings.instances_dir
        self._unreadable: set[str] = set()  # already warned about
        self._files_lock = threading.Lock()

    # -- reading -------------------------------------------------------------

    def dir_for(self, instance_id: str) -> Path:
        return self.root / instance_id

    def list(self) -> list[Instance]:
        if not self.root.is_dir():
            return []
        found = []
        for entry in sorted(self.root.iterdir()):
            if (entry / META_FILENAME).is_file():
                try:
                    found.append(self.get(entry.name))
                except InstanceError as exc:
                    # A broken directory should not break the list. Said once:
                    # this runs on every status poll.
                    if entry.name not in self._unreadable:
                        self._unreadable.add(entry.name)
                        log.warning("leaving out a server: %s", exc)
                else:
                    self._unreadable.discard(entry.name)
        return found

    def get(self, instance_id: str) -> Instance:
        # The id arrives from a URL: refuse anything that is not an id before it
        # reaches a path join.
        path = self.dir_for(instance_id) / META_FILENAME
        if not LOOKUP_RE.match(instance_id) or not path.is_file():
            raise InstanceNotFound(f"No such instance: {instance_id}")
        meta = _read_object(path)
        game = meta.get("game") or DEFAULT_GAME
        if game not in GAMES:
            raise InstanceError(f"{instance_id} is for a game this manager does not "
                                f"know: {game!r}")
        # Networking is fixed by the manager now, so an old server's choice of it is
        # dropped rather than carried in `meta`.
        known = {f.name for f in dataclasses.fields(Instance)} - {"meta"}
        known |= {"network_mode"}
        return Instance(
            id=meta.get("id", instance_id),
            name=meta.get("name", instance_id),
            created=meta.get("created", ""),
            game=game,
            autostart=bool(meta.get("autostart", False)),
            steam_library=meta.get("steam_library") or None,
            log_max_mb=_log_max_mb(meta.get("log_max_mb")),
            restart_schedule=RestartSchedule.from_meta(meta.get("restart_schedule")),
            meta={k: v for k, v in meta.items() if k not in known},
        )

    def load_config(self, instance: Instance) -> dict:
        path = self.dir_for(instance.id) / instance.adapter.CONFIG_FILENAME
        if not path.is_file():
            raise InstanceError(f"{instance.id} has no {path.name}")
        cfg = _read_object(path)
        for section in instance.adapter.CONFIG_SECTIONS:
            if not isinstance(cfg.get(section, {}), dict):
                raise InstanceError(
                    f"Cannot read {instance.id}/{path.name}: {section} is not an object")
        return cfg

    def save_config(self, instance: Instance, cfg: dict) -> None:
        # The server's files first: sync_files refuses some configs, and a caller
        # told "not saved" must find nothing saved. It only reads cfg, so this
        # ordering is free.
        self.sync_files(instance, cfg)
        path = self.dir_for(instance.id) / instance.adapter.CONFIG_FILENAME
        write_atomic(path, json.dumps(cfg, indent=2, ensure_ascii=False))
        # The atomic replace leaves a fresh root-owned file, so re-apply ownership
        # or the server loses read access after the first edit.
        self.grant_server_access(instance)

    # -- the server's files --------------------------------------------------

    def mods_dir_for(self, instance_id: str) -> Path:
        """The flat mod set an AC EVO server's container sees at /mods."""
        return self.dir_for(instance_id) / "mods"

    def sync_files(self, instance: Instance, cfg: dict) -> None:
        """Put what this config makes the server read in its instance directory:
        the mods it uses, and whatever else its game keeps there.

        One at a time, since a rebuild shares its staging directory and a mod
        upload can arrive while a server is being started.
        """
        game = instance.adapter
        with self._files_lock:
            try:
                game.place_files(self.dir_for(instance.id), cfg, self.game_dir(instance),
                                 game.mods_dir(self.settings))
            except ModError as exc:
                raise InstanceError(str(exc)) from exc
            self.grant_server_access(instance)

    # -- libraries -----------------------------------------------------------

    def host_library(self, instance: Instance) -> str:
        return instance.steam_library or self.settings.host_library_dir

    def local_library(self, instance: Instance) -> Path:
        return self.settings.to_local_library(self.host_library(instance))

    def game_dir(self, instance: Instance) -> Path:
        """Manager-visible path to the installed game for this instance."""
        return instance.adapter.game_dir_in(self.local_library(instance))

    def host_game_dir(self, instance: Instance) -> str:
        """The same directory as the Docker daemon must be told about it."""
        return str(instance.adapter.game_dir_in(self.host_library(instance)))

    # -- writing -------------------------------------------------------------

    def create(self, name: str, cfg: dict | None = None,
               steam_library: str | None = None, game: str = DEFAULT_GAME) -> Instance:
        if game not in GAMES:
            raise InstanceError(f"Unknown game {game!r}")
        instance_id = self._unique_id(slugify(name))
        directory = self.dir_for(instance_id)
        if directory.exists():
            raise InstanceError(f"{instance_id} already exists")

        instance = Instance(
            id=instance_id,
            name=name.strip() or instance_id,
            created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            game=game,
            steam_library=steam_library,
        )

        # These must exist before the container is created: Docker makes a missing
        # bind source itself, as root, and the game then cannot read it.
        for subdirectory in instance.adapter.INSTANCE_DIRS:
            (directory / subdirectory).mkdir(parents=True)
        self.save_meta(instance)
        try:
            self.save_config(instance, cfg if cfg is not None
                             else instance.adapter.default_config())
        except Exception:
            self.delete(instance)       # or it would be listed without a config
            raise
        self.grant_server_access(instance)
        return instance

    def grant_server_access(self, instance: Instance) -> None:
        """Let the server's container write what it has to.

        The manager runs as root but a game runs as an unprivileged user inside its
        container, and cannot write what that user does not own.
        """
        # Best effort: a rootless or userns-remapped setup may not allow it, and the
        # config is only read. Results writing may still fail in that case.
        chown_paths(instance.adapter.server_paths(self.dir_for(instance.id)),
                    self.settings.server_uid)

    def save_meta(self, instance: Instance) -> None:
        path = self.dir_for(instance.id) / META_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, json.dumps(instance.to_meta(), indent=2))

    def delete(self, instance: Instance) -> None:
        shutil.rmtree(self.dir_for(instance.id), ignore_errors=True)

    def _unique_id(self, base: str) -> str:
        if not ID_RE.match(base):
            base = f"s-{base}"[:40].strip("-")
        candidate, n = base, 2
        while self.dir_for(candidate).exists():
            suffix = f"-{n}"
            # Trim the base rather than overflow the id's length limit.
            candidate = base[:40 - len(suffix)].rstrip("-") + suffix
            n += 1
        return candidate

    # -- port conflicts ------------------------------------------------------

    def port_conflicts(self, instance: Instance, cfg: dict) -> list[str]:
        """Ports in `cfg` already claimed by a *different* instance.

        Checked before create and before applying an edit, because two servers
        sharing a port fail at bind time with an error nobody reads.
        """
        wanted = {spec.key: spec for spec in instance.adapter.ports(cfg)}
        problems = []
        for other in self.list():
            if other.id == instance.id:
                continue
            try:
                other_cfg = self.load_config(other)
            except InstanceError:
                continue
            for spec in other.adapter.ports(other_cfg):
                if spec.key in wanted:
                    problems.append(
                        f"Port {spec.port}/{spec.protocol} is already used by "
                        f"{other.name!r}")
        return problems
