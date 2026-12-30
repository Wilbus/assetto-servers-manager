"""The original Assetto Corsa, hosted with AssettoServer: its config, edit form,
validation, the files its server reads, ports and player count.

The config document is `assetto_corsa.json`, this manager's own. The server reads
Kunos' `server_cfg.ini` and `entry_list.ini`, AssettoServer's `extra_cfg.yml` and
Content Manager's `content.json`; all four are written from it (`config_files`),
next to copies of just the content it uses (`place_files`). Nothing reads them back.

What the server accepts was checked against AssettoServer 0.0.54, its source and
the real thing; see "Assetto Corsa" in CLAUDE.md.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import shutil
import zlib
from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from ..config import Settings
from ..util.dotpath import get_path, set_path
from ..util.status import connected_clients
from . import ac_content
from .ac_content import Car, Content, Layout, Track
from .base import ContainerSpec, Field, PortSpec, server_ports

KEY = "ac"
DISPLAY_NAME = "Assetto Corsa"
APP_ID = 302550                     # the dedicated server's Steam app
INSTALL_DIR = "Assetto Corsa Dedicated Server"      # under steamapps/common
EXECUTABLE = "acServer.exe"         # never run: the app is there for its content
CONFIG_FILENAME = "assetto_corsa.json"
CONFIG_SECTIONS = ("Server", "Event", "Sessions", "Realism", "Csp", "Options", "Cars",
                   "Downloads", "Extra", "Plugins")
# `generated` is the manager's and mounted read-only; `server` is the server's own,
# for what it writes. The folders inside `server` are where the others are mounted.
INSTANCE_DIRS = ("generated/cfg", "generated/content", "generated/system",
                 "server/content", "server/system")
CONFIG_MOUNT = "/config"            # generated/cfg, in the container
CSP_TRACKS = "content/tracks/csp"
IMAGE_SETTING = "AC_SERVER_IMAGE"
EDIT_TEMPLATE = "edit_ac.html"
HAS_ROSTER = False
NEEDS_INSTALL = False               # modded content runs without it
INSTALL_HINT = ("The stock cars and tracks. The servers themselves run AssettoServer, "
                "so without this they can still use mods.")
LOG_HINT = ("AssettoServer logs joins, laps, chat and collisions. It also keeps its "
            "own copy, a file a day for 31 days, which this limit does not cover.")

# What the server refuses, or cannot address: a slot's number is one byte, and 255
# is the server itself.
ADMIN_PASSWORD_MIN = 8
MAX_SLOTS = 254
LEGAL_TYRES_MAX = 255       # bytes: their length is sent as one
LANE_WIDTH_MIN = 2.1        # metres: it stops while it looks for the lanes

# Custom Shaders Patch, by build number. Below the first it does not know the
# options that go in the track's name; below the second, a welcome message longer
# than WELCOME_MAX characters crashes the player's game. CSP's extra options travel
# hidden in that message. WELCOME_LIMIT is what fits in a packet at all.
CSP_TRACK_OPTIONS = 2000
CSP_LONG_WELCOME = 1937
WELCOME_MAX = 2039
WELCOME_LIMIT = 16_000
# What AssettoServer adds to both: its notice, a separator, two tweaks and a script
# came to between 334 and 367 characters. The rest is room for a plugin's options.
WELCOME_OVERHEAD = 500

STOCK_WEATHER = [
    ("3_clear", "Clear"),
    ("4_mid_clear", "Mid clear"),
    ("5_light_clouds", "Light clouds"),
    ("6_mid_clouds", "Mid clouds"),
    ("7_heavy_clouds", "Heavy clouds"),
    ("2_light_fog", "Light fog"),
    ("1_heavy_fog", "Heavy fog"),
]
# AssettoServer's WeatherFxType, by number.
WEATHER_FX = [
    ("15", "Clear"),
    ("16", "Few clouds"),
    ("17", "Scattered clouds"),
    ("18", "Broken clouds"),
    ("19", "Overcast"),
    ("21", "Mist"),
    ("20", "Fog"),
    ("3", "Light drizzle"),
    ("4", "Drizzle"),
    ("5", "Heavy drizzle"),
    ("6", "Light rain"),
    ("7", "Rain"),
    ("8", "Heavy rain"),
    ("0", "Light thunderstorm"),
    ("1", "Thunderstorm"),
    ("2", "Heavy thunderstorm"),
    ("9", "Light snow"),
    ("10", "Snow"),
    ("11", "Heavy snow"),
]
ASSIST = [
    ("0", "Off for every car"),
    ("1", "Only cars that have it"),
    ("2", "Allowed on every car"),
]
JUMP_START = [
    ("0", "Car locked until the start"),
    ("1", "Sent back to the pits"),
    ("2", "Drive-through penalty"),
]
AI_MODES = [
    ("none", "Players"),
    ("auto", "Traffic until a player takes it"),
    ("fixed", "Traffic only"),
]

AI = "Extra.AiParams"       # where AssettoServer's own traffic settings are kept

FIELDS: list[Field] = [
    Field("Server.Name", "Server name", "text", "Server"),
    Field("Server.Password", "Password", "password", "Server",
          help="Players need it to join. Empty lets anyone in."),
    Field("Server.AdminPassword", "Admin password", "password", "Server",
          help=f"For /admin in the game's chat. At least {ADMIN_PASSWORD_MIN} "
               "characters: the server will not start with fewer."),
    Field("Server.TcpPort", "TCP port", "int", "Server", minimum=1024, maximum=65535),
    Field("Server.UdpPort", "UDP port", "int", "Server", minimum=1024, maximum=65535),
    Field("Server.HttpPort", "HTTP port", "int", "Server", minimum=1024, maximum=65535,
          help="Content Manager reads the server's details here, so forward it too."),
    Field("Server.RegisterToLobby", "List in the public lobby", "bool", "Server",
          help="Needs all three ports reachable from the internet."),
    Field("Server.Description", "Description", "area", "Server",
          help="Shown on the server's page in Content Manager."),
    Field("Server.WelcomeMessage", "Welcome message", "area", "Server",
          help="Shown to players when they join."),

    Field("Event.StartTime", "Time of day", "time", "Event",
          help="Between 08:00 and 18:00, unless every player has Custom Shaders "
               "Patch."),
    Field("Event.TimeMultiplier", "Time multiplier", "number", "Event",
          minimum=0, maximum=60, help="0 stops the clock, 1 is real time."),
    Field("Event.WeatherFx", "Use WeatherFX", "bool", "Event",
          help="Rain and smooth changes. Players need Custom Shaders Patch 0.1.76 or "
               "newer."),
    Field("Event.Weather", "Weather", "select", "Event", options=STOCK_WEATHER),
    Field("Event.WeatherFxType", "Weather (WeatherFX)", "select", "Event",
          options=WEATHER_FX),
    Field("Event.Ambient", "Air temperature (°C)", "int", "Event",
          minimum=0, maximum=60),
    Field("Event.AmbientVariation", "Air, vary by up to (°C)", "int", "Event",
          minimum=0, maximum=20, help="Either way, at random when the server starts."),
    Field("Event.RoadOffset", "Road, warmer by (°C)", "int", "Event",
          minimum=-20, maximum=40),
    Field("Event.RoadVariation", "Road, vary by up to (°C)", "int", "Event",
          minimum=0, maximum=20),
    Field("Event.WindMin", "Wind from (km/h)", "int", "Event", minimum=0, maximum=100),
    Field("Event.WindMax", "Wind to (km/h)", "int", "Event", minimum=0, maximum=100),
    Field("Event.WindDirection", "Wind direction (°)", "int", "Event",
          minimum=0, maximum=359),
    Field("Event.WindVariation", "Direction, vary by up to (°)", "int", "Event",
          minimum=0, maximum=180),
    Field("Event.Grip", "Track grip (%)", "int", "Event", minimum=0, maximum=100),

    Field("Sessions.Practice.Enabled", "Practice", "bool", "Sessions"),
    Field("Sessions.Practice.Minutes", "Practice minutes", "int", "Sessions",
          minimum=0, maximum=1440),
    Field("Sessions.Qualify.Enabled", "Qualifying", "bool", "Sessions"),
    Field("Sessions.Qualify.Minutes", "Qualifying minutes", "int", "Sessions",
          minimum=1, maximum=1440),
    Field("Sessions.Race.Enabled", "Race", "bool", "Sessions"),
    Field("Sessions.Race.Laps", "Race laps", "int", "Sessions",
          minimum=0, maximum=1000),
    Field("Sessions.Race.Minutes", "Race minutes", "int", "Sessions",
          minimum=0, maximum=1440),
    Field("Sessions.Race.Wait", "Wait before the start (s)", "int", "Race",
          minimum=0, maximum=3600),
    Field("Sessions.Race.OverTime", "Time to finish after the winner (s)", "int",
          "Race", minimum=0, maximum=3600),
    Field("Sessions.Race.ResultScreen", "Results screen (s)", "int", "Race",
          minimum=0, maximum=3600),
    Field("Sessions.Race.ExtraLap", "One more lap when time is up", "bool", "Race",
          help="Only for a race by time."),
    Field("Sessions.Race.PitFrom", "Pit window opens", "int", "Race",
          minimum=0, maximum=1440,
          help="At this lap, or minute of a race by time. Drivers must stop in the "
               "window."),
    Field("Sessions.Race.PitTo", "Pit window closes", "int", "Race",
          minimum=0, maximum=1440, help="0 is no mandatory stop."),
    Field("Sessions.Race.Open", "Joining allowed during a race", "bool", "Race"),

    Field("Realism.Abs", "ABS", "select", "Realism", options=ASSIST),
    Field("Realism.TractionControl", "Traction control", "select", "Realism",
          options=ASSIST),
    Field("Realism.Fuel", "Fuel use (%)", "int", "Realism", minimum=0, maximum=500),
    Field("Realism.TyreWear", "Tyre wear (%)", "int", "Realism",
          minimum=0, maximum=500),
    Field("Realism.Damage", "Damage (%)", "int", "Realism", minimum=0, maximum=100),
    Field("Realism.TyresOut", "Tyres allowed off track", "int", "Realism",
          minimum=-1, maximum=4, help="-1 allows any number."),
    Field("Realism.JumpStart", "Jump start", "select", "Realism", options=JUMP_START),
    Field("Realism.Tyres", "Allowed tyres", "text", "Realism",
          help="Short names from the game, such as SM, ST. Every car needs one of "
               "them. Empty allows all."),
    Field("Realism.NoCutPenalty", "No penalty for cutting", "bool", "Realism"),
    Field("Realism.Stability", "Stability control allowed", "bool", "Realism"),
    Field("Realism.AutoClutch", "Automatic clutch allowed", "bool", "Realism"),
    Field("Realism.TyreBlankets", "Tyre blankets", "bool", "Realism"),
    Field("Realism.VirtualMirror", "Virtual mirror forced on", "bool", "Realism"),

    Field("Csp.Required", "Players need Custom Shaders Patch", "bool", "Csp",
          help="Without it, the track shows as missing."),
    Field("Csp.MinVersion", "Oldest version allowed", "int", "Csp",
          minimum=0, maximum=99_999,
          help="The version ID in Content Manager, under Settings, Custom Shaders "
               "Patch: 2651 is 0.2.0. 0 allows any."),
    Field("Csp.CarPhysics", "Extended car physics", "bool", "Csp"),
    Field("Csp.TrackPhysics", "Extended track physics", "bool", "Csp"),
    Field("Csp.HidePitCrew", "Hide the pit crew", "bool", "Csp",
          help="Loads faster."),
    Field("Csp.ExtraOptions", "Extra options", "area", "Csp",
          help="CSP's server options, as INI text. They also reach players when the "
               "patch is not required, if they have it."),

    Field("Options.SteamAuth", "Check Steam logins", "bool", "Options",
          help="Refuses players using someone else's Steam ID. They need Content "
               "Manager and Custom Shaders Patch 0.1.75 or newer."),
    Field("Options.MissingCarChecksums", "Allow cars without a data.acd", "bool",
          "Options", help="Such a car cannot be checked, so players can change its "
                          "physics."),
    Field("Options.MissingTrackParams", "Allow tracks without a known location", "bool",
          "Options", help="Most modded tracks have none. The server then uses UTC for "
                          "the sun's position."),
    Field("Options.Ai", "AI traffic", "bool", "Traffic",
          help="For tracks with an AI line, in the cars you pick for it."),
    Field("Options.AiMaxPlayers", "Most players at once", "int", "Traffic",
          minimum=0, maximum=MAX_SLOTS,
          help="Keeps slots free for traffic. 0 is no limit."),
    # From here on under AssettoServer's own names, where they could always be set by
    # hand: one that was shows up on the page.
    Field(f"{AI}.MaxSpeedKph", "Top speed (km/h)", "number", "Traffic",
          minimum=1, maximum=500),
    Field(f"{AI}.TwoWayTraffic", "Two-way traffic", "bool", "Traffic",
          help="Traffic also comes the other way. If none does, raise the lane width "
               "under Fine-tuning."),

    # What a preset sets, all of it: see TRAFFIC_PRESETS.
    Field(f"{AI}.AiPerPlayerTargetCount", "Traffic cars per player", "int",
          "TrafficDensity", minimum=0, maximum=1000,
          help="Never more than the slots traffic has."),
    Field(f"{AI}.MaxAiTargetCount", "Traffic cars in total", "int", "TrafficDensity",
          minimum=0, maximum=5000, help="The most there are for all players together."),
    Field(f"{AI}.MinAiSafetyDistanceMeters", "Smallest gap between cars (m)", "int",
          "TrafficDensity", minimum=0, maximum=1000,
          help="Smaller gaps make denser traffic. Under about 12 m, cars may brake "
               "as soon as they appear."),
    Field(f"{AI}.MaxAiSafetyDistanceMeters", "Largest gap between cars (m)", "int",
          "TrafficDensity", minimum=0, maximum=1000),
    Field(f"{AI}.AiBehaviorUpdateIntervalHz", "Add cars (times a second)", "int",
          "TrafficDensity", minimum=1, maximum=100,
          help="At most one car per player each time, so more often fills the road "
               "sooner."),
    Field(f"{AI}.MinSpawnDistancePoints", "New cars appear from (points ahead)", "int",
          "TrafficDensity", minimum=0, maximum=100_000,
          help="In points of the track's AI line, from the player on."),
    Field(f"{AI}.MaxSpawnDistancePoints", "New cars appear up to (points ahead)", "int",
          "TrafficDensity", minimum=0, maximum=100_000),
    Field(f"{AI}.SpawnSafetyDistanceToPlayerMeters", "No new cars nearer than (m)",
          "number", "TrafficDensity", minimum=0, maximum=10_000, help="To any player."),
    Field(f"{AI}.PlayerRadiusMeters", "Cars stay within (m)", "number",
          "TrafficDensity", minimum=0, maximum=10_000,
          help="Of a player. Those farther from everyone are taken off the road."),
    Field(f"{AI}.PlayerPositionOffsetMeters", "Shift that area ahead by (m)", "number",
          "TrafficDensity", minimum=0, maximum=10_000,
          help="In the direction a player drives, so cars behind go sooner."),

    Field(f"{AI}.LaneWidthMeters", "Lane width (m)", "number", "TrafficMore",
          minimum=LANE_WIDTH_MIN, maximum=20,
          help="How far to the side of a lane the next one is looked for, give or take "
               "2 m."),
    Field(f"{AI}.SplineHeightOffsetMeters", "Raise cars by (m)", "number",
          "TrafficMore", minimum=-10, maximum=10,
          help="For a track where they sink into the road."),
    Field(f"{AI}.MaxPlayerDistanceToAiSplineMeters", "Players off the AI line by (m)",
          "number", "TrafficMore", minimum=0, maximum=10_000,
          help="Farther from it, as in the pits, no traffic appears for them."),
    Field(f"{AI}.MaxSpeedVariationPercent", "Speed variation (0 to 1)", "number",
          "TrafficMore", minimum=0, maximum=1,
          help="0.15 spreads speeds over 15% of the top speed, half of it above."),
    Field(f"{AI}.RightLaneOffsetKph", "Right lanes, faster by (km/h)", "number",
          "TrafficMore", minimum=-500, maximum=500, help="Below 0 is slower."),
]

# How busy traffic is, ready-made: (key, label, every TrafficDensity field). Nothing
# stores which one was picked; a config has one when it has its values. What depends on
# the track or is a matter of taste (lanes, speeds) is in none. CLAUDE.md has what these
# come to on the road.
_NEARBY = {"AiBehaviorUpdateIntervalHz": 6, "MinSpawnDistancePoints": 185,
           "MaxSpawnDistancePoints": 475, "SpawnSafetyDistanceToPlayerMeters": 260,
           "PlayerRadiusMeters": 490, "PlayerPositionOffsetMeters": 160}
TRAFFIC_PRESETS: list[tuple[str, str, dict[str, int]]] = [
    ("default", "AssettoServer's default (very light)", {
        "AiPerPlayerTargetCount": 10, "MaxAiTargetCount": 300,
        "MinAiSafetyDistanceMeters": 20, "MaxAiSafetyDistanceMeters": 70,
        "AiBehaviorUpdateIntervalHz": 2, "MinSpawnDistancePoints": 100,
        "MaxSpawnDistancePoints": 400, "SpawnSafetyDistanceToPlayerMeters": 150,
        "PlayerRadiusMeters": 200, "PlayerPositionOffsetMeters": 100}),
    ("light", "Light", {
        "AiPerPlayerTargetCount": 52, "MaxAiTargetCount": 156,
        "MinAiSafetyDistanceMeters": 32, "MaxAiSafetyDistanceMeters": 66, **_NEARBY}),
    ("medium", "Medium", {
        "AiPerPlayerTargetCount": 104, "MaxAiTargetCount": 312,
        "MinAiSafetyDistanceMeters": 18, "MaxAiSafetyDistanceMeters": 36, **_NEARBY}),
    ("heavy", "Heavy", {
        "AiPerPlayerTargetCount": 104, "MaxAiTargetCount": 312,
        "MinAiSafetyDistanceMeters": 14, "MaxAiSafetyDistanceMeters": 28, **_NEARBY}),
]

# A car's own columns in the Cars table: (key, label, lowest, highest).
CAR_NUMBERS = [
    ("Slots", "slots", 0, MAX_SLOTS),
    ("Ballast", "ballast", 0, 5000),
    ("Restrictor", "restrictor", 0, 100),
]

# Under Event: the config key and form name -> (what it adds to, its choices).
MORE_WEATHER = {"MoreWeather": ("Weather", STOCK_WEATHER),
                "MoreWeatherFx": ("WeatherFxType", WEATHER_FX)}


# -- install ---------------------------------------------------------------


def game_dir_in(library: Path | str) -> Path:
    return Path(library) / "steamapps" / "common" / INSTALL_DIR


def is_installed(game_dir: Path) -> bool:
    return (Path(game_dir) / EXECUTABLE).is_file()


# -- config ----------------------------------------------------------------


def default_config() -> dict:
    """A fresh config document: stock content, so it starts as it is once the
    dedicated server is installed."""
    return {
        "Server": {"Name": "New Assetto Corsa Server", "Password": "",
                   "AdminPassword": secrets.token_urlsafe(12), "TcpPort": 9600,
                   "UdpPort": 9600, "HttpPort": 8081, "RegisterToLobby": False,
                   "Description": "", "WelcomeMessage": ""},
        "Event": {"Track": "magione", "Layout": "", "StartTime": "13:00",
                  "TimeMultiplier": 1, "WeatherFx": False, "Weather": "3_clear",
                  "WeatherFxType": "15",
                  # More to pick from at random, next to the one above.
                  "MoreWeather": [], "MoreWeatherFx": [],
                  "Ambient": 22, "AmbientVariation": 0,
                  "RoadOffset": 8, "RoadVariation": 0, "WindMin": 0, "WindMax": 5,
                  "WindDirection": 0, "WindVariation": 0, "Grip": 98},
        "Sessions": {
            "Practice": {"Enabled": True, "Minutes": 60},
            "Qualify": {"Enabled": False, "Minutes": 15},
            "Race": {"Enabled": False, "Laps": 10, "Minutes": 0, "Wait": 60,
                     "OverTime": 180, "ResultScreen": 60, "PitFrom": 0, "PitTo": 0,
                     "ExtraLap": False, "Open": False}},
        "Realism": {"Abs": "1", "TractionControl": "1", "Fuel": 100, "TyreWear": 100,
                    "Damage": 100, "TyresOut": 2, "JumpStart": "0", "Tyres": "",
                    "NoCutPenalty": False, "Stability": False, "AutoClutch": True, "TyreBlankets": True,
                    "VirtualMirror": False},
        "Csp": {"Required": False, "MinVersion": 0, "CarPhysics": False,
                "TrackPhysics": False, "HidePitCrew": False, "ExtraOptions": ""},
        "Options": {"SteamAuth": False, "MissingCarChecksums": False,
                    "MissingTrackParams": True, "Ai": False, "AiMaxPlayers": 0},
        "Cars": {"abarth500": {"Slots": 10}},
        # Links to mods for players, kept per id: {"Tracks": {id: {Url, Version}},
        # "Cars": ...}.
        "Downloads": {"Tracks": {}, "Cars": {}},
        # More keys for extra_cfg.yml, and a configuration per plugin
        # ({"RandomWeatherConfiguration": {...}}). Written by hand, but for these,
        # which are on the form and start at AssettoServer's defaults.
        "Extra": {"AiParams": {
            **TRAFFIC_PRESETS[0][2], "MaxSpeedKph": 80, "TwoWayTraffic": False,
            "LaneWidthMeters": 3, "SplineHeightOffsetMeters": 0,
            "MaxPlayerDistanceToAiSplineMeters": 7, "MaxSpeedVariationPercent": 0.15,
            "RightLaneOffsetKph": 10}},
        "Plugins": {},
    }


DEFAULTS = default_config()


def value(cfg: dict, path: str):
    """A setting, or its default in a config that does not have it."""
    return get_path(cfg, path, get_path(DEFAULTS, path))


def apply_form(cfg: dict, form: dict[str, list[str]]) -> dict:
    """Fold a submitted edit form back into a config document. What the form does
    not carry stays as it was, except a checkbox: see `ac_present`."""
    def first(name: str) -> str | None:
        values = form.get(name)
        return values[0] if values else None

    if "ac_present" not in form:
        return cfg      # nothing of this game's form: every checkbox would read off

    extra = cfg.setdefault("Extra", {})
    extra["AiParams"] = _object(extra.get("AiParams"))
    for field in FIELDS:
        raw = first(field.path)
        if field.kind == "bool":
            set_path(cfg, field.path, raw is not None)
        elif raw is None:
            continue
        elif field.kind in ("int", "number"):
            if raw.strip():
                set_path(cfg, field.path, _number(raw, field))
        else:
            set_path(cfg, field.path, raw.replace("\r\n", "\n").strip())

    if (choice := first("track")) is not None:
        track, _, layout = choice.partition("|")
        cfg.setdefault("Event", {}).update(Track=track, Layout=layout)

    for name in MORE_WEATHER:
        set_path(cfg, f"Event.{name}", list(form.get(name, [])))

    cars = cfg.setdefault("Cars", {})
    for name in form:
        if not name.startswith("slots."):
            continue
        car_id = name.removeprefix("slots.")
        entry = {key: _whole(first(f"{label}.{car_id}"), f"{label.title()} of {car_id}")
                 for key, label, _low, _high in CAR_NUMBERS}
        entry["Ai"] = first(f"ai.{car_id}") or "none"
        if reserved := _steam_ids(first(f"reserved.{car_id}")):
            entry["Reserved"] = reserved
        # A car with nothing set is just one that is not used.
        if any(entry[key] for key, *_ in CAR_NUMBERS) or reserved \
                or entry["Ai"] != "none":
            cars[car_id] = entry
        else:
            cars.pop(car_id, None)

    downloads = cfg.setdefault("Downloads", {})
    for kind in ("Tracks", "Cars"):
        links = downloads[kind] = _object(downloads.get(kind))
        prefix = f"download.{kind}."
        for name in form:
            if name.startswith(prefix):
                content_id = name.removeprefix(prefix)
                if url := (first(name) or "").strip():
                    version = first(f"version.{kind}.{content_id}") or ""
                    links[content_id] = {"Url": url, "Version": version.strip()}
                else:
                    links.pop(content_id, None)
    return cfg


def _number(raw: str, field: Field) -> int | float:
    try:
        if field.kind == "int":
            return int(raw)
        number = float(raw)
    except ValueError:
        raise ValueError(f"{field.label} must be a number, not {raw!r}") from None
    # A whole number is kept as one, so that 1 is not shown back as 1.0.
    return int(number) if number.is_integer() else number


def _whole(raw: str | None, label: str) -> int:
    try:
        return int(raw) if raw and raw.strip() else 0
    except ValueError:
        raise ValueError(f"{label} must be a whole number, not {raw!r}") from None


# -- what a config says ----------------------------------------------------


def slots(cfg: dict) -> dict[str, dict]:
    """The cars on the grid: id -> its numbers, all present and usable. A value
    that is not one reads as 0, and validate() reports it."""
    grid = {}
    for car_id, entry in (cfg.get("Cars") or {}).items():
        if not isinstance(entry, dict):
            continue
        numbers = {key: _int(entry.get(key)) for key, *_ in CAR_NUMBERS}
        if numbers["Slots"] > 0:
            grid[car_id] = {**numbers, "Ai": str(entry.get("Ai") or "none"),
                            "Reserved": _steam_ids(entry.get("Reserved"))}
    return grid


def _steam_ids(raw) -> list[str]:
    """The Steam IDs a car's slots are kept for, from the form's text or a config's
    list. validate() says when one is not a Steam ID."""
    parts = raw if isinstance(raw, list) else re.split(r"[\s,;]+", str(raw or ""))
    return list(dict.fromkeys(str(part) for part in parts if part))


def traffic_preset(cfg: dict) -> str:
    """The preset whose values a config has, or "custom"."""
    return next((key for key, _label, values in TRAFFIC_PRESETS
                 if all(value(cfg, f"{AI}.{name}") == one
                        for name, one in values.items())), "custom")


def _weathers(cfg: dict) -> list[str]:
    """The weathers the server picks one of, by the ids of the list in use."""
    more = "MoreWeatherFx" if value(cfg, "Event.WeatherFx") else "MoreWeather"
    main, _choices = MORE_WEATHER[more]
    extra = value(cfg, f"Event.{more}")
    return list(dict.fromkeys(
        [str(value(cfg, f"Event.{main}")),
         *(str(one) for one in (extra if isinstance(extra, list) else []))]))


def _tyres(cfg: dict) -> str:
    """LEGAL_TYRES: short names between semicolons, however they were typed."""
    names = re.split(r"[;,]", str(value(cfg, "Realism.Tyres")))
    return ";".join(name.strip() for name in names if name.strip())


def _csp_track_prefix(cfg: dict) -> str:
    """What goes before a track's id to require Custom Shaders Patch.

    Content Manager's own way: `csp/<version>/../<options>/../<track>`. A game
    without the patch does not find that track, and the patch reads the rest."""
    if not value(cfg, "Csp.Required"):
        return ""
    prefix = f"csp/{_int(value(cfg, 'Csp.MinVersion'))}/../"
    if options := sum(bit for name, bit in (("CarPhysics", 1), ("TrackPhysics", 2),
                                            ("HidePitCrew", 4))
                      if value(cfg, f"Csp.{name}")):
        prefix += f"{chr(ord('A') + options)}/../"
    return prefix


def _welcome_length(cfg: dict) -> int:
    """About how long the message is that a player is sent on joining: the welcome
    message, and CSP's extra options packed behind it."""
    options = str(value(cfg, "Csp.ExtraOptions")).encode()
    packed = len(zlib.compress(options)) * 4 // 3 if options else 0
    return len(str(value(cfg, "Server.WelcomeMessage"))) + packed + WELCOME_OVERHEAD


def _object(raw) -> dict:
    """A part of a hand-edited file, or an empty one if it is not an object."""
    return raw if isinstance(raw, dict) else {}


def _int(raw) -> int:
    try:
        return int(raw or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _sessions(cfg: dict) -> list[str]:
    return [key for key in ("Practice", "Qualify", "Race")
            if value(cfg, f"Sessions.{key}.Enabled")]


def ports(cfg: dict) -> list[PortSpec]:
    return server_ports(cfg.get("Server", {}))


def summary(cfg: dict) -> dict[str, str]:
    grid = slots(cfg)
    track, layout = value(cfg, "Event.Track"), value(cfg, "Event.Layout")
    labels = {"Qualify": "Qualifying"}
    total = sum(car["Slots"] for car in grid.values())
    return {
        "Track": (f"{track} ({layout})" if layout else str(track)) or "—",
        "Sessions": ", ".join(labels.get(key, key) for key in _sessions(cfg)) or "—",
        "Cars": f"{len(grid)} ({total} slot{'' if total == 1 else 's'})",
    }


def max_players(cfg: dict) -> int | None:
    """Slots a player can have, or the cap that keeps some for traffic."""
    ai = bool(value(cfg, "Options.Ai"))
    free = sum(car["Slots"] for car in slots(cfg).values()
               if not (ai and car["Ai"] == "fixed"))
    cap = _int(value(cfg, "Options.AiMaxPlayers")) if ai else 0
    return (min(free, cap) if cap > 0 else free) or None


def query_players(host: str, cfg: dict, timeout: float = 1.0) -> int | None:
    """Players connected to a *running* server, or None if it did not answer.
    Traffic is not counted. The answer also lists every car, hence its size."""
    return connected_clients(host, cfg.get("Server", {}).get("HttpPort"), "/INFO",
                             timeout, max_bytes=256 * 1024)


# -- validation ------------------------------------------------------------


def validate(cfg: dict, game_dir: Path | None,
             mods_dir: Path | None = None) -> list[str]:
    """Human-readable problems with a config; empty means good to launch."""
    if errors := _shape_errors(cfg):
        return errors
    errors = _text_errors(cfg) + _field_errors(cfg) + _session_errors(cfg)

    # Both are TCP listeners.
    server = cfg.get("Server", {})
    if server.get("HttpPort") is not None and \
            str(server.get("HttpPort")) == str(server.get("TcpPort")):
        errors.append("HTTP port and TCP port must be different")

    content = ac_content.available(game_dir, mods_dir)
    layout, track_errors = _track_errors(cfg, content)
    return (errors + _csp_errors(cfg) + track_errors
            + _car_errors(cfg, content, layout) + _reserved_errors(cfg)
            + _traffic_errors(cfg, layout) + _ai_params_errors(cfg)
            + _link_errors(cfg))


def _shape_errors(cfg: dict) -> list[str]:
    """A hand-edited file whose parts are not what they should be. Everything after
    this relies on them."""
    errors = [f"{section} in {CONFIG_FILENAME} is not an object"
              for section in CONFIG_SECTIONS
              if not isinstance(cfg.get(section, {}), dict)]
    if not errors:
        errors += [f"{car_id!r} under Cars in {CONFIG_FILENAME} is not an object"
                   for car_id, entry in cfg.get("Cars", {}).items()
                   if not isinstance(entry, dict)]
        errors += [f"{path} in {CONFIG_FILENAME} is not an object"
                   for path in ("Extra.AiParams", "Extra.IgnoreConfigurationErrors",
                                "Downloads.Cars", "Downloads.Tracks",
                                *(f"Plugins.{name}" for name in cfg.get("Plugins", {})))
                   if not isinstance(get_path(cfg, path, {}), dict)]
    return errors


def _text_errors(cfg: dict) -> list[str]:
    errors = []
    name = str(value(cfg, "Server.Name")).strip()
    if not name:
        errors.append("Server name must not be empty")
    # AssettoServer takes this for a link to details hosted elsewhere, and refuses
    # to start.
    if re.search(r"x:\w+\Z", name):
        errors.append(f"Server name must not end in {name[name.rindex('x:'):]!r}: "
                      "the server reads that as a setting")
    for field in FIELDS:
        if field.kind in ("text", "password"):
            text = value(cfg, field.path)
            if not isinstance(text, str) or not text.isprintable():
                errors.append(f"{field.label} must be plain text on one line")
    if len(str(value(cfg, "Server.AdminPassword"))) < ADMIN_PASSWORD_MIN:
        errors.append(f"Admin password must be at least {ADMIN_PASSWORD_MIN} characters")
    if len(_tyres(cfg).encode()) > LEGAL_TYRES_MAX:
        errors.append(f"Allowed tyres must be at most {LEGAL_TYRES_MAX} characters")
    return errors


def _csp_errors(cfg: dict) -> list[str]:
    errors = []
    required = value(cfg, "Csp.Required")
    version = _int(value(cfg, "Csp.MinVersion")) if required else 0
    if required and version < CSP_TRACK_OPTIONS and any(
            value(cfg, f"Csp.{name}")
            for name in ("CarPhysics", "TrackPhysics", "HidePitCrew")):
        errors.append("Extended physics and hiding the pit crew need the oldest "
                      f"version allowed to be {CSP_TRACK_OPTIONS} or newer")
    length = _welcome_length(cfg)
    if length > WELCOME_LIMIT:
        errors.append("The welcome message and the extra options are too long together")
    elif length > WELCOME_MAX and version < CSP_LONG_WELCOME:
        errors.append(
            "The welcome message and the extra options are too long together: they "
            "would crash the game of players with an old Custom Shaders Patch or "
            f"none. Shorten them, or require version {CSP_LONG_WELCOME} or newer")
    return errors


def _field_errors(cfg: dict) -> list[str]:
    """Every number is one and within its limits, and every choice is on its list.
    The form's own limits only bind a browser."""
    errors = []
    checks = [(field.label, value(cfg, field.path), field.minimum, field.maximum,
               field.kind == "int")
              for field in FIELDS if field.kind in ("int", "number")]
    checks += [(f"{label.title()} of {car_id}", entry.get(key, 0), low, high, True)
               for car_id, entry in cfg.get("Cars", {}).items()
               for key, label, low, high in CAR_NUMBERS]
    for label, raw, low, high, whole in checks:
        try:
            number = float(raw)
        except (TypeError, ValueError, OverflowError):
            number = math.nan
        if isinstance(raw, bool) or not math.isfinite(number):
            errors.append(f"{label} must be a number")
        elif not low <= number <= high:
            errors.append(f"{label} must be between {low} and {high}")
        elif whole and not number.is_integer():
            errors.append(f"{label} must be a whole number")

    for field in FIELDS:
        if field.kind == "select" and value(cfg, field.path) not in dict(field.options):
            errors.append(f"{field.label} has an unknown value "
                          f"{value(cfg, field.path)!r}")
    for name, (_main, choices) in MORE_WEATHER.items():
        extra = value(cfg, f"Event.{name}")
        known = dict(choices)
        if not isinstance(extra, list) or any(str(one) not in known for one in extra):
            errors.append(f"Event.{name} has an unknown value {extra!r}")
    if _start_seconds(cfg) is None:
        errors.append(f"Time of day {value(cfg, 'Event.StartTime')!r} is not a "
                      "24-hour HH:MM time")
    if _int(value(cfg, "Event.WindMin")) > _int(value(cfg, "Event.WindMax")):
        errors.append("Wind from must not be more than Wind to")
    if _int(value(cfg, "Event.Ambient")) + _int(value(cfg, "Event.RoadOffset")) < 0:
        errors.append("The road must not be below 0 °C")
    return errors


def _start_seconds(cfg: dict) -> int | None:
    match = re.match(r"([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?\Z",
                     str(value(cfg, "Event.StartTime")))
    return int(match[1]) * 3600 + int(match[2]) * 60 if match else None


def _session_errors(cfg: dict) -> list[str]:
    enabled = _sessions(cfg)
    if not enabled:
        return ["At least one session must be on"]
    errors = []
    if "Race" in enabled and _int(value(cfg, "Sessions.Race.Laps")) <= 0 \
            and _int(value(cfg, "Sessions.Race.Minutes")) <= 0:
        errors.append("A race needs a number of laps or minutes")
    if "Practice" in enabled and len(enabled) > 1 \
            and _int(value(cfg, "Sessions.Practice.Minutes")) == 0:
        errors.append("Practice without an end never reaches the next session: give "
                      "it a number of minutes")
    if "Race" in enabled:
        opens, closes = (_int(value(cfg, f"Sessions.Race.{name}"))
                         for name in ("PitFrom", "PitTo"))
        length = _int(value(cfg, "Sessions.Race.Laps")) \
            or _int(value(cfg, "Sessions.Race.Minutes"))
        if closes < opens:
            errors.append("The pit window must not close before it opens")
        elif closes and length and opens >= length:
            errors.append("The pit window must open before the race ends")
    return errors


def _track_errors(cfg: dict, content: Content) -> tuple[Layout | None, list[str]]:
    track_id, layout_id = value(cfg, "Event.Track"), value(cfg, "Event.Layout")
    if not track_id:
        return None, ["A track must be selected"]
    if (track := content.track(track_id)) is None:
        return None, [_missing("Track", track_id)]
    if (layout := track.layout(layout_id)) is None:
        return None, [f"Track {track_id!r} has no layout {layout_id!r}"]
    return layout, []


def _missing(kind: str, content_id: str) -> str:
    return (f"{kind} {content_id!r} was not found. Stock content comes with the "
            f"{DISPLAY_NAME} server on the Steam page; a mod has to be uploaded on "
            "the Mods page")


def _car_errors(cfg: dict, content: Content, layout: Layout | None) -> list[str]:
    grid = slots(cfg)
    if not grid:
        return ["At least one car needs a slot"]
    errors = []
    for car_id, entry in grid.items():
        car = content.car(car_id)
        if car is None:
            errors.append(_missing("Car", car_id))
        elif car.data is None and not value(cfg, "Options.MissingCarChecksums"):
            errors.append(f"Car {car_id!r} has no data.acd, so players' copies of it "
                          "cannot be checked. Allow that under AssettoServer, or "
                          "give it no slots")
        if entry["Ai"] not in dict(AI_MODES):
            errors.append(f"Car {car_id!r} has an unknown AI mode {entry['Ai']!r}")
    total = sum(car["Slots"] for car in grid.values())
    if total > MAX_SLOTS:
        errors.append(f"{total} slots is more than a server can have ({MAX_SLOTS})")
    elif layout is not None and layout.pits and total > layout.pits:
        errors.append(f"{total} slots is more than this track's {layout.pits} pits")
    return errors


def _reserved_errors(cfg: dict) -> list[str]:
    errors = []
    for car_id, car in slots(cfg).items():
        errors += [f"{steam_id!r}, a reserved slot of {car_id!r}, is not a Steam ID: "
                   "those are 17 digits and start with 7656119"
                   for steam_id in car["Reserved"]
                   if not re.match(r"7656119\d{10}\Z", steam_id)]
        if len(car["Reserved"]) > car["Slots"]:
            errors.append(f"Car {car_id!r} has {car['Slots']} slots, fewer than the "
                          f"{len(car['Reserved'])} players they are reserved for")
        if car["Reserved"] and car["Ai"] == "fixed" and value(cfg, "Options.Ai"):
            errors.append(f"The slots of {car_id!r} are for traffic only, so none can "
                          "be reserved for a player")
    return errors


def _traffic_errors(cfg: dict, layout: Layout | None) -> list[str]:
    if not value(cfg, "Options.Ai"):
        return []
    errors = []
    if layout is not None and not layout.ai:
        errors.append("This track has no AI line, so it cannot have AI traffic")
    modes = {car["Ai"] for car in slots(cfg).values()}
    if modes and modes <= {"none"}:
        errors.append("AI traffic is on, but no car is marked for it")
    if modes == {"fixed"}:
        errors.append("Every slot is for traffic only, so nobody could join")
    return errors


def _ai_params_errors(cfg: dict) -> list[str]:
    """The server refuses the first two even when there is no traffic."""
    errors = []

    def get(name: str) -> int:
        return _int(value(cfg, f"{AI}.{name}"))

    if get("MinAiSafetyDistanceMeters") > get("MaxAiSafetyDistanceMeters"):
        errors.append("The smallest gap between traffic cars must not be more than the "
                      "largest")
    if get("MinSpawnDistancePoints") > get("MaxSpawnDistancePoints"):
        errors.append("New traffic cars appear from must not be more than up to")
    if get("MaxSpeedKph") + get("RightLaneOffsetKph") <= 0:
        errors.append("Traffic in right lanes would have no speed left")
    return errors


def _link_errors(cfg: dict) -> list[str]:
    return [f"The download link for {content_id!r} must start with http:// or https://"
            for _kind, content_id, link in _links(cfg)
            if not _is_link(link.get("Url"))]


def _is_link(url) -> bool:
    if not isinstance(url, str) or not url.isprintable() or " " in url:
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def _links(cfg: dict) -> list[tuple[str, str, dict]]:
    """(kind, id, link) for the content this config uses, where there is one. Links
    of content that is not in use are only kept for when it is again."""
    used = [("Tracks", value(cfg, "Event.Track")), *(("Cars", car) for car in slots(cfg))]
    return [(kind, content_id, link) for kind, content_id in used
            if (link := _object(_object(get_path(cfg, f"Downloads.{kind}"))
                                .get(content_id))).get("Url")]


# -- the server's files ----------------------------------------------------


def config_files(cfg: dict, content: Content) -> dict[str, str]:
    """What the server reads its configuration from: path in its cfg folder ->
    text."""
    files = {"server_cfg.ini": _ini(_server_cfg(cfg)),
             "entry_list.ini": _ini(_entry_list(cfg, content)),
             "extra_cfg.yml": _extra_cfg(cfg)}
    if message := str(value(cfg, "Server.WelcomeMessage")).strip():
        # Tabs are how CSP's options are told from the message they are hidden in.
        files["welcome.txt"] = message.replace("\t", " ")
    if options := str(value(cfg, "Csp.ExtraOptions")).strip():
        files["csp_extra_options.ini"] = options + "\n"
    if links := _content_links(cfg):
        files["cm_content/content.json"] = json.dumps(links, indent=2,
                                                      ensure_ascii=False)
    return files


def _server_cfg(cfg: dict) -> dict[str, dict]:
    def get(path: str):
        return value(cfg, path)

    grid = slots(cfg)
    # The game's own scale: 0 at 13:00, and 16 degrees an hour.
    sun_angle = 16 * ((_start_seconds(cfg) or 0) - 13 * 3600) / 3600
    laps = _int(get("Sessions.Race.Laps"))
    tyres = _tyres(cfg)

    sections = {
        "SERVER": {
            "NAME": get("Server.Name"),
            "CARS": ";".join(grid),
            "TRACK": _csp_track_prefix(cfg) + str(get("Event.Track")),
            "CONFIG_TRACK": get("Event.Layout"),
            "SUN_ANGLE": sun_angle,
            "PASSWORD": get("Server.Password"),
            "ADMIN_PASSWORD": get("Server.AdminPassword"),
            "UDP_PORT": get("Server.UdpPort"),
            "TCP_PORT": get("Server.TcpPort"),
            "HTTP_PORT": get("Server.HttpPort"),
            "MAX_CLIENTS": sum(car["Slots"] for car in grid.values()),
            "REGISTER_TO_LOBBY": bool(get("Server.RegisterToLobby")),
            "CLIENT_SEND_INTERVAL_HZ": 20,
            "LOOP_MODE": True,
            "TIME_OF_DAY_MULT": get("Event.TimeMultiplier"),
            "ABS_ALLOWED": get("Realism.Abs"),
            "TC_ALLOWED": get("Realism.TractionControl"),
            "STABILITY_ALLOWED": bool(get("Realism.Stability")),
            "AUTOCLUTCH_ALLOWED": bool(get("Realism.AutoClutch")),
            "TYRE_BLANKETS_ALLOWED": bool(get("Realism.TyreBlankets")),
            "FORCE_VIRTUAL_MIRROR": bool(get("Realism.VirtualMirror")),
            "FUEL_RATE": get("Realism.Fuel"),
            "TYRE_WEAR_RATE": get("Realism.TyreWear"),
            "DAMAGE_MULTIPLIER": get("Realism.Damage"),
            "ALLOWED_TYRES_OUT": get("Realism.TyresOut"),
            "START_RULE": get("Realism.JumpStart"),
            "RACE_OVER_TIME": get("Sessions.Race.OverTime"),
            "RESULT_SCREEN_TIME": get("Sessions.Race.ResultScreen"),
            "RACE_PIT_WINDOW_START": get("Sessions.Race.PitFrom"),
            "RACE_PIT_WINDOW_END": get("Sessions.Race.PitTo"),
            "RACE_EXTRA_LAP": bool(get("Sessions.Race.ExtraLap")) and not laps,
            "RACE_GAS_PENALTY_DISABLED": bool(get("Realism.NoCutPenalty")),
            "MAX_BALLAST_KG": max((car["Ballast"] for car in grid.values()), default=0),
            **({"LEGAL_TYRES": tyres} if tyres else {}),
            # A path as the container sees it. The server reads this one from its
            # working directory, not from beside this file as it does the others.
            **({"WELCOME_MESSAGE": f"{CONFIG_MOUNT}/welcome.txt"}
               if str(get("Server.WelcomeMessage")).strip() else {}),
        },
        # The server keeps the grip at what a session starts with.
        "DYNAMIC_TRACK": {"SESSION_START": get("Event.Grip")},
    }
    # The server picks one of these when it starts, and its numbers around the base
    # ones. It takes a variation as the whole width, not as so much either way.
    for number, weather in enumerate(_weathers(cfg)):
        sections[f"WEATHER_{number}"] = {
            "GRAPHICS": (f"3_clear_type={weather}" if get("Event.WeatherFx")
                         else weather),
            "BASE_TEMPERATURE_AMBIENT": get("Event.Ambient"),
            "BASE_TEMPERATURE_ROAD": get("Event.RoadOffset"),
            "VARIATION_AMBIENT": 2 * _int(get("Event.AmbientVariation")),
            "VARIATION_ROAD": 2 * _int(get("Event.RoadVariation")),
            "WIND_BASE_SPEED_MIN": get("Event.WindMin"),
            "WIND_BASE_SPEED_MAX": get("Event.WindMax"),
            "WIND_BASE_DIRECTION": get("Event.WindDirection"),
            "WIND_VARIATION_DIRECTION": 2 * _int(get("Event.WindVariation")),
        }

    # A session exists when its section does.
    enabled = _sessions(cfg)
    if "Practice" in enabled:
        minutes = _int(get("Sessions.Practice.Minutes"))
        sections["PRACTICE"] = {"NAME": "Practice", "TIME": minutes or 60,
                                "INFINITE": not minutes, "IS_OPEN": True}
    if "Qualify" in enabled:
        sections["QUALIFY"] = {"NAME": "Qualifying", "IS_OPEN": True,
                               "TIME": get("Sessions.Qualify.Minutes")}
    if "Race" in enabled:
        sections["RACE"] = {
            "NAME": "Race", "LAPS": laps,
            # Laps win: a race with both is one of laps to the server too.
            "TIME": 0 if laps else get("Sessions.Race.Minutes"),
            "WAIT_TIME": get("Sessions.Race.Wait"),
            "IS_OPEN": bool(get("Sessions.Race.Open"))}
    return sections


def _entry_list(cfg: dict, content: Content) -> dict[str, dict]:
    """One [CAR_n] per slot. The server stops at the first missing number, so they
    are contiguous. Each car's skins are dealt out in turn, and its first slots are
    the reserved ones: players get the first free slot they may have, and one with a
    reservation should not take a slot that is open to all."""
    entries: dict[str, dict] = {}
    traffic = value(cfg, "Options.Ai")
    for car_id, entry in slots(cfg).items():
        car = content.car(car_id)
        skins = car.skins if car else ()
        # Capped, as this is also written for a config that validate() refuses.
        for number in range(min(entry["Slots"], MAX_SLOTS)):
            entries[f"CAR_{len(entries)}"] = {
                "MODEL": car_id,
                "SKIN": skins[number % len(skins)] if skins else "",
                "BALLAST": entry["Ballast"],
                "RESTRICTOR": entry["Restrictor"],
                **({"GUID": entry["Reserved"][number]}
                   if number < len(entry["Reserved"]) else {}),
                **({"AI": entry["Ai"]} if traffic else {}),
            }
    return entries


def _ini(sections: dict[str, dict]) -> str:
    return "\n".join(
        "\n".join([f"[{name}]", *(f"{key}={_ini_value(raw)}"
                                  for key, raw in values.items()), ""])
        for name, values in sections.items())


def _ini_value(raw) -> str:
    if isinstance(raw, bool):
        return "1" if raw else "0"
    if isinstance(raw, float):
        return f"{round(raw, 4):g}"
    # validate() refuses line breaks. This makes sure of it: one would let a name
    # or a password write settings of its own.
    return "".join(char if char.isprintable() else " " for char in str(raw)).strip()


def _extra_cfg(cfg: dict) -> str:
    """AssettoServer's own settings. JSON is YAML too, so this needs no library for
    it. What was added by hand under Extra is kept, unless the form sets it; each
    plugin's configuration is a tagged document of its own."""
    extra = deepcopy(cfg.get("Extra") or {})
    extra.update({
        "UseSteamAuth": bool(value(cfg, "Options.SteamAuth")),
        # Without it Content Manager gets neither the description nor the links.
        "EnableServerDetails": True,
        "ServerDescription": str(value(cfg, "Server.Description")),
        "EnableWeatherFx": bool(value(cfg, "Event.WeatherFx")),
        "EnableAi": bool(value(cfg, "Options.Ai")),
        "AiParams": {**DEFAULTS["Extra"]["AiParams"], **_object(extra.get("AiParams")),
                     "MaxPlayerCount": _int(value(cfg, "Options.AiMaxPlayers"))},
        "IgnoreConfigurationErrors": {
            **_object(extra.get("IgnoreConfigurationErrors")),
            "MissingCarChecksums": bool(value(cfg, "Options.MissingCarChecksums")),
            "MissingTrackParams": bool(value(cfg, "Options.MissingTrackParams"))},
    })
    documents = [json.dumps(extra, indent=2, ensure_ascii=False)]
    documents += [f"---\n!{name}\n{json.dumps(settings, indent=2, ensure_ascii=False)}"
                  for name, settings in (cfg.get("Plugins") or {}).items()]
    return "\n".join(documents) + "\n"


def _content_links(cfg: dict) -> dict:
    """Content Manager's content.json: where a player can download what they lack.
    Only content with a link is listed. CM takes one without for a file the server
    itself hosts, which this one does not, and the download would fail."""
    links: dict = {}
    for kind, content_id, link in _links(cfg):
        entry = {"url": link["Url"]}
        if link.get("Version"):
            entry["version"] = str(link["Version"])
        if kind == "Tracks":
            links["track"] = entry
        else:
            links.setdefault("cars", {})[content_id] = entry
    return links


def place_files(directory: Path, cfg: dict, game_dir: Path, mods_dir: Path) -> None:
    """Build what the server's container is shown, in `generated`: its config, and
    copies of the few content files it reads.

    Copies, never links: the container's user must not be handed the store's own
    files. Missing content is left out, since validate() reports it. Rebuilt from
    scratch each time, and swapped in whole.
    """
    content = ac_content.available(game_dir, mods_dir)
    target = directory / "generated"
    staging = directory / "generated.tmp"
    shutil.rmtree(staging, ignore_errors=True)
    for name in ("cfg", "content", "system"):
        (staging / name).mkdir(parents=True)

    for name, text in config_files(cfg, content).items():
        path = staging / "cfg" / name
        path.parent.mkdir(exist_ok=True)
        # The server reads an INI file without a byte order mark as ASCII.
        path.write_text(text, encoding="utf-8-sig" if path.suffix == ".ini" else "utf-8")
    for where, source in _content_files(cfg, content, game_dir).items():
        path = staging / where
        path.parent.mkdir(parents=True, exist_ok=True)
        if where.startswith(f"{CSP_TRACKS}/") and path.name == "surfaces.ini":
            # As Content Manager does: what the patch loads for such a track differs
            # by this, and players' copies are compared with the server's.
            path.write_bytes(source.read_bytes().replace(b"[SURFACE_0]",
                                                         b"[CSPFACE_0]"))
        else:
            shutil.copyfile(source, path)

    shutil.rmtree(target, ignore_errors=True)
    staging.replace(target)


def _content_files(cfg: dict, content: Content, game_dir: Path) -> dict[str, Path]:
    files = {}
    surfaces = game_dir / "system" / "data" / "surfaces.ini"
    if surfaces.is_file():
        files["system/data/surfaces.ini"] = surfaces
    for car_id in slots(cfg):
        if (car := content.car(car_id)) and car.data:
            files[f"content/cars/{car_id}/data.acd"] = car.data
    track = content.track(value(cfg, "Event.Track"))
    layout = value(cfg, "Event.Layout")
    # Only a layout the track has: its name becomes part of paths, and an imported
    # config gets here without having been through validate().
    if track is not None and track.layout(layout) is not None:
        found = ac_content.track_files(track.path, layout)
        if value(cfg, "Options.Ai"):
            found |= ac_content.ai_files(track.path, layout)
        # The server resolves `csp/<version>/../<track>` to `csp/<track>`. Content
        # Manager puts only surfaces.ini there, so the models are not compared.
        base = "content/tracks"
        if value(cfg, "Csp.Required"):
            base = CSP_TRACKS
            found = {where: path for where, path in found.items()
                     if not PurePosixPath(where).name.startswith("models")}
        files |= {f"{base}/{track.id}/{where}": path for where, path in found.items()}
    return files


def server_paths(directory: Path) -> Iterable[Path]:
    # Only the folder itself. What is in it is the server's, which could have put a
    # link there, and a chown would follow it.
    return [directory / "server"]


# -- container -------------------------------------------------------------


def image(settings: Settings) -> str:
    return settings.ac_server_image


def container(settings: Settings, instance_id: str, host_library: str) -> ContainerSpec:
    """The server sees its generated files, read-only, and one folder to write in.
    Neither the Steam library nor instance.json is there."""
    base = settings.host_instance_dir(instance_id)
    return ContainerSpec(
        volumes={
            f"{base}/server": {"bind": "/data", "mode": "rw"},
            f"{base}/generated/cfg": {"bind": CONFIG_MOUNT, "mode": "ro"},
            f"{base}/generated/content": {"bind": "/data/content", "mode": "ro"},
            f"{base}/generated/system": {"bind": "/data/system", "mode": "ro"},
        },
        user=f"{settings.server_uid}:{settings.server_uid}")


def stale(attrs: dict) -> str | None:
    return None


# -- content and the edit form ---------------------------------------------


def mods_dir(settings: Settings) -> Path:
    return settings.ac_mods_dir


def catalog(game_dir: Path, mods_dir: Path | None = None) -> dict:
    content = ac_content.available(game_dir, mods_dir)
    return {"cars": content.cars, "tracks": content.tracks}


def edit_context(cfg: dict, content: dict) -> dict:
    """Template context for this game's part of the edit form."""
    grid = cfg.get("Cars") or {}
    known = {car.id for car in content["cars"]}
    # A selected car that is gone is still listed, or it could not be deselected.
    lost = [Car(id=car_id, name=car_id, path=Path()) for car_id in grid
            if car_id not in known]

    def rows(kind: str, items: Iterable[Car | Track]) -> list[dict]:
        saved = _object(get_path(cfg, f"Downloads.{kind}"))
        links = {item.id: _object(saved.get(item.id)) for item in items}
        return [{"kind": kind, "id": item.id, "name": item.name,
                 "url": links[item.id].get("Url", ""),
                 # The mod's own version, until a link is saved with another.
                 "version": links[item.id].get("Version", item.version)}
                for item in items if item.package]

    return {
        "fields": FIELDS,
        "field": {one.path: one for one in FIELDS},
        "value": lambda path: value(cfg, path),
        "cars": lost + list(content["cars"]),
        "lost_cars": {car.id for car in lost},
        "car_state": {car_id: entry for car_id, entry in grid.items()
                      if isinstance(entry, dict)},
        "reserved": {car_id: ", ".join(_steam_ids(_object(entry).get("Reserved")))
                     for car_id, entry in grid.items()},
        "ai_modes": AI_MODES,
        "more_weather": [
            (name, choices, name == "MoreWeatherFx",
             [str(one) for one in picked] if isinstance(picked, list) else [])
            for name, (_main, choices) in MORE_WEATHER.items()
            for picked in [value(cfg, f"Event.{name}")]],
        "traffic_presets": TRAFFIC_PRESETS,
        "traffic_preset": traffic_preset(cfg),
        "traffic_tuned": any(value(cfg, one.path) != get_path(DEFAULTS, one.path)
                             for one in FIELDS if one.section == "TrafficMore"),
        "tracks": content["tracks"],
        "layout_label": layout_label,
        "track": value(cfg, "Event.Track"),
        "layout": value(cfg, "Event.Layout"),
        "downloads": rows("Tracks", content["tracks"]) + rows("Cars", content["cars"]),
    }


def layout_label(track: Track, layout: Layout) -> str:
    """A layout's name with its track's, unless it already says it."""
    if not layout.id or layout.name.lower().startswith(track.name.lower()):
        return layout.name
    return f"{track.name}: {layout.name}"


def preview(cfg: dict, game_dir: Path | None, mods_dir: Path | None = None) -> str:
    """The files this config makes, as text for a human."""
    files = config_files(cfg, ac_content.available(game_dir, mods_dir))
    return "\n\n".join(f"=== {name} ===\n{text.rstrip()}"
                       for name, text in files.items()) + "\n"
