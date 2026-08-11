"""The game adapter seam.

Everything game-specific lives behind this interface: the Steam app id, the shape
of the config file, how a config turns into a command line, and which ports it
wants published. Adding a second game means adding a module here and registering
it -- main.py and docker_ctl.py must never import a concrete adapter.

An adapter deliberately knows nothing about the host layout. It contributes
`install_dir` (a name under steamapps/common) and receives an already-resolved
`game_dir`; resolving a library root to a path is the caller's job.
"""

from __future__ import annotations

from dataclasses import dataclass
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

    def catalog(self, game_dir: Path) -> dict:
        """Selectable content (cars, tracks) read from the installed game files."""

    def fields(self) -> list[Field]:
        """Scalar fields for the edit form, in display order."""

    def validate(self, cfg: dict, game_dir: Path | None) -> list[str]:
        """Human-readable problems with a config; empty means good to launch."""

    def ports(self, cfg: dict) -> list[PortSpec]:
        """Ports this config wants published, for conflict checks and `docker run`."""

    def container_env(self, cfg: dict, game_dir: str) -> dict[str, str]:
        """Environment for the server container. Must include GAME_DIR."""

    def apply_form(self, cfg: dict, form: dict[str, list[str]]) -> dict:
        """Fold a submitted edit form back into a config document."""

    def summary(self, cfg: dict) -> dict[str, str]:
        """Short key/value overview for the instance list."""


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
