#!/usr/bin/env python3
"""Generate the AssettoCorsaEVOServer.exe command-line blobs from server_launcher.json.

The launcher GUI does not pass its own config file to the dedicated server. It
translates server_launcher.json into two JSON documents in the server's native
schema, deflates each one, prefixes the uncompressed length, base64-encodes the
result and hands them over as command-line arguments:

    AssettoCorsaEVOServer.exe -serverconfig <blob> -seasondefinition <blob>

Blob layout:

    base64( uint32_be(len(json)) + zlib_stream(json) )

The JSON itself is UTF-8, 2-space indented, CRLF line endings.

Usage:
    ./gen_launch_args.py                     # print the two -flag <blob> args
    ./gen_launch_args.py --dump-json out/    # write the decoded JSON for inspection
    ./gen_launch_args.py --verify .mount     # compare against the blobs already there

No third-party dependencies.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent

DEFAULT_LAUNCHER_JSON = HERE / "server_launcher.json"

# The launcher stamps a fixed calendar date into every time_of_day block; only the
# hour/minute/multiplier come from the session settings.
SESSION_DATE = {"year": 2024, "month": 8, "day": 15}

# server_launcher.json key -> game_config key prefix.
#
# Note "qualify", not "qualifying": the launcher calls the block QualifyingSession
# but the server's protobuf field prefix is qualify_. Getting this wrong makes the
# server reject the whole season definition with
#   BuildSeasonDefinitionRequest can't be pasted (qualifying_max_wait_to_box:
#   Cannot find field.)
# and then crash. Prefixes verified against the literals in
# AssettoCorsaEVOServer.exe.
SESSION_PREFIX = {
    "PracticeSession": "practice",
    "QualifyingSession": "qualify",
    "WarmupSession": "warmup",
    "RaceSession": "race",
    "FreeroamSession": "freeroam",
}

# Only the race session carries a duration *type*; the other three are always
# time-based and have no such field.
DURATION_TIME = "GameModeSelectionDuration_TIME"
DURATION_LAPS = "GameModeSelectionDuration_LAPS"

# Which sessions a given game type emits.
#
# The game type strings are not guesses: AssettoCorsaEVOServer.exe carries the
# GameModeType_* enum as literals, and only PRACTICE, RACE_WEEKEND and FREEROAM
# have a matching shipped event list (events_practice.json, events_race_weekend.json,
# events_freeroam.json). The other members of that enum (HOTLAP, DRIFT, RALLY, ...)
# are single-player modes with no dedicated-server event list, so the launcher never
# offers them.
#
# Only PRACTICE is confirmed byte-for-byte against a launcher-produced blob; see
# --verify and tests/test_acevo_args.py. RACE_WEEKEND's session set is inferred
# from the four Sessions.* blocks the launcher maintains.
GAME_TYPE_SESSIONS = {
    "GameModeType_PRACTICE": ["PracticeSession"],
    "GameModeType_RACE_WEEKEND": [
        "PracticeSession",
        "QualifyingSession",
        "WarmupSession",
        "RaceSession",
    ],
    "GameModeType_FREEROAM": ["FreeroamSession"],
}

FREEROAM_EVENTS_FILE = "events_freeroam.json"


# --------------------------------------------------------------------------- #
# server_launcher.json -> native server schema
# --------------------------------------------------------------------------- #


def build_server_config(launcher: dict) -> dict:
    """Server tab + the selected car list -> the -serverconfig document."""
    server = launcher["Server"]
    cars = launcher["Event"]["Cars"]

    allowed = [
        {
            # ballast is an integer field on the server side, restrictor a float
            "car_name": car["name"],
            "ballast": int(car.get("ballast", 0)),
            "restrictor": float(car.get("restrictor", 0.0)),
        }
        for car in cars
        if car.get("is_selected", car.get("IsSelected", False))
    ]

    # One launcher port field feeds both the listener and the internal port.
    tcp = server["TcpPort"]
    udp = server["UdpPort"]

    return {
        "server_tcp_listener_port": tcp,
        "server_udp_listener_port": udp,
        "server_tcp_internal_port": tcp,
        "server_udp_internal_port": udp,
        "server_http_port": server["HttpPort"],
        "server_name": server["ServerName"],
        "max_players": server["MaxPlayers"],
        "cycle": server["IsCycleEnabled"],
        "allowed_cars_list_full": allowed,
        "driver_password": server["DriverPassword"],
        "spectator_password": server["SpectatorPassword"],
        "admin_password": server["AdminPassword"],
        "type": server["SelectedServerTypeValue"],
        "tuning_type": server["SelectedTuningTypeValue"],
        "entry_list_path": server["EntryListPath"],
        "results_path": server["ResultsPath"],
    }
    # MaxPlayersLimit, EntryListUrl and ResultsPostUrl are launcher-only fields
    # and are intentionally dropped.


def build_time_of_day(session: dict) -> dict:
    return {
        **SESSION_DATE,
        "hour": session["Hour"],
        "minute": session["Minute"],
        "second": 0,
        "time_multiplier": session["TimeMultiplier"],
    }


def spawn_index(launcher: dict, game_dir: str | Path | None) -> int:
    """Position of the chosen freeroam spawn in the track's spawn list.

    The launcher saves a spawn *name* but sends `Max(0, AvailableSpawns.IndexOf(...))`,
    so the list has to come from the game files. Like the launcher, fall back to the
    first spawn when the name cannot be resolved.
    """
    name = launcher["Sessions"]["FreeroamSession"].get("SelectedSpawnValue")
    track = launcher["Event"]["SelectedTrackValue"].split("|")
    if not name:
        return 0
    try:
        if game_dir is None:
            raise ValueError("no game directory given")
        doc = json.loads((Path(game_dir) / FREEROAM_EVENTS_FILE)
                         .read_text(encoding="utf-8-sig"))
        for event in doc["events"]:
            if [str(event[k]) for k in
                    ("track", "layout", "event_name", "track_length")] == track:
                return [s["name"] for s in event["spawns"]].index(name)
        raise ValueError("track not in event list")
    except (OSError, ValueError, KeyError) as exc:
        print(f"warning: cannot resolve spawn {name!r} ({exc}), "
              "using the first one", file=sys.stderr)
        return 0


def build_freeroam_config(session: dict, spawn: int) -> dict:
    """Sessions.FreeroamSession -> game_config.

    Freeroam shares only time_of_day with the other sessions: SimpleGameConfig
    declares no freeroam_duration, _max_wait_to_box or _overtime_*, and emitting
    them would be fatal.
    """
    return {
        "freeroam_time_of_day": build_time_of_day(session),
        "freeroam_traffic_mode": session["SelectedTrafficModeValue"],
        "freeroam_traffic_quantity": session["SelectedTrafficQuantityValue"],
        "freeroam_enable_traffic_collisions": session["EnableTrafficCollisions"],
        "freeroam_spawn_park": spawn,
    }


def build_game_config(prefix: str, session: dict) -> dict:
    """One racing Sessions.* block -> its prefixed keys in game_config."""
    cfg = {}

    if prefix == "race":
        # There is no race_laps field. A lap-limited race is expressed as
        # race_duration carrying the lap count plus race_duration_type = LAPS.
        timed = session.get("forceTimeDuration", True)
        cfg["race_duration"] = session["Length"] if timed else session["Duration"]
        cfg["race_duration_type"] = DURATION_TIME if timed else DURATION_LAPS
    else:
        cfg[f"{prefix}_duration"] = session["Length"]

    cfg[f"{prefix}_time_of_day"] = build_time_of_day(session)
    cfg[f"{prefix}_overtime_waiting_next_session"] = session["OvertimeWaitingNextSession"]
    cfg[f"{prefix}_max_wait_to_box"] = session["MaxWaitToBox"]
    return cfg


def build_season_definition(launcher: dict,
                            game_dir: str | Path | None = None) -> dict:
    """Event tab + Sessions tab -> the -seasondefinition document.

    `game_dir` is the installed server, needed only to resolve a freeroam spawn.
    """
    event = launcher["Event"]
    sessions = launcher["Sessions"]
    game_type = event["SelectedSessionTypeValue"]

    # SelectedTrackValue packs four fields into one pipe-delimited string.
    track, layout, event_name, track_length = event["SelectedTrackValue"].split("|")

    wanted = GAME_TYPE_SESSIONS.get(game_type)
    if wanted is None:
        # Unknown mode: fall back to whatever the launcher marked visible.
        print(
            f"warning: unknown game type {game_type!r}, "
            "emitting every session flagged IsVisible",
            file=sys.stderr,
        )
        wanted = [k for k in SESSION_PREFIX if sessions.get(k, {}).get("IsVisible")]

    game_config: dict = {}
    for key in wanted:
        session = sessions.get(key)
        if session is None:
            print(f"warning: no {key} in server_launcher.json, skipping", file=sys.stderr)
            continue
        if key == "FreeroamSession":
            game_config.update(build_freeroam_config(
                session, spawn_index(launcher, game_dir)))
        else:
            game_config.update(build_game_config(SESSION_PREFIX[key], session))

    return {
        "game_type": game_type,
        "event": {
            "track": track,
            "layout": layout,
            "event_name": event_name,
            "track_length": track_length,
        },
        "export_json": False,
        "game_config": game_config,
        "weather_type": event["SelectedWeatherTypeValue"],
        "weather_behaviour": event["SelectedWeatherBehaviorValue"],
        "initial_grip": event["SelectedInitialGripValue"],
    }


# --------------------------------------------------------------------------- #
# JSON -> blob
# --------------------------------------------------------------------------- #


def to_json_bytes(doc: dict) -> bytes:
    """Serialize the way the launcher does: 2-space indent, CRLF, UTF-8."""
    text = json.dumps(doc, indent=2, ensure_ascii=False)
    return text.replace("\n", "\r\n").encode("utf-8")


def encode_blob(doc: dict, level: int = 9) -> str:
    raw = to_json_bytes(doc)
    # Length prefix is the *uncompressed* size, big-endian.
    return base64.b64encode(
        len(raw).to_bytes(4, "big") + zlib.compress(raw, level)
    ).decode("ascii")


def decode_blob(blob: str) -> bytes:
    """Inverse of encode_blob, for --verify."""
    raw = base64.b64decode(blob)
    expected = int.from_bytes(raw[:4], "big")
    out = zlib.decompress(raw[4:])
    if len(out) != expected:
        raise ValueError(f"length prefix says {expected}, inflated {len(out)}")
    return out


# --------------------------------------------------------------------------- #
# public API (used by the manager and by the server container entrypoint)
# --------------------------------------------------------------------------- #


def load_launcher(path: str | Path) -> dict:
    """Read a server_launcher.json, tolerating the UTF-8 BOM the launcher writes."""
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def build_documents(launcher: dict,
                    game_dir: str | Path | None = None) -> dict[str, dict]:
    """Both native-schema documents, keyed by their command-line flag name."""
    return {
        "serverconfig": build_server_config(launcher),
        "seasondefinition": build_season_definition(launcher, game_dir),
    }


# Crash diagnostics, set per server under "Debug" in server_launcher.json. The
# manager adds that block; the stock launcher has none. WINEDEBUG is picked from
# this table and never copied from the file, so typed text cannot reach the
# server's environment.
WINE_DEBUG = {
    "off": "-all",
    "errors": "err+all,fixme-all",
    "exceptions": "+timestamp,err+all,fixme-all,+seh",
}


def debug_settings(launcher: dict) -> dict:
    """The "Debug" block, or {} when it is missing or not a block at all."""
    debug = launcher.get("Debug")
    return debug if isinstance(debug, dict) else {}


def wine_debug(launcher: dict) -> str:
    """The WINEDEBUG value to start the server with."""
    choice = debug_settings(launcher).get("WineDebug")
    return WINE_DEBUG.get(choice, WINE_DEBUG["off"])


# The server's log channels ("loggers"), as named in AssettoCorsaEVOServer.exe.
# Each can be given its own level. All of these are accepted on the command line
# (tested on 0.10.1); the client-side ones (rendering, audio, input, editor) are
# simply silent on a dedicated server.
LOG_CHANNELS = [
    "gameplay", "server", "network", "traffic", "messages", "backend", "others",
    "platformCore", "platformClient", "physics", "replay", "dataUtils", "crash",
    "plastic", "rendering", "audio", "input", "editor",
]
# Levels, most verbose first. The server takes one flag per level naming every
# channel at it, comma-separated: -log_debug=server,network -log_trace=gameplay.
# Repeating a flag does not add channels: the last one wins. "default" passes
# nothing, leaving the channel at the server's own level (Info).
LOG_LEVELS = ["default", "trace", "debug", "info", "warning", "error", "critical",
              "off"]
# Gameplay and messages are at Debug unless set otherwise, for the manager's Players
# list: lap verdicts are gameplay Debug lines, and a driver's car is named only in a
# messages Debug payload.
LOG_DEFAULTS = {"gameplay": "debug", "messages": "debug"}

# Which LOG_DEFAULTS a config's levels were saved under, kept beside them in "Debug".
# The edit form has always saved every channel's level, the default included, so
# a stored "default" from before a channel's default changed was never a choice:
# it reads as unset, and so picks up the new default. A config with no version
# is version 1.
LOG_LEVELS_VERSION_KEY = "LogLevelsVersion"
LOG_LEVELS_VERSION = 2
DEFAULT_CHANGED_IN = {"messages": 2}  # channel -> version its default last changed


def log_level_key(channel: str) -> str:
    """Where a channel's level is kept under "Debug": GameplayLog, ServerLog..."""
    return f"{channel[0].upper()}{channel[1:]}Log"


def default_level(channel: str) -> str:
    """A channel's level when the config does not set one."""
    return LOG_DEFAULTS.get(channel, "default")


def _log_levels_version(debug: dict) -> int:
    version = debug.get(LOG_LEVELS_VERSION_KEY)
    return version if type(version) is int else 1


def _is_stale_default(debug: dict, channel: str, version: int) -> bool:
    """A "default" saved before this channel's default changed."""
    return (debug.get(log_level_key(channel)) == "default"
            and version < DEFAULT_CHANGED_IN.get(channel, 0))


def log_levels(launcher: dict) -> dict[str, str]:
    """Every channel's level. Like WINEDEBUG, levels come from LOG_LEVELS and are
    never copied from the file's text: an unknown value means the default."""
    debug = debug_settings(launcher)
    version = _log_levels_version(debug)
    levels = {}
    for channel in LOG_CHANNELS:
        level = debug.get(log_level_key(channel))
        if level not in LOG_LEVELS or _is_stale_default(debug, channel, version):
            level = default_level(channel)
        levels[channel] = level
    return levels


def upgrade_log_levels(launcher: dict) -> None:
    """Restate the saved levels in this version's terms and stamp it, without
    changing the level any channel runs at. The edit form calls it on every save."""
    if not isinstance(launcher.get("Debug"), dict):
        launcher["Debug"] = {}
    debug = launcher["Debug"]
    version = _log_levels_version(debug)
    for channel in LOG_CHANNELS:
        if _is_stale_default(debug, channel, version):
            del debug[log_level_key(channel)]
    debug[LOG_LEVELS_VERSION_KEY] = LOG_LEVELS_VERSION


def filters_messages(launcher: dict) -> bool:
    """Whether the entrypoint pipes the server through acevo_log_filter.py, which
    drops the messages channel's routine traffic before Docker stores the log.
    Debug.KeepAllMessages keeps all of it."""
    return not debug_settings(launcher).get("KeepAllMessages")


def log_flags(launcher: dict) -> list[str]:
    """The -log_<level>=<channels> arguments, one per level in use."""
    by_level: dict[str, list[str]] = {}
    for channel, level in log_levels(launcher).items():
        if level != "default":
            by_level.setdefault(level, []).append(channel)
    return [f"-log_{level}={','.join(by_level[level])}"
            for level in LOG_LEVELS if level in by_level]


def build_launch_args(launcher: dict, level: int = 9,
                      game_dir: str | Path | None = None) -> list[str]:
    """The argv tail for AssettoCorsaEVOServer.exe: [-serverconfig, blob, ...]."""
    args: list[str] = []
    for name, doc in build_documents(launcher, game_dir).items():
        args += [f"-{name}", encode_blob(doc, level)]
    if debug_settings(launcher).get("CrashDumps"):
        args.append("-veh_crashdumps")  # the server's own "dump every exception"
    args += log_flags(launcher)
    return args


# --------------------------------------------------------------------------- #
# verification against an existing command line
# --------------------------------------------------------------------------- #

BLOB_RE = re.compile(r"-serverconfig\s+(\S+)\s+-seasondefinition\s+(\S+)")


def verify(path: Path, generated: dict[str, dict]) -> int:
    """Compare the blobs in a file containing a server command line against fresh ones."""
    match = BLOB_RE.search(path.read_text())
    if not match:
        print(f"{path}: no -serverconfig/-seasondefinition args found", file=sys.stderr)
        return 1

    rc = 0
    for (name, doc), blob in zip(generated.items(), match.groups()):
        try:
            existing = decode_blob(blob)
        except Exception as exc:  # noqa: BLE001 - report and keep going
            print(f"{name}: could not decode existing blob: {exc}")
            rc = 1
            continue
        if existing == to_json_bytes(doc):
            print(f"{name}: identical")
        else:
            print(f"{name}: DIFFERS (existing {len(existing)}B, generated "
                  f"{len(to_json_bytes(doc))}B)")
            rc = 1
    return rc


# --------------------------------------------------------------------------- #


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-c", "--config", type=Path, default=DEFAULT_LAUNCHER_JSON,
                    help="path to server_launcher.json (default: alongside this script)")
    ap.add_argument("--game-dir", type=Path, metavar="DIR",
                    help="installed dedicated server, to resolve freeroam spawns")
    ap.add_argument("--dump-json", type=Path, metavar="DIR",
                    help="also write the decoded serverconfig/seasondefinition JSON to DIR")
    ap.add_argument("--verify", type=Path, metavar="FILE",
                    help="decode the blobs in FILE and diff them against the generated ones")
    ap.add_argument("--level", type=int, default=9, choices=range(0, 10),
                    help="zlib compression level (default 9; keeps the command line short)")
    ap.add_argument("--argv", action="store_true",
                    help="print one argument per line, for `mapfile` in the container entrypoint")
    ap.add_argument("--wine-debug", action="store_true",
                    help="print the WINEDEBUG value the config asks for")
    ap.add_argument("--filters-messages", action="store_true",
                    help="print yes if the server's output goes through "
                         "acevo_log_filter.py, no if it is logged in full")
    ap.add_argument("--http-port", action="store_true",
                    help="print the port the server's own HTTP listener uses")
    args = ap.parse_args()

    launcher = load_launcher(args.config)

    if args.wine_debug:
        print(wine_debug(launcher))
        return 0

    if args.filters_messages:
        print("yes" if filters_messages(launcher) else "no")
        return 0

    if args.http_port:
        print(int(launcher["Server"]["HttpPort"]))
        return 0

    docs = build_documents(launcher, args.game_dir)

    if args.dump_json:
        args.dump_json.mkdir(parents=True, exist_ok=True)
        for name, doc in docs.items():
            out = args.dump_json / f"{name}.json"
            out.write_bytes(to_json_bytes(doc))
            print(f"wrote {out}", file=sys.stderr)

    if args.verify:
        return verify(args.verify, docs)

    argv = build_launch_args(launcher, args.level, args.game_dir)

    if args.argv:
        # Blobs are base64, so they never contain a newline; one per line is safe.
        print("\n".join(argv))
        return 0

    cli = " ".join(argv)

    # Windows caps a command line at 32767 characters.
    if len(cli) > 30000:
        print(f"warning: arguments are {len(cli)} chars, close to the Windows "
              "command-line limit", file=sys.stderr)

    print(cli)
    return 0


if __name__ == "__main__":
    sys.exit(main())
