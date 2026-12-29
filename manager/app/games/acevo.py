"""The Assetto Corsa EVO dedicated server: its config, edit form, content, ports
and player count.

The config document is the launcher's own `server_launcher.json`, kept in its
native shape so the stock ServerLauncher.exe can still open an instance directory.
Turning it into a command line is `acevo_args`, which is byte-for-byte verified
against launcher-produced output (tests/test_acevo_args.py).
"""

from __future__ import annotations

import http.client
import json
import shutil
import urllib.request
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

import acevo_args

from ..config import Settings
from ..mods import ModError, iter_packages
from ..util.dotpath import get_path, set_path
from ..util.fs import link_or_copy
from . import kspkg
from .acevo_log import CAR_LOG_LEVELS
from .base import ContainerSpec, Field, PortSpec

HERE = Path(__file__).resolve().parent
SEED = HERE / "default_server_launcher.json"

KEY = "acevo"
DISPLAY_NAME = "Assetto Corsa EVO"
APP_ID = 4564210                    # the dedicated server's Steam app
INSTALL_DIR = "Assetto Corsa EVO Dedicated Server"   # under steamapps/common
EXECUTABLE = "AssettoCorsaEVOServer.exe"
CONFIG_FILENAME = "server_launcher.json"
INSTANCE_DIRS = ("results", "logs", "mods")
IMAGE_SETTING = "SERVER_IMAGE"
EDIT_TEMPLATE = "edit_acevo.html"
HAS_ROSTER = True
NEEDS_INSTALL = True
LOG_HINT = ("With the default settings, three drivers logged about 0.4 MB an hour. "
            "Keeping the full messages log needs far more (about 22 MB an hour for "
            "three drivers), and so does Trace.")

# Where an instance's materialised mods appear inside its container. The
# entrypoint links this into the wine prefix; both sides must agree on it.
MODS_BIND = "/mods"

# The base image puts the game's user in the sudo group, with its own name as the
# password. This is its switch for leaving the user out.
NO_SUDO = "USER_SUDO=no"

FREEROAM = "GameModeType_FREEROAM"


# Enum values lifted from the literals in AssettoCorsaEVOServer.exe, not invented.
SERVER_TYPES = [
    ("MultiplayerServerListSessionType_RANKED", "Ranked"),
    ("MultiplayerServerListSessionType_UNRANKED", "Unranked"),
    ("MultiplayerServerListSessionType_BOTH", "Both"),
]
TUNING_TYPES = [
    ("TuningAllowed", "Tuning allowed"),
    ("TuningDenied", "Tuning denied"),
]
# Only these game types have a shipped event list, so only these are
# offerable for a dedicated server. See GAME_TYPE_SESSIONS in acevo_args.
GAME_TYPES = [
    ("GameModeType_PRACTICE", "Practice"),
    ("GameModeType_RACE_WEEKEND", "Race weekend"),
    (FREEROAM, "Freeroam"),
]
TRAFFIC_MODES = [
    ("FreeRoamTrafficMode_Standard", "Standard"),
    ("FreeRoamTrafficMode_Realistic", "Realistic"),
]
TRAFFIC_QUANTITIES = [
    ("FreeRoamTrafficQuantity_Off", "Off"),
    ("FreeRoamTrafficQuantity_Low", "Low"),
    ("FreeRoamTrafficQuantity_Medium", "Medium"),
    ("FreeRoamTrafficQuantity_High", "High"),
]
WEATHER_TYPES = [
    ("GameModeSelectionWeatherType_CLEAR", "Clear"),
    ("GameModeSelectionWeatherType_SCATTERED_CLOUDS", "Scattered clouds"),
    ("GameModeSelectionWeatherType_BROKEN_CLOUDS", "Broken clouds"),
    ("GameModeSelectionWeatherType_OVERCAST", "Overcast"),
    ("GameModeSelectionWeatherType_DAMP", "Damp"),
    ("GameModeSelectionWeatherType_DRIZZLE", "Drizzle"),
    ("GameModeSelectionWeatherType_RAIN", "Rain"),
    ("GameModeSelectionWeatherType_HEAVY_RAIN", "Heavy rain"),
]
WEATHER_BEHAVIOURS = [
    ("GameModeSelectionWeatherBehaviour_STATIC", "Static"),
    ("GameModeSelectionWeatherBehaviour_DYNAMIC", "Dynamic"),
]
INITIAL_GRIP = [
    ("InitialGrip_GREEN", "Green"),
    ("InitialGrip_FAST", "Fast"),
    ("InitialGrip_OPTIMUM", "Optimum"),
]

# Keys of acevo_args.WINE_DEBUG, which says what each one turns on.
WINE_DEBUG_OPTIONS = [
    ("off", "Off"),
    ("errors", "Errors"),
    ("exceptions", "Errors and exceptions (very noisy)"),
]

# The same options for every channel in acevo_args.LOG_CHANNELS.
LOG_LEVEL_OPTIONS = [(level, "Server default" if level == "default" else level.title())
                     for level in acevo_args.LOG_LEVELS]
LOG_CHANNEL_HELP = {
    "gameplay": "Sessions and laps. Debug lets the Players list mark invalid laps.",
    "server": "Connections, joins and leaves.",
    "network": "The server's link to the game's online backend.",
    "traffic": "Freeroam AI traffic.",
    "messages": "Game messages between clients and the server. Debug lets the "
                "Players list show each driver's car.",
    **dict.fromkeys(("rendering", "audio", "input", "editor"),
                    "Client-side; silent on a dedicated server."),
}

# A channel's recommended levels, and what the edit page says about any other.
LOG_CHANNEL_WARNINGS = {
    "messages": (CAR_LOG_LEVELS, "Must be Debug (or Trace) for the Players list to "
                                 "show each driver's car."),
}

# The edit form's log-level fields, by the channel each one sets.
LOG_FIELDS = {f"Debug.{acevo_args.log_level_key(channel)}": channel
              for channel in acevo_args.LOG_CHANNELS}

# Which events file backs which game type.
EVENTS_FILE = {
    "GameModeType_PRACTICE": "events_practice.json",
    "GameModeType_RACE_WEEKEND": "events_race_weekend.json",
    FREEROAM: acevo_args.FREEROAM_EVENTS_FILE,
}

# The racing sessions. FreeroamSession has nothing in common with these and is
# edited through the "Freeroam" section of FIELDS instead.
SESSION_KEYS = ["PracticeSession", "QualifyingSession", "WarmupSession", "RaceSession"]
# (lowest, highest) for the numbers in the sessions table that have limits.
SESSION_LIMITS = {"Hour": (0, 23), "Minute": (0, 59), "TimeMultiplier": (0, None)}

# Scalar fields for the edit form, in display order.
FIELDS: list[Field] = [
    Field("Server.ServerName", "Server name", "text", "Server"),
    Field("Server.MaxPlayers", "Max players", "int", "Server", minimum=1,
          help="Capped by the selected track's pit slots."),
    Field("Server.SelectedServerTypeValue", "Listing", "select", "Server",
          options=SERVER_TYPES),
    Field("Server.SelectedTuningTypeValue", "Tuning", "select", "Server",
          options=TUNING_TYPES),
    Field("Server.TcpPort", "TCP port", "int", "Server",
          minimum=1024, maximum=65535),
    Field("Server.UdpPort", "UDP port", "int", "Server",
          minimum=1024, maximum=65535),
    Field("Server.HttpPort", "HTTP port", "int", "Server",
          minimum=1024, maximum=65535),
    Field("Server.IsCycleEnabled", "Cycle sessions", "bool", "Server"),
    Field("Server.AdminPassword", "Admin password", "password", "Server"),
    Field("Server.DriverPassword", "Driver password", "password", "Server"),
    Field("Server.SpectatorPassword", "Spectator password", "password", "Server"),
    Field("Event.SelectedSessionTypeValue", "Game mode", "select", "Event",
          options=GAME_TYPES,
          # The mode decides the track list and the session set, so a change
          # re-renders the mode-dependent region in place. Relative to this
          # page: /instances/<id>/edit -> /instances/<id>/edit/mode-fragment.
          hx={"hx-get": "edit/mode-fragment",
              "hx-target": "#mode-dependent", "hx-swap": "outerHTML",
              "hx-include": "#edit-form"},
          help="Changing this changes the available tracks and sessions."),
    Field("Event.SelectedWeatherTypeValue", "Weather", "select", "Event",
          options=WEATHER_TYPES),
    Field("Event.SelectedWeatherBehaviorValue", "Weather behaviour", "select",
          "Event", options=WEATHER_BEHAVIOURS),
    Field("Event.SelectedInitialGripValue", "Initial grip", "select", "Event",
          options=INITIAL_GRIP),
    Field("Sessions.FreeroamSession.Hour", "Start hour", "int", "Freeroam",
          minimum=0, maximum=23),
    Field("Sessions.FreeroamSession.Minute", "Start minute", "int",
          "Freeroam", minimum=0, maximum=59),
    Field("Sessions.FreeroamSession.TimeMultiplier", "Time multiplier",
          "int", "Freeroam", minimum=0),
    Field("Sessions.FreeroamSession.SelectedTrafficQuantityValue",
          "Traffic quantity", "select", "Freeroam",
          options=TRAFFIC_QUANTITIES),
    Field("Sessions.FreeroamSession.SelectedTrafficModeValue",
          "Traffic behaviour", "select", "Freeroam", options=TRAFFIC_MODES,
          help="Standard keeps spawn rates fixed. Realistic varies traffic "
               "with the time of day and day of the week."),
    Field("Sessions.FreeroamSession.EnableTrafficCollisions",
          "Traffic collisions", "bool", "Freeroam"),
    Field("Debug.CrashDumps", "Crash dump for every exception", "bool",
          "Debug", help="For tracking down a crash. May cause lag."),
    Field("Debug.WineDebug", "Wine debug output", "select", "Debug",
          options=WINE_DEBUG_OPTIONS, help="Written to the server's log."),
    Field("Debug.KeepAllMessages", "Keep the full messages log", "bool",
          "Debug", help="Off, the log drops the messages channel's routine "
                        "traffic (clock updates, car state) and keeps the "
                        "player updates the Players list reads. On, a busy "
                        "server can log gigabytes an hour."),
    *(Field(f"Debug.{acevo_args.log_level_key(channel)}", channel, "select",
            "Logging", options=LOG_LEVEL_OPTIONS,
            default=acevo_args.default_level(channel),
            help=LOG_CHANNEL_HELP.get(channel, ""),
            **dict(zip(("recommended", "warning"),
                       LOG_CHANNEL_WARNINGS.get(channel, ((), "")))))
      for channel in acevo_args.LOG_CHANNELS),
]

# server_launcher.json stores every car twice: snake_case (what acevo_args reads)
# and PascalCase (what ServerLauncher.exe reads). Keep both in sync on write.
CAR_ALIASES = {
    "is_selected": "IsSelected",
    "ballast": "Ballast",
    "restrictor": "Restrictor",
    "performance_indicator": "PerformanceIndicator",
    "property_1": "P1",
    "property_2": "P2",
    "property_3": "P3",
    "is_mod": "IsMod",
}


# The server's embedded HTTP server answers GET / with a tiny status document,
# {"clients": N, "version": V, "protocol": P}, served as text/html. Nothing else
# on that port answers (every other path is a 404), and `clients` is the connected
# player count. Never routed through a proxy: the target is always local.
_STATUS_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_STATUS_MAX_BYTES = 4096


@lru_cache(maxsize=32)
def _read_json(path: str, mtime: float) -> dict:
    """Parse a shipped game file. `mtime` is part of the key so a game update busts
    the cache without anyone having to remember to clear it."""
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _load_game_file(game_dir: Path, name: str) -> dict:
    path = game_dir / name
    if not path.is_file():
        return {}
    return _read_json(str(path), path.stat().st_mtime)


def _mod_cars_from(doc) -> list[dict]:
    """Cars declared by one parsed mod JSON document.

    The schema is the game's own `cars.json` entry shape. ServerLauncher.dll has a
    single car model (`CarInfo`) with `[JsonProperty]` names `name`, `display_name`,
    `performance_indicator`, `property_1`/`_2`/`_3`, `is_mod`, `is_selected`,
    `ballast`, `restrictor`, under a `cars` array — there is no separate modded-car
    class, so a mod file is read as one of these.

    What the launcher does *not* pin down is whether a mod file holds a bare car
    object or the `cars` wrapper; its error is singular ("Modded car {} not
    loaded"), which suggests one car per file but does not settle it. Hence: accept
    a bare object, a list, or the wrapper, require only a name, and fill in the
    rest. Being wrong here costs a spurious row in the car table; being strict
    would hide a car the server is perfectly happy to load.

    None of this reaches the server binary, which never parses these files -- see
    "Mods internals" in CLAUDE.md. The name is what matters, because it
    is what ends up in allowed_cars_list_full and has to match the .kspkg's car.
    """
    if isinstance(doc, list):
        entries = doc
    elif isinstance(doc, dict):
        entries = doc["cars"] if isinstance(doc.get("cars"), list) else [doc]
    else:
        return []

    cars = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or entry.get("car_name")
        if not isinstance(name, str) or not name.strip():
            continue
        try:
            indicator = float(entry.get("performance_indicator", 0.0))
        except (TypeError, ValueError):
            indicator = 0.0
        cars.append({
            **entry,
            "name": name,
            "display_name": entry.get("display_name") or name,
            # edit.html formats this with %.1f and raises on a missing key.
            "performance_indicator": indicator,
            "is_mod": True,
            "IsMod": True,
        })
    return cars


# -- install ---------------------------------------------------------------


def game_dir_in(library: Path | str) -> Path:
    """Where a Steam library keeps the server. The single place that path is built."""
    return Path(library) / "steamapps" / "common" / INSTALL_DIR


def is_installed(game_dir: Path) -> bool:
    return (Path(game_dir) / EXECUTABLE).is_file()


# -- config ---------------------------------------------------------------


def default_config() -> dict:
    """A fresh config document for a newly created instance."""
    cfg = json.loads(SEED.read_text(encoding="utf-8-sig"))
    server = cfg.setdefault("Server", {})
    server["ServerName"] = "New AC EVO Server"
    for secret in ("DriverPassword", "SpectatorPassword", "AdminPassword"):
        server[secret] = ""

    # The launcher's own default file ships with every car deselected, which
    # makes a fresh instance fail validation before it can ever start. Select
    # everything; narrowing the grid is the easy edit, discovering why the
    # server refuses to launch is not.
    for car in cfg.get("Event", {}).get("Cars", []):
        car["is_selected"] = True
        car["IsSelected"] = True
    return cfg


def catalog(game_dir: Path, mods_dir: Path | None = None) -> dict:
    """Cars and per-mode event lists from the installed game, plus any mods.

    Mods come from the *central store*, not from what this instance currently
    uses: the point of the car table is to offer everything installed so a car
    can be added to the grid.
    """
    cars = list(_load_game_file(game_dir, "cars.json").get("cars", []))
    seen = {car.get("name") for car in cars}
    for package in iter_packages(mods_dir) if mods_dir else []:
        for car in mod_cars(package.path):
            if car["name"] in seen:
                continue  # a mod must not shadow a stock car, or another mod
            seen.add(car["name"])
            cars.append({**car, "mod_package": package.name})

    events = {
        game_type: _load_game_file(game_dir, filename).get("events", [])
        for game_type, filename in EVENTS_FILE.items()
    }
    return {"cars": cars, "events": events}


def mod_cars(package_dir: Path) -> list[dict]:
    """Cars declared by one mod package, in the same shape as `catalog`'s.
    Returns [] for a package it cannot make sense of."""
    cars: list[dict] = []
    for path in sorted(package_dir.rglob("*.json")):
        try:
            doc = _read_json(str(path), path.stat().st_mtime)
        except (OSError, ValueError):
            continue  # an unreadable file must not break the whole car table
        cars.extend(_mod_cars_from(doc))
    return cars


def describe_packfile(package_dir: Path) -> dict:
    """What the package's `.kspkg` says about itself.

    Returns `{"cars": [...], "car_ids": {...}}`, or `{}` when the package has no
    packfile. `car_ids` are the ids seen in `content\\cars\\<id>\\` asset paths --
    evidence for checking an id, not an id in themselves, since a mod routinely
    references stock content it borrows from.
    """
    packfile = kspkg.find_packfile(package_dir)
    if packfile is None:
        return {}
    scan = kspkg.scan(packfile)
    return {
        "packfile": packfile.name,
        "cars": [{"display_name": car.display_name, "brand": car.brand,
                  "year": car.year, "property_1": car.property_1,
                  "property_2": car.property_2, "property_3": car.property_3,
                  "sub_categories": list(car.sub_categories),
                  "sub_tags": list(car.sub_tags),
                  "is_track_restricted": car.is_track_restricted,
                  "is_ai_drivable": car.is_ai_drivable}
                 for car in scan.cars],
        "car_ids": scan.car_ids,
        "mech_presets": scan.mech_presets,
    }


def mod_json_for(car_id: str | list[str], car: dict | None) -> dict:
    """The document to write for a mod that shipped without one.

    The first block is the game's own `cars.json` entry shape, which is what the
    launcher's car model reads. `performance_indicator` is not recorded anywhere
    in a packfile, so it starts at 0; it only affects sorting and display.

    Everything after it is the rest of what `ModdedCarContentData` carries, under
    its own protobuf field names. The launcher ignores keys it does not know, so
    this costs nothing and keeps the definition a faithful description of the
    content rather than the minimum the car table needs.
    """
    car = car or {}
    ids = [car_id] if isinstance(car_id, str) else list(car_id)
    base = car.get("display_name")

    entries = []
    for one in ids:
        entry = {
            "name": one,
            # A mod with several mechanical presets offers several selectable
            # cars off one set of content; name them apart or the grid is a row
            # of identical-looking entries.
            "display_name": (f"{base} ({one})" if base and len(ids) > 1
                             else base or one),
            "performance_indicator": 0.0,
            "property_1": int(car.get("property_1") or 0),
            "property_2": int(car.get("property_2") or 0),
            "property_3": int(car.get("property_3") or 0),
            "is_mod": True,
        }
        for key in ("brand", "year", "sub_categories", "sub_tags",
                    "is_track_restricted", "is_ai_drivable"):
            value = car.get(key)
            # Keep false and 0 -- they are answers. Drop what was never read.
            if value not in (None, "", [], ()):
                entry[key] = list(value) if isinstance(value, tuple) else value
        entries.append(entry)
    return {"cars": entries}


def mod_car_names(mods_dir: Path | None) -> set[str]:
    """Every car name the store can currently supply."""
    return {car["name"]
            for package in (iter_packages(mods_dir) if mods_dir else [])
            for car in mod_cars(package.path)}


def events_for(game_dir: Path, game_type: str) -> list[dict]:
    filename = EVENTS_FILE.get(game_type)
    if filename is None:
        return []
    return _load_game_file(game_dir, filename).get("events", [])


def track_value(event: dict) -> str:
    """The pipe-packed string the season definition expects."""
    return "|".join(str(event[k]) for k in
                    ("track", "layout", "event_name", "track_length"))


# -- form ----------------------------------------------------------------


def apply_form(cfg: dict, form: dict[str, list[str]]) -> dict:
    """Fold a submitted edit form back into a config document."""
    def first(name: str) -> str | None:
        values = form.get(name)
        return values[0] if values else None

    # The launcher had no FreeroamSession before the mode existed, so a config
    # written back then has nothing to switch to until it is filled in.
    sessions = cfg.setdefault("Sessions", {})
    if "FreeroamSession" not in sessions:
        sessions["FreeroamSession"] = \
            default_config()["Sessions"]["FreeroamSession"]

    # An unticked checkbox is indistinguishable from one that was never
    # rendered, so a form saved in another mode must not touch these.
    freeroam_shown = "freeroam_present" in form

    # Saved levels mean the same after this, and are stamped with the current
    # defaults' version (see acevo_args.LOG_LEVELS_VERSION).
    acevo_args.upgrade_log_levels(cfg)

    for field in FIELDS:
        if field.section == "Freeroam" and not freeroam_shown:
            continue
        raw = first(field.path)
        if (channel := LOG_FIELDS.get(field.path)) is not None:
            if raw is not None:
                _apply_log_level(cfg["Debug"], channel, raw)
        elif field.kind == "bool":
            set_path(cfg, field.path, raw is not None)
        elif raw is None or (field.kind == "int" and raw == ""):
            continue
        elif field.kind == "int":
            set_path(cfg, field.path, int(raw))
        else:
            set_path(cfg, field.path, raw)

    if (track := first("Event.SelectedTrackValue")) is not None:
        set_path(cfg, "Event.SelectedTrackValue", track)
    spawn = "Sessions.FreeroamSession.SelectedSpawnValue"
    if freeroam_shown and (value := first(spawn)) is not None:
        set_path(cfg, spawn, value)

    _apply_sessions(cfg, form)
    _apply_cars(cfg, form)
    return cfg


def _apply_log_level(debug: dict, channel: str, level: str) -> None:
    """A channel left at its default stores nothing, so it follows the default
    if a later version changes it."""
    key = acevo_args.log_level_key(channel)
    if level == acevo_args.default_level(channel):
        debug.pop(key, None)
    else:
        debug[key] = level


def _apply_sessions(cfg: dict, form: dict[str, list[str]]) -> None:
    sessions = cfg.setdefault("Sessions", {})
    emitted = set(acevo_args.GAME_TYPE_SESSIONS.get(
        cfg.get("Event", {}).get("SelectedSessionTypeValue", ""), []))
    for key in SESSION_KEYS:
        block = sessions.setdefault(key, {})
        for name, cast in (("Length", int), ("Duration", int), ("Hour", int),
                           ("Minute", int), ("TimeMultiplier", int),
                           ("MaxWaitToBox", int),
                           ("OvertimeWaitingNextSession", int)):
            values = form.get(f"Sessions.{key}.{name}")
            if values and values[0] != "":
                block[name] = cast(values[0])
        # An unticked checkbox submits nothing, so only read it when the row
        # was actually sent: a row this mode greys out is disabled, and must
        # keep what it has rather than be read as unticked.
        if any(name.startswith(f"Sessions.{key}.") for name in form):
            block["forceTimeDuration"] = (
                f"Sessions.{key}.forceTimeDuration" in form)
        # IsVisible is the launcher's own UI state; mirror what we emit so the
        # stock launcher opens the file showing the same session set.
        block["IsVisible"] = key in emitted
    sessions["FreeroamSession"]["IsVisible"] = "FreeroamSession" in emitted


def _apply_cars(cfg: dict, form: dict[str, list[str]]) -> None:
    selected = set(form.get("cars", []))
    # An edit form that never rendered the car table must not clear the grid.
    if "cars_present" not in form:
        return

    # The car table is rendered from the live catalog, but the grid lives in
    # the config's own Cars list -- which starts life as a fixed 97-car seed.
    # Without this, ticking a modded car saved nothing at all: the loop below
    # only ever mutated entries that were already there.
    cars = cfg.setdefault("Event", {}).setdefault("Cars", [])
    known = {car.get("name") for car in cars}
    for name in sorted(selected - known):
        cars.append({
            "name": name,
            "display_name": name,
            "is_selected": True,
            "ballast": 0.0,
            "restrictor": 0.0,
            "performance_indicator": 0.0,
            "property_1": 0, "property_2": 0, "property_3": 0,
            # Only ballast and restrictor reach the server (see
            # acevo_args.build_server_config); the rest is what lets the stock
            # ServerLauncher.exe still open this file.
            "is_mod": f"mod.{name}" in form,
        })

    for car in cars:
        name = car.get("name")
        car["is_selected"] = name in selected
        for key, raw in (("ballast", form.get(f"ballast.{name}")),
                         ("restrictor", form.get(f"restrictor.{name}"))):
            if raw and raw[0] != "":
                car[key] = float(raw[0])
        for snake, pascal in CAR_ALIASES.items():
            if snake in car:
                car[pascal] = car[snake]


# -- runtime -------------------------------------------------------------


def ports(cfg: dict) -> list[PortSpec]:
    """Ports this config makes the server bind, for conflict checks."""
    server = cfg.get("Server", {})
    specs = []
    for key, protocol in (("TcpPort", "tcp"), ("UdpPort", "udp"), ("HttpPort", "tcp")):
        try:
            specs.append(PortSpec(int(server.get(key) or 0), protocol))
        except (TypeError, ValueError, OverflowError):
            continue  # validate() says so
    # TCP and UDP commonly share a number; dedupe on port+protocol.
    seen, unique = set(), []
    for spec in specs:
        if spec.port and spec.key not in seen:
            seen.add(spec.key)
            unique.append(spec)
    return unique


def validate(cfg: dict, game_dir: Path | None,
             mods_dir: Path | None = None) -> list[str]:
    """Human-readable problems with a config; empty means good to launch."""
    errors: list[str] = []
    server = cfg.get("Server", {})
    event = cfg.get("Event", {})

    if not str(server.get("ServerName", "")).strip():
        errors.append("Server name must not be empty")

    game_type = event.get("SelectedSessionTypeValue")
    errors += _number_errors(cfg, game_type)

    # Both are TCP listeners: the server logs "Could not bind TCP listener socket"
    # and stays up without it.
    http_port = server.get("HttpPort")
    if http_port is not None and str(http_port) == str(server.get("TcpPort")):
        errors.append("HttpPort and TcpPort must be different")

    if game_type not in dict(GAME_TYPES):
        errors.append(f"Unsupported game mode {game_type!r}")

    track = event.get("SelectedTrackValue") or ""
    if len(track.split("|")) != 4:
        errors.append("A track must be selected")

    freeroam = cfg.get("Sessions", {}).get("FreeroamSession", {})
    if game_type == FREEROAM:
        for key, options, label in (
                ("SelectedTrafficModeValue", TRAFFIC_MODES, "behaviour"),
                ("SelectedTrafficQuantityValue", TRAFFIC_QUANTITIES, "quantity")):
            if freeroam.get(key) not in dict(options):
                errors.append(f"Select a valid traffic {label}")

    if not selected_cars(cfg):
        errors.append("At least one car must be selected")

    # A mod car whose package has been deleted stays selected in the config and
    # would still be advertised in allowed_cars_list_full -- a server offering a
    # car no client can load. The car table cannot show the problem, because it
    # renders from the store, so say it here.
    available = mod_car_names(mods_dir)
    for car in event.get("Cars", []):
        if car.get("is_selected") and car.get("is_mod") and \
                car.get("name") not in available:
            errors.append(
                f"Selected mod car {car.get('name')!r} is not in the mods "
                "folder — upload it again or deselect it")

    if game_dir is not None:
        if not is_installed(game_dir):
            errors.append(
                f"{EXECUTABLE} not found in {game_dir} — install the game "
                "into this library first")
        elif game_type in EVENTS_FILE and len(track.split("|")) == 4:
            events = {track_value(e): e
                      for e in events_for(game_dir, game_type)}
            known = set(events)
            if game_type == FREEROAM:
                if not known:
                    errors.append(
                        "This game install has no freeroam event list — "
                        "update the game on the Steam page first")
                spawns = [s["name"] for s in
                          events.get(track, {}).get("spawns", [])]
                spawn = freeroam.get("SelectedSpawnValue")
                if spawns and spawn not in spawns:
                    errors.append(f"Spawn {spawn!r} is not in this build's "
                                  f"{EVENTS_FILE[game_type]}")
            if known and track not in known:
                errors.append(
                    f"Track {track.split('|')[0]!r} is not in this build's "
                    f"{EVENTS_FILE[game_type]}")
            cap = _pit_slots(game_dir, game_type, track)
            if cap and (max_players(cfg) or 0) > cap:
                errors.append(
                    f"Max players {server.get('MaxPlayers')} exceeds this "
                    f"track's {cap} pit slots")

    # Surface encoder failures here rather than at container start.
    try:
        acevo_args.build_documents(cfg, game_dir)
    except Exception as exc:  # noqa: BLE001 - any failure is a config problem
        errors.append(f"Could not build launch arguments: {exc}")

    return errors


def _number_errors(cfg: dict, game_type: str) -> list[str]:
    """Every number is one, and within its limits. The form's min and max only
    bind a browser. Fields the game mode does not send are left alone."""
    checks = []  # (name, value, lowest, highest)
    for field in FIELDS:
        if field.kind != "int" or (field.section == "Freeroam"
                                   and game_type != FREEROAM):
            continue
        value = get_path(cfg, field.path)
        if field.path.endswith("Port"):  # required, and named as in the file
            checks.append((field.path.rpartition(".")[2], value,
                           field.minimum, field.maximum))
        elif value is not None:
            checks.append((field.label, value, field.minimum, field.maximum))
    for key in acevo_args.GAME_TYPE_SESSIONS.get(game_type, []):
        if key in SESSION_KEYS:
            for name, (low, high) in SESSION_LIMITS.items():
                value = get_path(cfg, f"Sessions.{key}.{name}")
                if value is not None:
                    checks.append((f"{key} {name}", value, low, high))

    errors = []
    for name, value, low, high in checks:
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            errors.append(f"{name} must be a number")
            continue
        if high is None:
            if low is not None and number < low:
                errors.append(f"{name} must be at least {low}")
        elif not low <= number <= high:
            errors.append(f"{name} must be between {low} and {high}")
    return errors


def _pit_slots(game_dir: Path, game_type: str, track: str) -> int | None:
    for event in events_for(game_dir, game_type):
        if track_value(event) == track:
            return int(event.get("max_pit_slot", 0)) or None
    return None


def summary(cfg: dict) -> dict[str, str]:
    """Short key/value overview for the instance list."""
    event = cfg.get("Event", {})
    track = (event.get("SelectedTrackValue") or "").split("|")
    return {
        "Track": f"{track[0]} ({track[1]})" if len(track) == 4 else "—",
        "Mode": dict(GAME_TYPES).get(
            event.get("SelectedSessionTypeValue", ""), "—"),
        "Cars": str(len(selected_cars(cfg))),
    }


def selected_cars(cfg: dict) -> set[str]:
    """Names of the cars this config puts on the grid (drives mod delivery)."""
    return {car.get("name") for car in cfg.get("Event", {}).get("Cars", [])
            if car.get("is_selected")}


def max_players(cfg: dict) -> int | None:
    """The configured player cap, or None when the config does not say."""
    try:
        return int(cfg.get("Server", {}).get("MaxPlayers")) or None
    except (TypeError, ValueError, OverflowError):
        return None


def query_players(host: str, cfg: dict, timeout: float = 1.0) -> int | None:
    """Players connected to a *running* server, or None if it did not answer."""
    try:
        port = int(cfg.get("Server", {}).get("HttpPort") or 0)
    except (TypeError, ValueError):
        return None
    if not port:
        return None
    try:
        with _STATUS_OPENER.open(f"http://{host}:{port}/",
                                 timeout=timeout) as response:
            doc = json.loads(response.read(_STATUS_MAX_BYTES))
    except (OSError, ValueError, http.client.HTTPException):
        return None  # starting up, crashed, or not this game on that port
    clients = doc.get("clients") if isinstance(doc, dict) else None
    if isinstance(clients, bool) or not isinstance(clients, int) or clients < 0:
        return None
    return clients


def has_laps(cfg: dict) -> bool:
    """Whether this config's sessions are timed laps. Freeroam is not, so the
    Players list leaves its lap columns out."""
    return cfg.get("Event", {}).get("SelectedSessionTypeValue") != FREEROAM


def cars_advice(cfg: dict) -> str:
    """What to do so the Players list can show cars, for a running server whose
    log does not name them; `cfg` is its saved config, possibly {}."""
    if acevo_args.log_levels(cfg)["messages"] in CAR_LOG_LEVELS:
        return ("This server was started without the messages log level at "
                "Debug, so it does not report cars. Its saved settings have it: "
                "Restart to apply them.")
    return ("Cars are only reported when the messages log level is Debug (or "
            "Trace). Change it in this server's settings, then Restart.")


# -- container -----------------------------------------------------------


def mods_dir(settings: Settings) -> Path:
    return settings.mods_dir


def place_files(directory: Path, cfg: dict, game_dir: Path, mods_dir: Path) -> None:
    """Materialise just the mods this instance's grid needs.

    The store holds every installed package; a server should load only what it
    allows, so this rebuilds a flat directory of hardlinks to the packages that
    declare at least one selected car. Hardlinks because a `.kspkg` runs to
    hundreds of megabytes and both trees live under `data/`, and because a
    symlink's target path would have to exist inside the container too.

    Rebuilt from scratch rather than patched: deselecting a car has to actually
    remove the content, and a half-updated directory is worse than a slow one.
    """
    selected = selected_cars(cfg)

    target = directory / "mods"
    staging = target.with_name(target.name + ".tmp")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)

    placed: dict[str, str] = {}  # filename -> package that put it there
    for package in iter_packages(mods_dir):
        if not any(car["name"] in selected for car in mod_cars(package.path)):
            continue
        for source in package.files:
            if source.name in placed:
                shutil.rmtree(staging, ignore_errors=True)
                raise ModError(
                    f"Mod packages {placed[source.name]!r} and "
                    f"{package.name!r} both contain {source.name!r}. The "
                    "server reads one flat folder, so they cannot be used "
                    "together — rename one or deselect its cars.")
            placed[source.name] = package.name
            link_or_copy(source, staging / source.name)

    shutil.rmtree(target, ignore_errors=True)
    staging.replace(target)


def server_paths(directory: Path) -> Iterable[Path]:
    # The game runs as an unprivileged user inside its container (wineuser, uid
    # 1010 in the docker-wine base image), and silently fails to write anything
    # under /config that it does not own.
    return [directory, directory / "results", directory / "logs",
            directory / "mods", *(directory / "mods").glob("*"),
            directory / CONFIG_FILENAME]


def image(settings: Settings) -> str:
    return settings.server_image


def container(settings: Settings, instance_id: str, host_library: str) -> ContainerSpec:
    return ContainerSpec(
        # The image already defaults the executable and the config path.
        # Not no-new-privileges: under snap Docker with AppArmor, a container
        # with it cannot execute anything.
        environment=[f"GAME_DIR={game_dir_in(host_library)}", NO_SUDO],
        volumes={
            host_library: {"bind": host_library, "mode": "ro"},
            settings.host_instance_dir(instance_id): {"bind": "/config", "mode": "rw"},
            # Only the mods this instance's grid uses, not the whole store.
            # Mounted at a neutral path and symlinked into the wine prefix by the
            # entrypoint: binding straight into the prefix would have Docker
            # create /home/wineuser/.wine as root, which breaks wineboot and
            # defeats the entrypoint's first-start check.
            settings.host_instance_mods_dir(instance_id): {
                "bind": MODS_BIND, "mode": "ro"},
        })


def stale(attrs: dict) -> str | None:
    # A container made before the mods mount existed can never see /mods however
    # often it is restarted.
    if MODS_BIND not in {mount.get("Destination") for mount in attrs.get("Mounts", [])}:
        return "it has no mods folder mounted"
    if NO_SUDO not in ((attrs.get("Config") or {}).get("Env") or []):
        return "it lets the game use sudo"
    return None


# -- edit form -----------------------------------------------------------


def edit_context(cfg: dict, content: dict) -> dict:
    """Template context for the edit form's mode-dependent parts.

    `cfg` may be the saved config or one overlaid with an in-flight form, so the
    same call serves the page and the fragment re-rendered on a mode change.
    """
    game_type = cfg.get("Event", {}).get("SelectedSessionTypeValue", "")
    events = content["events"].get(game_type, [])
    emitted = acevo_args.GAME_TYPE_SESSIONS.get(game_type, [])
    freeroam = "FreeroamSession" in emitted
    # Spawns belong to the selected track; right after a mode switch the saved
    # track is still the old mode's, and the browser will preselect the first.
    track = cfg.get("Event", {}).get("SelectedTrackValue")
    current = next((e for e in events if track_value(e) == track),
                   events[0] if events else {})
    levels = acevo_args.log_levels(cfg)
    return {
        "fields": FIELDS,
        # The level each channel runs at, which is what its select shows: an
        # unknown or outdated value in the file is not one the server uses.
        "shown_values": {path: levels[channel]
                         for path, channel in LOG_FIELDS.items()},
        "track_value": track_value,
        "session_keys": SESSION_KEYS,
        "session_limits": SESSION_LIMITS,
        "sections": ["Server", "Event"] + (["Freeroam"] if freeroam else []),
        "freeroam": freeroam,
        "spawns": current.get("spawns", []),
        "events": events,
        "emitted_sessions": emitted,
        "cars": content["cars"],
        "car_state": {c.get("name"): c
                      for c in cfg.get("Event", {}).get("Cars", [])},
    }


def preview(cfg: dict, game_dir: Path | None) -> str:
    """The launch documents this config produces, as text for a human."""
    try:
        docs = acevo_args.build_documents(cfg, game_dir)
    except Exception as exc:  # noqa: BLE001 - shown to the user as-is
        return f"Could not build launch arguments:\n{exc}"
    return "\n\n".join(
        f"=== -{name} ===\n{json.dumps(doc, indent=2, ensure_ascii=False)}"
        for name, doc in docs.items())
