"""The games the manager can host, by the key an instance stores.

Everything specific to one game lives in its module here; see base.Game for what
such a module provides.
"""

from __future__ import annotations

from . import acevo
from .base import Game

GAMES: dict[str, Game] = {module.KEY: module for module in (acevo,)}

# What an instance saved before it named its game is.
DEFAULT_GAME = acevo.KEY
