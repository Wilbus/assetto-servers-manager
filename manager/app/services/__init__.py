"""Application services, wired once per app by `main.create_app`."""

from __future__ import annotations

from dataclasses import dataclass

from ..auth import Auth
from ..config import Settings
from ..docker_ctl import DockerController
from ..instances import InstanceStore
from ..steam import SteamCmd
from .ac_mods import AcModService
from .avatars import SteamAvatars
from .history import HistoryRecorder, PlayerHistory
from .instances import InstanceService
from .mods import ModService
from .players import PlayerProbe
from .roster import RosterWatcher
from .schedule import RestartScheduler


@dataclass
class Services:
    settings: Settings
    auth: Auth
    store: InstanceStore
    docker: DockerController
    steam: SteamCmd
    players: PlayerProbe
    roster: RosterWatcher
    avatars: SteamAvatars
    history: PlayerHistory
    recorder: HistoryRecorder
    scheduler: RestartScheduler
    instances: InstanceService
    mods: ModService
    ac_mods: AcModService
