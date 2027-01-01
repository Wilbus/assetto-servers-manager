"""Who is on an AC EVO server, and their lap times, rebuilt from its console log.

The server has no API for this: its HTTP port answers only a player count. Its
log does name every driver who joins and leaves, with the gameplay channel at Debug
it reports each completed lap, and with the messages channel at Debug it names each
driver's car. The lines this reads (build 0.10.1):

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

The car's model is in no plain line, only in the JSON payload of the player update
the server sends its clients, 5 to 20 seconds after the join line (about 3 after a
car change):

    [...] [messages] [debug] clientTcp: submitted command payload {"added":[{"car_id":
      {"a":"11646767826930344353","b":"12804210592339571121"},...,
      "car_name":"Mazda MX-5 ND Cup",...,"net_id_string":"<steam id>"}],"updated":[],
      "removed":[]}

(one line). "updated" entries have the same shape. The car_id halves are the same
as in the leaderboard, so a name belongs to one car: a driver who changes car has
none until the new car's update arrives.

Whether a run logs those payloads at all depends on the flags it was started with,
which the container's entrypoint prints before the server's first line:

    [entrypoint] starting AssettoCorsaEVOServer.exe (WINEDEBUG=-all; extra args: -log_debug=gameplay,messages)

Players are keyed by Steam ID, not by car: a freeroam respawn gives the same
driver a new car. Its old car goes with "Destroying Car(N) By ID (...)", which is
not a leave; only "By ConnectionID" means the player disconnected.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone

# The messages channel's levels that log the payload naming a driver's car.
CAR_LOG_LEVELS = ("debug", "trace")

# What the manager writes into a server's log ahead of a scheduled restart (see
# DockerController.announce and services/schedule.py). It has no log prefix, so
# feed() ignores it -- except inside a leaderboard block, which takes every
# unprefixed line as part of itself, so that is checked for by name.
MANAGER_PREFIX = "[manager] "
# What the entrypoint puts before each line of the HTTP port's proxy, which can land
# in a leaderboard block the same way.
PROXY_PREFIX = "[proxy] "

# spdlog's prefix: [time] [channel] [level] message. The container runs in UTC.
_HEADER = re.compile(
    r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?)\] \[(\w+)\] \[(\w+)\] (.*)$")
# images/acevo-server/entrypoint.sh, just before it starts the server.
_LAUNCH = re.compile(r"^\[entrypoint\] starting .*extra args: (.*)\)\s*$")
_LOG_FLAG = re.compile(r"^-log_(\w+)=(\S+)$")
_JOIN = re.compile(r"^Car \[([0-9a-fA-F-]+)\] #\d+ for driver (.+) \[(\d+)\]\s*$")
_LEAVE = re.compile(r"Destroying Car\(\d+\) By ConnectionID \((.*)[\t ](\d+)\)\s*$")
_LAP = re.compile(r"^New lap carId ([0-9a-fA-F-]+): (?:(\d+):)?(\d+):(\d+)\.(\d+)\s*$")
# A new event or session: lap times from the last one no longer count.
_SESSION = re.compile(r"^(?:loading season .+|\w*Remote .+ created)$")
_LEADERBOARD = "[Leaderboard]:"
# last_lap.flags in a leaderboard block -> is the lap valid. Only values seen on
# 0.10.1 are here; any other leaves the lap unjudged rather than guessed at.
_LAP_VERDICT = {2: True, 1: False}


CarKey = tuple[int, int] | str


@dataclass(frozen=True)
class Driver:
    """One connected player, as the Players list shows them. Lap fields are None
    when the game mode has no laps or none has been completed yet, and `car` is
    None until the log names it."""

    steam_id: str               # a SteamID64
    name: str
    joined: datetime | None     # when they connected, timezone-aware
    laps: int = 0
    last_ms: int | None = None
    last_valid: bool | None = None  # False: the last lap was invalid (a cut)
    best_ms: int | None = None      # fastest lap not known to be invalid
    car: str | None = None          # display name of the car they are in


def _car_key(car_id: str) -> CarKey:
    """A car id as its two 64-bit halves, as the leaderboard and the player update
    give it. Log lines print the halves in hex, with or without a hyphen between
    them; comparing numbers does not depend on how they are padded."""
    halves = car_id.split("-")
    if len(halves) == 1 and len(car_id) == 32:
        halves = [car_id[:16], car_id[16:]]
    if len(halves) == 2 and all(halves):
        return int(halves[0], 16), int(halves[1], 16)
    return car_id.lower()  # matches nothing else, but still names one car


def _messages_level(args: str) -> str:
    """The messages channel's level in the server's launch arguments."""
    level = "default"
    for arg in args.split():
        if (flag := _LOG_FLAG.match(arg)) and "messages" in flag.group(2).split(","):
            # log_flags names a channel once. Were it named twice, the last is
            # assumed to win, as it does for a repeated flag.
            level = flag.group(1)
    return level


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
        # Kept across _reset_run: the entrypoint prints the flags before the
        # server logs "Start Server".
        self._reports_cars: bool | None = None
        self._reset_run()

    def _reset_run(self) -> None:
        self._drivers: dict[str, Driver] = {}     # steam id -> connected driver
        self._cars: dict[CarKey, str] = {}        # car key -> steam id
        self._current: dict[str, CarKey] = {}     # steam id -> car it is in
        self._models: dict[str, tuple[CarKey, str]] = {}  # steam id -> car, name
        self._laps: dict[str, _Laps] = {}         # steam id -> this session's laps
        self._block: list[str] | None = None      # a leaderboard being collected

    def feed(self, line: str) -> None:
        # The server is a Windows program: its lines end in \r\n.
        line = line.rstrip("\r\n")
        header = _HEADER.match(line)
        if self._block is not None:
            # A leaderboard runs to the blank line its message ends with (one
            # "lines {...}" entry per car), or failing that to the next line.
            if line.startswith((MANAGER_PREFIX, PROXY_PREFIX)):
                return  # not the server's, so not part of the block
            if header is None and line.strip():
                self._block.append(line.strip())
                return
            block, self._block = self._block, None
            self._judge(block)
        if header is None:
            if launch := _LAUNCH.match(line):
                self._reports_cars = _messages_level(launch.group(1)) in CAR_LOG_LEVELS
            return  # wine, entrypoint or other unprefixed output
        stamp, channel, level, message = header.groups()

        if channel == "server":
            if message.startswith("Start Server "):
                # docker logs keeps earlier runs of the same container; a run
                # that is somehow replayed together with the last one starts over.
                self._reset_run()
            elif join := _JOIN.match(message):
                self._join(_car_key(join.group(1)), join.group(2).strip(),
                           join.group(3), _parse_time(stamp))
            elif leave := _LEAVE.search(message):
                steam_id = leave.group(2)
                self._drivers.pop(steam_id, None)
                self._current.pop(steam_id, None)
                self._models.pop(steam_id, None)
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
        elif channel == "messages":
            if self._reports_cars is None and level in CAR_LOG_LEVELS:
                self._reports_cars = True  # the entrypoint's line rotated away
            if '"net_id_string"' in message:
                self._name_cars(message)

    def _name_cars(self, message: str) -> None:
        """Read the car names out of a player update's JSON payload."""
        try:
            update = json.loads(message[message.index("{"):])
            players = [*update.get("added", []), *update.get("updated", [])]
        except (ValueError, TypeError, AttributeError):
            return  # cut short, or some other message
        for player in players:
            try:
                steam_id, name = player["net_id_string"], player["car_name"]
                key = (int(player["car_id"]["a"]), int(player["car_id"]["b"]))
            except (KeyError, ValueError, TypeError):
                continue
            if isinstance(steam_id, str) and steam_id and isinstance(name, str) and name:
                self._models[steam_id] = (key, name)

    def _judge(self, block: list[str]) -> None:
        """Apply a leaderboard's verdict on each car's last lap."""
        for entry in _leaderboard_entries(block):
            a, b = _int(entry.get("car_id.a")), _int(entry.get("car_id.b"))
            ms = _int(entry.get("car_state.last_lap.laptime_ms"))
            verdict = _LAP_VERDICT.get(_int(entry.get("car_state.last_lap.flags")))
            if None in (a, b, ms, verdict):
                continue
            laps = self._laps.get(self._cars.get((a, b)))
            if laps is not None:
                laps.judge(ms, verdict)

    def _join(self, car: CarKey, name: str, steam_id: str,
              joined: datetime | None) -> None:
        self._cars[car] = steam_id
        self._current[steam_id] = car
        current = self._drivers.get(steam_id)
        if current is not None:
            # A respawn: same connection, new car. They did not just join.
            self._drivers[steam_id] = replace(current, name=name)
        else:
            self._drivers[steam_id] = Driver(steam_id=steam_id, name=name,
                                             joined=joined)

    def reports_cars(self) -> bool | None:
        """Whether this run logs its drivers' cars: from the flags it was started
        with, or failing those, from a messages line at Debug or Trace."""
        return self._reports_cars

    def drivers(self) -> list[Driver]:
        """Connected drivers with their car and this session's lap stats, in join
        order.

        Lap stats outlive a disconnect, so a driver who drops and rejoins in the
        same session keeps their best lap.
        """
        result = []
        for steam_id, driver in self._drivers.items():
            car, name = self._models.get(steam_id, (None, None))
            if car is not None and car == self._current.get(steam_id):
                driver = replace(driver, car=name)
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
