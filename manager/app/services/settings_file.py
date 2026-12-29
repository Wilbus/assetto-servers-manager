"""A server's settings as one file, to set the same server up on another manager.

It holds what a user chose for the server: the game's config document, the name, the
log size limit and the restart schedule. What belongs to the host it runs on is left
out: its id, when it was made, and the Steam library's path.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from ..games import GAMES
from ..instances import (
    DEFAULT_LOG_MAX_MB,
    Instance,
    InstanceError,
    RestartSchedule,
    one_line,
    parse_log_max_mb,
)

FORMAT = "assetto-server-manager"
VERSION = 1                     # raise it when an older manager would misread a file
MAX_BYTES = 4 * 1024 * 1024     # an AC EVO config with every stock car is 64 KB
NAME_MAX = 100


@dataclass
class ServerSettings:
    game: str
    name: str
    config: dict
    log_max_mb: int
    restart_schedule: RestartSchedule


def dump(instance: Instance, cfg: dict) -> str:
    return json.dumps({
        "format": FORMAT,
        "version": VERSION,
        "game": instance.game,
        "name": instance.name,
        "log_max_mb": instance.log_max_mb,
        "restart_schedule": instance.restart_schedule.to_meta(),
        "config": cfg,
    }, indent=2, ensure_ascii=False) + "\n"


def load(data: bytes) -> ServerSettings:
    """The settings in an uploaded file; InstanceError says why there are none.

    Only what would break the manager is refused here. Settings that cannot run on
    this host (a mod it lacks, a port in use) are for the edit page to list.
    """
    if len(data) > MAX_BYTES:
        raise InstanceError("This file is too large to be a settings file.")
    try:
        doc = json.loads(data)
        # Python also reads numbers that are not finite, and half of an escaped
        # character. JSON has no such numbers, and the other could not be saved.
        json.dumps(doc, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, RecursionError):
        raise InstanceError("This is not a settings file: it is not valid "
                            "JSON.") from None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise InstanceError("This is not a settings file. Use one downloaded with "
                            "Export, on a server's settings page.")
    if doc.get("version") != VERSION:
        raise InstanceError("This settings file is from another version of the "
                            "manager. Update both and export it again.")

    game = doc.get("game")
    if not isinstance(game, str) or game not in GAMES:
        raise InstanceError("This settings file is for a game this manager does not "
                            f"know: {game!r}")
    config = doc.get("config")
    if where := _misshapen(GAMES[game].default_config(), config, "config"):
        raise InstanceError(f"This settings file is damaged: {where} is not what it "
                            "should be.")
    try:
        log_max_mb = parse_log_max_mb(doc.get("log_max_mb", DEFAULT_LOG_MAX_MB))
    except ValueError as exc:
        raise InstanceError(str(exc)) from None
    return ServerSettings(
        game=game,
        name=one_line(str(doc.get("name") or ""), NAME_MAX),
        config=config,
        log_max_mb=log_max_mb,
        restart_schedule=RestartSchedule.from_meta(doc.get("restart_schedule")))


def _misshapen(like, value, where: str) -> str | None:
    """The first part of `value` of another kind (an object, a list, text or another
    single value) than the same part of `like`, a config known to be good.

    The pages rely on this much. A config that broke it would take down the server
    list, which shows every server.
    """
    if isinstance(like, dict):
        if not isinstance(value, dict):
            return where
        return next(filter(None, (_misshapen(like[key], part, f"{where}.{key}")
                                  for key, part in value.items() if key in like)), None)
    if isinstance(like, list):
        if not isinstance(value, list):
            return where
        return next(filter(None, (_misshapen(like[0], part, f"{where}[{number}]")
                                  for number, part in enumerate(value))),
                    None) if like else None
    if isinstance(like, str):
        return None if isinstance(value, str) else where
    return where if isinstance(value, dict | list) else None
