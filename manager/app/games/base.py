"""The game adapter seam.

Everything game-specific lives behind this interface: the Steam app id, the shape
of the config file, how a config turns into a command line, which ports it wants
published and how to ask a running server how many players it has. Adding a second
game means adding a module here and registering it -- the routes, services and
docker_ctl.py must never import a concrete adapter.

An adapter deliberately knows nothing about the host layout. It contributes
`install_dir` (a name under steamapps/common) and receives an already-resolved
`game_dir`; resolving a library root to a path is the caller's job.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class PortSpec:
    """One published port. Game servers advertise their own port, so the host and
    container port are always identical -- there is no remapping to be had."""

    port: int
    protocol: str  # "tcp" | "udp"
    label: str

    @property
    def key(self) -> str:
        return f"{self.port}/{self.protocol}"


@dataclass(frozen=True)
class Field:
    """One editable config field, used to render and validate the edit form."""

    path: str            # dotted path into the config document
    label: str
    kind: str            # text | password | int | bool | select | seconds
    section: str
    options: list[tuple[str, str]] | None = None
    help: str = ""
    minimum: int | None = None
    maximum: int | None = None
    hx: dict[str, str] | None = None  # extra attributes for reactive fields
    default: str | None = None        # shown when the config has no value yet
    recommended: tuple[str, ...] = () # any other value of a select shows `warning`
    warning: str = ""


@dataclass(frozen=True)
class Driver:
    """One connected player, as the Players list shows them. Lap fields are None
    when the game mode has no laps or none has been completed yet, and `car` is
    None until the log names it."""

    player_id: str              # stable per player (a Steam ID for AC EVO)
    name: str
    joined: datetime | None     # when they connected, timezone-aware
    laps: int = 0
    last_ms: int | None = None
    last_valid: bool | None = None  # False: the last lap was invalid (a cut)
    best_ms: int | None = None      # fastest lap not known to be invalid
    profile_url: str | None = None  # where the name links to, if anywhere
    steam_id: str | None = None     # a SteamID64, for the avatar beside the name
    car: str | None = None          # display name of the car they are in


class Roster(Protocol):
    """Who is on a server, rebuilt from its log. Fed every line of the current
    run in order; asked for the drivers at any point."""

    def feed(self, line: str) -> None: ...

    def drivers(self) -> list[Driver]: ...

    def reports_cars(self) -> bool | None:
        """Whether this run's log names each driver's car; None until it can
        tell. A run that does not gets the adapter's cars_advice()."""


@runtime_checkable
class GameAdapter(Protocol):
    key: str
    display_name: str
    app_id: int
    install_dir: str
    executable: str
    image: str
    config_filename: str

    def default_config(self) -> dict:
        """A fresh config document for a newly created instance."""

    def catalog(self, game_dir: Path, mods_dir: Path | None = None) -> dict:
        """Selectable content (cars, tracks) from the game files, plus any mods.

        `mods_dir` is the central store, so the edit form offers every installed
        mod. What a given server actually loads is a materialised subset of it.
        """

    def mod_cars(self, package_dir: Path) -> list[dict]:
        """Cars declared by one mod package, in the same shape as `catalog`'s.

        The store itself is content-agnostic; this is where a game says how to read
        a mod. Returns [] for a package it cannot make sense of.
        """

    def describe_packfile(self, package_dir: Path) -> dict:
        """What a package's own content files say about themselves, or {}.

        Lets the store recover a car definition for a mod that shipped without one,
        without the store knowing anything about the content format.
        """

    def mod_json_for(self, car_id: str, car: dict | None) -> dict:
        """A car definition document to write for a mod that shipped without one."""

    def fields(self) -> list[Field]:
        """Scalar fields for the edit form, in display order."""

    def validate(self, cfg: dict, game_dir: Path | None,
                 mods_dir: Path | None = None) -> list[str]:
        """Human-readable problems with a config; empty means good to launch."""

    def ports(self, cfg: dict) -> list[PortSpec]:
        """Ports this config wants published, for conflict checks and `docker run`."""

    def container_env(self, cfg: dict, game_dir: str) -> dict[str, str]:
        """Environment for the server container. Must include GAME_DIR."""

    def apply_form(self, cfg: dict, form: dict[str, list[str]]) -> dict:
        """Fold a submitted edit form back into a config document."""

    def summary(self, cfg: dict) -> dict[str, str]:
        """Short key/value overview for the instance list."""

    def edit_context(self, cfg: dict, catalog: dict) -> dict:
        """Template context for the edit form's game-specific parts.

        `cfg` may be the saved config or one overlaid with an in-flight form, so
        the same call serves the page and the fragment re-rendered on a mode change.
        """

    def preview(self, cfg: dict, game_dir: Path | None) -> str:
        """The launch documents this config produces, as text for a human."""

    def selected_cars(self, cfg: dict) -> set[str]:
        """Names of the cars this config puts on the grid (drives mod delivery)."""

    def max_players(self, cfg: dict) -> int | None:
        """The configured player cap, or None when the config does not say."""

    def query_players(self, host: str, cfg: dict,
                      timeout: float = 1.0) -> int | None:
        """Players connected to a *running* server, or None if it did not answer."""

    def new_roster(self) -> Roster:
        """An empty roster that understands this game's server log. Optional: a
        game without one shows "can't list players"."""

    def has_laps(self, cfg: dict) -> bool:
        """Whether the configured sessions have lap times worth showing. Asked
        only of games with new_roster()."""

    def cars_advice(self, cfg: dict) -> str:
        """What to do so the Players list can show cars, for a running server
        whose log does not name them; `cfg` is its saved config, possibly {}.
        Asked only of games with new_roster()."""


_REGISTRY: dict[str, GameAdapter] = {}


def register(adapter: GameAdapter) -> GameAdapter:
    _REGISTRY[adapter.key] = adapter
    return adapter


def get_adapter(key: str) -> GameAdapter:
    try:
        return _REGISTRY[key]
    except KeyError:
        raise KeyError(f"unknown game {key!r}; registered: {sorted(_REGISTRY)}") from None


def all_adapters() -> dict[str, GameAdapter]:
    return dict(_REGISTRY)


def resolve_game_dir(library: Path | str, adapter: GameAdapter) -> Path:
    """Where a given library keeps this game. The single place that path is built."""
    return Path(library) / "steamapps" / "common" / adapter.install_dir
