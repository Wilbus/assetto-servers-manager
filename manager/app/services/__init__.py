"""Application services, wired once per app by `main.create_app`."""

from __future__ import annotations

from dataclasses import dataclass

from ..auth import Auth
from ..config import Settings
from ..docker_ctl import DockerController
from ..instances import InstanceStore
from ..steam import SteamCmd
from .instances import InstanceService
from .mods import ModService
from .players import PlayerProbe


@dataclass
class Services:
    settings: Settings
    auth: Auth
    store: InstanceStore
    docker: DockerController
    steam: SteamCmd
    players: PlayerProbe
    instances: InstanceService
    mods: ModService
