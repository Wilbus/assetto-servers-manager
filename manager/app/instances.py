"""Instance storage: one directory per server, no database.

Config is the source of truth on disk; *runtime* state is never stored here, it is
read back from Docker (see docker_ctl). That split is what lets the manager be
restarted, or crash, without losing track of running servers.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .games import GameAdapter, get_adapter, resolve_game_dir
from .mods import iter_packages
from .util.fs import chown_paths, link_or_copy, write_atomic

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


class InstanceError(Exception):
    """A problem the user can fix, safe to render in the UI."""


class InstanceNotFound(InstanceError):
    """No instance has that id (a stale link, or one deleted in another tab)."""


@dataclass
class Instance:
    id: str
    name: str
    game: str
    created: str
    autostart: bool = False
    steam_library: str | None = None  # host path; None means the default library
    # "host" or "bridge". Host networking is the default because the AC EVO
    # backend's UDP reachability probe fails through Docker's NAT publishing --
    # see docker_ctl.create(). Bridge is kept for games that do not care.
    network_mode: str = "host"
    # Docker's log cap for this server's container (see docker_ctl.log_config).
    log_max_mb: int = DEFAULT_LOG_MAX_MB
    meta: dict = field(default_factory=dict)

    @property
    def adapter(self) -> GameAdapter:
        return get_adapter(self.game)

    def to_meta(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "game": self.game,
            "created": self.created,
            "autostart": self.autostart,
            "steam_library": self.steam_library,
            "network_mode": self.network_mode,
            "log_max_mb": self.log_max_mb,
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
                except InstanceError:
                    continue  # a half-written directory should not break the list
        return found

    def get(self, instance_id: str) -> Instance:
        # The id arrives from a URL: refuse anything that is not an id before it
        # reaches a path join.
        path = self.dir_for(instance_id) / META_FILENAME
        if not LOOKUP_RE.match(instance_id) or not path.is_file():
            raise InstanceNotFound(f"No such instance: {instance_id}")
        meta = json.loads(path.read_text())
        known = {f.name for f in dataclasses.fields(Instance)} - {"meta"}
        return Instance(
            id=meta.get("id", instance_id),
            name=meta.get("name", instance_id),
            game=meta.get("game", "acevo"),
            created=meta.get("created", ""),
            autostart=bool(meta.get("autostart", False)),
            steam_library=meta.get("steam_library") or None,
            network_mode=meta.get("network_mode") or "host",
            log_max_mb=_log_max_mb(meta.get("log_max_mb")),
            meta={k: v for k, v in meta.items() if k not in known},
        )

    def load_config(self, instance: Instance) -> dict:
        path = self.dir_for(instance.id) / instance.adapter.config_filename
        if not path.is_file():
            raise InstanceError(f"{instance.id} has no {path.name}")
        return json.loads(path.read_text(encoding="utf-8-sig"))

    def save_config(self, instance: Instance, cfg: dict) -> None:
        # Mods first: sync_mods refuses some configs, and a caller told "not saved"
        # must find nothing saved. It only reads cfg, so this ordering is free.
        self.sync_mods(instance, cfg)
        path = self.dir_for(instance.id) / instance.adapter.config_filename
        write_atomic(path, json.dumps(cfg, indent=2, ensure_ascii=False))
        # The atomic replace leaves a fresh root-owned file, so re-apply ownership
        # or the server loses read access after the first edit.
        self.grant_server_access(instance)

    # -- mods ----------------------------------------------------------------

    def mods_dir_for(self, instance_id: str) -> Path:
        """The flat mod set this instance's container sees at /mods."""
        return self.dir_for(instance_id) / "mods"

    def sync_mods(self, instance: Instance, cfg: dict) -> None:
        """Materialise just the mods this instance's grid needs.

        The store holds every installed package; a server should load only what it
        allows, so this rebuilds a flat directory of hardlinks to the packages that
        declare at least one selected car. Hardlinks because a `.kspkg` runs to
        hundreds of megabytes and both trees live under `data/`, and because a
        symlink's target path would have to exist inside the container too.

        Rebuilt from scratch rather than patched: deselecting a car has to actually
        remove the content, and a half-updated directory is worse than a slow one.
        """
        adapter = instance.adapter
        mod_cars = getattr(adapter, "mod_cars", None)
        if mod_cars is None:
            return  # a game with no mod support

        selected = adapter.selected_cars(cfg)

        target = self.mods_dir_for(instance.id)
        staging = target.with_name(target.name + ".tmp")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)

        placed: dict[str, str] = {}  # filename -> package that put it there
        for package in iter_packages(self.settings.mods_dir):
            if not any(car["name"] in selected for car in mod_cars(package.path)):
                continue
            for source in package.files:
                if source.name in placed:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise InstanceError(
                        f"Mod packages {placed[source.name]!r} and "
                        f"{package.name!r} both contain {source.name!r}. The "
                        "server reads one flat folder, so they cannot be used "
                        "together — rename one or deselect its cars.")
                placed[source.name] = package.name
                link_or_copy(source, staging / source.name)

        shutil.rmtree(target, ignore_errors=True)
        staging.replace(target)
        self.grant_server_access(instance)

    # -- libraries -----------------------------------------------------------

    def host_library(self, instance: Instance) -> str:
        return instance.steam_library or self.settings.host_library_dir

    def local_library(self, instance: Instance) -> Path:
        return self.settings.to_local_library(self.host_library(instance))

    def game_dir(self, instance: Instance) -> Path:
        """Manager-visible path to the installed game for this instance."""
        return resolve_game_dir(self.local_library(instance), instance.adapter)

    def host_game_dir(self, instance: Instance) -> str:
        """The same directory as the Docker daemon must be told about it."""
        return str(resolve_game_dir(self.host_library(instance), instance.adapter))

    # -- writing -------------------------------------------------------------

    def create(self, name: str, game: str, cfg: dict | None = None,
               steam_library: str | None = None) -> Instance:
        adapter = get_adapter(game)
        instance_id = self._unique_id(slugify(name))
        directory = self.dir_for(instance_id)
        if directory.exists():
            raise InstanceError(f"{instance_id} already exists")

        instance = Instance(
            id=instance_id,
            name=name.strip() or instance_id,
            game=game,
            created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            steam_library=steam_library,
        )

        (directory / "results").mkdir(parents=True)
        (directory / "logs").mkdir(exist_ok=True)
        # Must exist before the container is created: Docker makes a missing bind
        # source itself, as root, and the game then cannot read it.
        (directory / "mods").mkdir(exist_ok=True)
        self.save_meta(instance)
        self.save_config(instance, cfg if cfg is not None else adapter.default_config())
        self.grant_server_access(instance)
        return instance

    def grant_server_access(self, instance: Instance) -> None:
        """Let the server container write results and logs.

        The manager runs as root but the game runs as an unprivileged user inside
        its container (wineuser, uid 1010 in the docker-wine base image). Without
        this the game silently fails to write anything under /config.
        """
        directory = self.dir_for(instance.id)
        # Best effort: a rootless or userns-remapped setup may not allow it, and the
        # config is only read. Results writing may still fail in that case.
        chown_paths([directory, directory / "results", directory / "logs",
                     directory / "mods", *(directory / "mods").glob("*"),
                     directory / instance.adapter.config_filename],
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
