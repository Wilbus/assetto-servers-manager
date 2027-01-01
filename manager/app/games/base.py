"""What a hosted game has to provide.

A game is a *module* in this package (`acevo`, `ac`): functions over a config
document and the game's files, with no state of their own. `Game` spells out what
the rest of the manager calls on one; `games.GAMES` lists them by key. An instance
names its game in instance.json, and `Instance.adapter` is that module.

What only one game has (a Players list read from its log, a mode-dependent edit
form) stays in that game's module and is called where it is already known which
game it is.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ..config import Settings


@dataclass(frozen=True)
class PortSpec:
    """One port a server is reached on. It advertises that number itself, so the
    host always publishes the same one."""

    port: int
    protocol: str  # "tcp" | "udp"
    # What listens for it inside the container, when that is not the game itself.
    container_port: int | None = None

    @property
    def key(self) -> str:
        return f"{self.port}/{self.protocol}"

    @property
    def container_key(self) -> str:
        return f"{self.container_port or self.port}/{self.protocol}"


def server_ports(server: dict, http_container_port: int | None = None) -> list[PortSpec]:
    """The ports in a config's Server section, which every game keeps under the
    same three names. One that is not a number is left out: validate() says so."""
    specs = []
    for key, protocol in (("TcpPort", "tcp"), ("UdpPort", "udp"), ("HttpPort", "tcp")):
        try:
            specs.append(PortSpec(int(server.get(key) or 0), protocol,
                                  http_container_port if key == "HttpPort" else None))
        except (TypeError, ValueError, OverflowError):
            continue
    # TCP and UDP commonly share a number; dedupe on port+protocol.
    seen, unique = set(), []
    for spec in specs:
        if spec.port and spec.key not in seen:
            seen.add(spec.key)
            unique.append(spec)
    return unique


@dataclass(frozen=True)
class Field:
    """One editable config field, used to render and validate the edit form."""

    path: str            # dotted path into the config document
    label: str
    kind: str            # text | area | password | int | number | bool | select | time
    section: str
    options: list[tuple[str, str]] | None = None
    help: str = ""
    minimum: float | None = None
    maximum: float | None = None
    hx: dict[str, str] | None = None  # extra attributes for reactive fields
    default: str | None = None        # shown when the config has no value yet
    recommended: tuple[str, ...] = () # any other value of a select shows `warning`
    warning: str = ""


@dataclass(frozen=True)
class ContainerSpec:
    """What is particular to one game's containers. Everything they share (name,
    network, ports, log cap, labels) is DockerController's."""

    volumes: dict[str, dict[str, str]]        # host path -> {"bind": ..., "mode": ...}
    environment: list[str] = field(default_factory=list)
    # The uid to run as; None leaves it to the image's own entrypoint.
    user: str | None = None


class Game(Protocol):
    """The interface of a game module. Paths are the manager's own view unless
    they say otherwise."""

    KEY: str                    # what instance.json stores
    DISPLAY_NAME: str
    APP_ID: int                 # the dedicated server's Steam app
    EXECUTABLE: str             # what an install is recognised by
    CONFIG_FILENAME: str        # the config document, in the instance directory
    CONFIG_SECTIONS: tuple[str, ...]    # its parts that must be objects
    # What the server's container uses of the instance directory, made up front:
    # Docker makes a missing bind source itself, as root.
    INSTANCE_DIRS: tuple[str, ...]
    IMAGE_SETTING: str          # the environment variable naming its image
    EDIT_TEMPLATE: str          # its part of the edit form
    LOG_HINT: str               # how fast its log grows, for the size limit's hint
    HAS_ROSTER: bool            # its log names who is on, for the Players list
    NEEDS_INSTALL: bool         # nothing runs until the Steam app is installed
    INSTALL_HINT: str           # what the Steam page says about that app, or ""

    # -- install --
    def game_dir_in(self, library: Path | str) -> Path: ...
    def is_installed(self, game_dir: Path) -> bool: ...

    # -- config --
    def default_config(self) -> dict: ...
    def apply_form(self, cfg: dict, form: dict[str, list[str]]) -> dict: ...
    def validate(self, cfg: dict, game_dir: Path | None,
                 mods_dir: Path | None = None) -> list[str]: ...
    def ports(self, cfg: dict) -> list[PortSpec]: ...
    def summary(self, cfg: dict) -> dict[str, str]: ...
    def max_players(self, cfg: dict) -> int | None: ...
    def preview(self, cfg: dict, game_dir: Path | None,
                mods_dir: Path | None = None) -> str: ...

    # -- content --
    def mods_dir(self, settings: Settings) -> Path: ...
    def catalog(self, game_dir: Path, mods_dir: Path | None = None) -> dict: ...
    def edit_context(self, cfg: dict, content: dict) -> dict: ...

    # -- running --
    def query_players(self, host: str, cfg: dict,
                      timeout: float = 1.0) -> int | None: ...
    def place_files(self, directory: Path, cfg: dict, game_dir: Path,
                    mods_dir: Path) -> None:
        """Put what the server reads in its instance directory. Raises ModError
        for a selection that cannot be put together, before replacing anything."""

    def server_paths(self, directory: Path) -> Iterable[Path]:
        """What the server's own user has to be able to write."""

    def image(self, settings: Settings) -> str: ...
    def container(self, settings: Settings, instance_id: str,
                  host_library: str) -> ContainerSpec: ...
    def stale(self, attrs: dict) -> str | None:
        """Why a container (as inspected) can never work as this game's do now,
        as a clause for "recreated because ...", or None."""
