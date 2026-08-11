"""Instance storage: one directory per server, no database.

Config is the source of truth on disk; *runtime* state is never stored here, it is
read back from Docker (see docker_ctl). That split is what lets the manager be
restarted, or crash, without losing track of running servers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .games import GameAdapter, PortSpec, get_adapter, resolve_game_dir

META_FILENAME = "instance.json"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}[a-z0-9]$")


class InstanceError(Exception):
    """A problem the user can fix, safe to render in the UI."""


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
        path = self.dir_for(instance_id) / META_FILENAME
        if not path.is_file():
            raise InstanceError(f"No such instance: {instance_id}")
        meta = json.loads(path.read_text())
        known = {"id", "name", "game", "created", "autostart", "steam_library",
                 "network_mode"}
        return Instance(
            id=meta.get("id", instance_id),
            name=meta.get("name", instance_id),
            game=meta.get("game", "acevo"),
            created=meta.get("created", ""),
            autostart=bool(meta.get("autostart", False)),
            steam_library=meta.get("steam_library") or None,
            network_mode=meta.get("network_mode") or "host",
            meta={k: v for k, v in meta.items() if k not in known},
        )

    def load_config(self, instance: Instance) -> dict:
        path = self.dir_for(instance.id) / instance.adapter.config_filename
        if not path.is_file():
            raise InstanceError(f"{instance.id} has no {path.name}")
        return json.loads(path.read_text(encoding="utf-8-sig"))

    def save_config(self, instance: Instance, cfg: dict) -> None:
        path = self.dir_for(instance.id) / instance.adapter.config_filename
        _write_atomic(path, json.dumps(cfg, indent=2, ensure_ascii=False))
        # The atomic replace leaves a fresh root-owned file, so re-apply ownership
        # or the server loses read access after the first edit.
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
        uid = self.settings.server_uid
        directory = self.dir_for(instance.id)
        try:
            for path in (directory, directory / "results", directory / "logs"):
                if path.exists():
                    os.chown(path, uid, uid)
            config = directory / instance.adapter.config_filename
            if config.exists():
                os.chown(config, uid, uid)
        except (PermissionError, OSError):
            # Not fatal: a rootless or userns-remapped setup may not allow it, and
            # the config is only read. Results writing may still fail.
            pass

    def save_meta(self, instance: Instance) -> None:
        path = self.dir_for(instance.id) / META_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(path, json.dumps(instance.to_meta(), indent=2))

    def delete(self, instance: Instance) -> None:
        shutil.rmtree(self.dir_for(instance.id), ignore_errors=True)

    def _unique_id(self, base: str) -> str:
        if not ID_RE.match(base):
            base = f"s-{base}"[:40].strip("-")
        candidate, n = base, 2
        while self.dir_for(candidate).exists():
            candidate = f"{base}-{n}"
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


def _write_atomic(path: Path, text: str) -> None:
    """Write via a temp file so a crash mid-write cannot truncate a live config."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
