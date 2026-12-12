"""Game adapters. Importing this package registers every known adapter."""

from .base import (  # noqa: F401
    Driver,
    Field,
    GameAdapter,
    PortSpec,
    Roster,
    all_adapters,
    get_adapter,
    register,
    resolve_game_dir,
)
from . import acevo  # noqa: F401,E402  (import for the registration side effect)

DEFAULT_GAME = acevo.adapter.key
