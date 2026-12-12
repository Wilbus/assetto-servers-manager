#!/usr/bin/env python3
"""Drop the messages channel's routine traffic from an AC EVO server's output.

The container's entrypoint pipes the server through this before Docker stores the
log, unless the server's config keeps everything (Debug.KeepAllMessages, see
acevo_args.filters_messages):

    python3 acevo_log_filter.py < server-output > container-log

At Debug, the messages channel is nearly all of a busy server's log. Measured on
build 0.10.1 with one to three drivers in freeroam:

* every connected client gets a clock update four times a second, logged as an
  info line and a debug payload: about 5 MB an hour per driver on disk;
* car state is relayed between clients and logged once per recipient, so it grows
  with the number of pairs of drivers;
* each player update is logged once per recipient too, as identical copies one
  after another, each after its own "submitted command PlatformNetPlayerUpdate"
  line; and a driver who joins is sent everyone already on, in one line.

The manager's Players list needs only what those player updates' payloads (the
ones carrying "net_id_string") say about each driver's car, and only when it is
news. So this keeps a player update only when it names a car it has not let
through for that driver since they joined, and keeps every messages line at
warning or above. The rest of the channel's trace, debug and info lines go.
Every other channel, and any output without the log prefix, passes through
untouched.

"Since they joined" follows the same lines the Players list does: a driver who
leaves is forgotten, so a rejoin is news again, and so is everyone after the
server logs "Start Server". Being forgotten too often only keeps more lines.

Lines are handled as bytes and written as soon as they arrive, so the log stays
live and odd encodings pass through unchanged. Standard library only: it runs in
the server image, where nothing else is installed.
"""

from __future__ import annotations

import json
import re
import sys
from typing import BinaryIO

_ROUTINE = re.compile(
    rb"^\[[0-9 :.-]+\] \[messages\] \[(?:trace|debug|info)\] (.*?)\r?\n?$", re.S)
_PLAYER_UPDATE = b'"net_id_string"'
# The server channel's leave and new-run lines (see the manager's acevo_log.py),
# matched loosely: forgetting a driver who did not really leave is harmless.
_LEAVE = re.compile(rb"By ConnectionID \(.*[\t ](\d+)\)\s*$")
_RUN_START = b"] Start Server "


class LogFilter:
    """Decides line by line, remembering each connected driver's car."""

    def __init__(self) -> None:
        self._cars: dict[object, object] = {}  # steam id -> car last let through

    def keeps(self, line: bytes) -> bool:
        routine = _ROUTINE.match(line)
        if routine is None:
            if b"] [server] [" in line:
                self._follow(line)
            return True  # another channel, a warning or worse, or unprefixed
        message = routine.group(1)
        return _PLAYER_UPDATE in message and self._is_news(message)

    def _follow(self, line: bytes) -> None:
        if _RUN_START in line:
            self._cars.clear()
        elif leave := _LEAVE.search(line):
            self._cars.pop(leave.group(1).decode(), None)

    def _is_news(self, message: bytes) -> bool:
        try:
            update = json.loads(message[message.index(b"{"):])
            news = False
            for player in [*update.get("added", []), *update.get("updated", [])]:
                car_id = player["car_id"]
                car = (car_id["a"], car_id["b"], player["car_name"])
                steam_id = player["net_id_string"]
                if self._cars.get(steam_id) != car:
                    self._cars[steam_id] = car
                    news = True
            return news
        except (ValueError, TypeError, KeyError, AttributeError):
            return True  # not understood: keep it, and let the reader decide


def filter_log(src: BinaryIO, dst: BinaryIO, log_filter: LogFilter | None = None) -> None:
    """Copy src to dst, a line at a time as it comes, keeping what LogFilter keeps."""
    log_filter = log_filter or LogFilter()
    for line in src:
        if log_filter.keeps(line):
            dst.write(line)
            dst.flush()


if __name__ == "__main__":
    filter_log(sys.stdin.buffer, sys.stdout.buffer)
