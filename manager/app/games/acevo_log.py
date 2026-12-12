"""Who is on an AC EVO server, and their lap times, rebuilt from its console log.

The server has no API for this: its HTTP port answers only a player count. Its
log does name every driver who joins and leaves, and with the gameplay channel at
Debug it reports each completed lap. The lines this reads (build 0.10.1):

    [2026-12-12 07:48:04.132] [server] [info] Car [a1a1a1a1a1a1a1a1-b1b1b1b1b1b1b1b1] #0 for driver Ava Racer [76561198000000001]
    [...] [server] [info] [C:1|G:0] [ServerVehicleSystem][a1a1...-b1b1...] Destroying Car(0) By ConnectionID (<name><TAB><steam id>)
    [...] [server] [info] Start Server <server name>
    [...] [gameplay] [info] loading season Practice
    [...] [gameplay] [info] TimeAttackRemote Practice created
    [...] [gameplay] [info] New lap carId a1a1a1a1a1a1a1a1-b1b1b1b1b1b1b1b1: 02:27.654

All of them were seen on this build (tests/fixtures/logs holds real captures).
Only completed laps get a "New lap" line: an out-lap that started in the pits
logs "Couldn't create lap from opensplits" instead. A season restart (the server
does one when its last driver leaves) logs "TimeAttackRemote Practice created"
again, which ends the session's lap times.

A cut lap still gets its "New lap" line. Only the multi-line Debug block that
follows it tells the two apart:

    [...] [gameplay] [debug] [Leaderboard]: lines {
      car_id {
        a: 11646767826930344353
        b: 12804210592339571121
      }
      car_state {
        last_lap {
          laptime_ms: 163419
          flags: 1
        }
        best_personal_lap {
        }
      }
    }

Its car_id {a, b} is the car id as two decimal halves; last_lap.flags is 2 for a
clean lap and 1 for one a cut invalidated (the server then leaves it out of
best_personal_lap). At gameplay Info there are no such blocks, so laps cannot be
judged and every lap counts.

Players are keyed by Steam ID, not by car: a freeroam respawn gives the same
driver a new car. Its old car goes with "Destroying Car(N) By ID (...)", which is
not a leave; only "By ConnectionID" means the player disconnected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from .base import Driver

# spdlog's prefix: [time] [channel] [level] message. The container runs in UTC.
_HEADER = re.compile(
    r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?)\] \[(\w+)\] \[\w+\] (.*)$")
_JOIN = re.compile(r"^Car \[([0-9a-fA-F-]+)\] #\d+ for driver (.+) \[(\d+)\]\s*$")
_LEAVE = re.compile(r"Destroying Car\(\d+\) By ConnectionID \((.*)[\t ](\d+)\)\s*$")
_LAP = re.compile(r"^New lap carId ([0-9a-fA-F-]+): (?:(\d+):)?(\d+):(\d+)\.(\d+)\s*$")
# A new event or session: lap times from the last one no longer count.
_SESSION = re.compile(r"^(?:loading season .+|\w*Remote .+ created)$")
_LEADERBOARD = "[Leaderboard]:"
# last_lap.flags in a leaderboard block -> is the lap valid. Only values seen on
# 0.10.1 are here; any other leaves the lap unjudged rather than guessed at.
_LAP_VERDICT = {2: True, 1: False}


def _car_key(car_id: str) -> str:
    """Car ids appear with and without the hyphen between their two halves."""
    return car_id.replace("-", "").lower()


def _lap_ms(hours: str | None, minutes: str, seconds: str, fraction: str) -> int:
    millis = int(fraction[:3].ljust(3, "0"))
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + millis


@dataclass
class _Laps:
    count: int = 0                       # every completed lap, valid or not
    last_ms: int | None = None
    last_valid: bool | None = None       # None: not judged (yet, or at Info)
    best_before_last: int | None = None

    @property
    def best_ms(self) -> int | None:
        """The fastest lap not judged invalid. The last lap counts until it is:
        its verdict arrives a few ms after it, and at Info level never."""
        candidates = [self.best_before_last,
                      None if self.last_valid is False else self.last_ms]
        return min((ms for ms in candidates if ms is not None), default=None)

    def add(self, ms: int) -> None:
        self.best_before_last = self.best_ms
        self.count += 1
        self.last_ms, self.last_valid = ms, None

    def judge(self, ms: int, valid: bool) -> None:
        """The server's verdict on the last lap. Every block after a lap repeats
        it, so only the first one for that lap counts."""
        if self.last_valid is None and ms == self.last_ms:
            self.last_valid = valid


class AcEvoRoster:
    """Feed it every line of one server run, in order; ask for drivers anytime.

    Not thread-safe: the roster watcher holds a lock around it.
    """

    def __init__(self) -> None:
        self._reset_run()

    def _reset_run(self) -> None:
        self._drivers: dict[str, Driver] = {}     # steam id -> connected driver
        self._cars: dict[str, str] = {}           # car key -> steam id
        self._laps: dict[str, _Laps] = {}         # steam id -> this session's laps
        self._block: list[str] | None = None      # a leaderboard being collected

    def feed(self, line: str) -> None:
        # The server is a Windows program: its lines end in \r\n.
        line = line.rstrip("\r\n")
        header = _HEADER.match(line)
        if self._block is not None:
            # A leaderboard runs to the blank line its message ends with (one
            # "lines {...}" entry per car), or failing that to the next line.
            if header is None and line.strip():
                self._block.append(line.strip())
                return
            block, self._block = self._block, None
            self._judge(block)
        if header is None:
            return  # wine, entrypoint or other unprefixed output
        stamp, channel, message = header.groups()

        if channel == "server":
            if message.startswith("Start Server "):
                # docker logs keeps earlier runs of the same container; a run
                # that is somehow replayed together with the last one starts over.
                self._reset_run()
            elif join := _JOIN.match(message):
                self._join(_car_key(join.group(1)), join.group(2).strip(),
                           join.group(3), _parse_time(stamp))
            elif leave := _LEAVE.search(message):
                self._drivers.pop(leave.group(2), None)
        elif channel == "gameplay":
            if lap := _LAP.match(message):
                steam_id = self._cars.get(_car_key(lap.group(1)))
                if steam_id is not None:
                    self._laps.setdefault(steam_id, _Laps()).add(
                        _lap_ms(*lap.group(2, 3, 4, 5)))
            elif message.startswith(_LEADERBOARD):
                rest = message[len(_LEADERBOARD):].strip()
                if rest:  # "[Leaderboard]: " alone: no cars
                    self._block = [rest]
            elif _SESSION.match(message):
                self._laps.clear()

    def _judge(self, block: list[str]) -> None:
        """Apply a leaderboard's verdict on each car's last lap."""
        for entry in _leaderboard_entries(block):
            a, b = _int(entry.get("car_id.a")), _int(entry.get("car_id.b"))
            ms = _int(entry.get("car_state.last_lap.laptime_ms"))
            verdict = _LAP_VERDICT.get(_int(entry.get("car_state.last_lap.flags")))
            if None in (a, b, ms, verdict):
                continue
            laps = self._laps.get(self._cars.get(f"{a:016x}{b:016x}"))
            if laps is not None:
                laps.judge(ms, verdict)

    def _join(self, car: str, name: str, steam_id: str,
              joined: datetime | None) -> None:
        self._cars[car] = steam_id
        current = self._drivers.get(steam_id)
        if current is not None:
            # A respawn: same connection, new car. They did not just join.
            self._drivers[steam_id] = replace(current, name=name)
        else:
            self._drivers[steam_id] = Driver(
                player_id=steam_id, name=name, joined=joined,
                profile_url=f"https://steamcommunity.com/profiles/{steam_id}")

    def drivers(self) -> list[Driver]:
        """Connected drivers with this session's lap stats, in join order.

        Lap stats outlive a disconnect, so a driver who drops and rejoins in the
        same session keeps their best lap.
        """
        result = []
        for steam_id, driver in self._drivers.items():
            laps = self._laps.get(steam_id)
            if laps is not None:
                driver = replace(driver, laps=laps.count, last_ms=laps.last_ms,
                                 last_valid=laps.last_valid, best_ms=laps.best_ms)
            result.append(driver)
        return result


def _leaderboard_entries(items: list[str]) -> list[dict[str, str]]:
    """A leaderboard block (protobuf text format, one item per line as the server
    prints it) as one flat dict per top-level "lines {...}" entry, keyed by dotted
    path: "car_id.a", "car_state.last_lap.flags". A repeated field keeps its
    first value."""
    entries: list[dict[str, str]] = []
    path: list[str] = []
    for item in items:
        if item.endswith("{"):
            path.append(item[:-1].strip())
            if path == ["lines"]:
                entries.append({})
        elif item == "}":
            if path:
                path.pop()
        elif ":" in item and path[:1] == ["lines"]:
            key, value = item.split(":", 1)
            entries[-1].setdefault(".".join([*path[1:], key.strip()]), value.strip())
    return entries


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_time(stamp: str) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
