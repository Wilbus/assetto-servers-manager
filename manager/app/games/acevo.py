"""Assetto Corsa EVO dedicated server adapter.

The config document is the launcher's own `server_launcher.json`, kept in its
native shape so the stock ServerLauncher.exe can still open an instance directory.
Turning it into a command line is `acevo_args`, which is byte-for-byte verified
against launcher-produced output (tests/test_acevo_args.py).
"""

from __future__ import annotations

import json
import urllib.request
from functools import lru_cache
from pathlib import Path

import acevo_args

from ..mods import iter_packages
from ..util.dotpath import set_path
from . import kspkg
from .acevo_log import CAR_LOG_LEVELS, AcEvoRoster
from .base import Field, GameAdapter, PortSpec, register

HERE = Path(__file__).resolve().parent
SEED = HERE / "default_server_launcher.json"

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
# edited through the "Freeroam" section of fields() instead.
SESSION_KEYS = ["PracticeSession", "QualifyingSession", "WarmupSession", "RaceSession"]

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
    the note on the mods folder in the README. The name is what matters, because it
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


class AcEvoAdapter:
    key = "acevo"
    display_name = "Assetto Corsa EVO"
    app_id = 4564210
    install_dir = "Assetto Corsa EVO Dedicated Server"
    executable = "AssettoCorsaEVOServer.exe"
    image = "acevo-server:latest"
    config_filename = "server_launcher.json"

    # -- config ---------------------------------------------------------------

    def default_config(self) -> dict:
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

    def catalog(self, game_dir: Path, mods_dir: Path | None = None) -> dict:
        """Cars and per-mode event lists from the installed game, plus any mods.

        Mods come from the *central store*, not from what this instance currently
        uses: the point of the car table is to offer everything installed so a car
        can be added to the grid.
        """
        cars = list(_load_game_file(game_dir, "cars.json").get("cars", []))
        seen = {car.get("name") for car in cars}
        for package in iter_packages(mods_dir) if mods_dir else []:
            for car in self.mod_cars(package.path):
                if car["name"] in seen:
                    continue  # a mod must not shadow a stock car, or another mod
                seen.add(car["name"])
                cars.append({**car, "mod_package": package.name})

        events = {
            game_type: _load_game_file(game_dir, filename).get("events", [])
            for game_type, filename in EVENTS_FILE.items()
        }
        return {"cars": cars, "events": events}

    def mod_cars(self, package_dir: Path) -> list[dict]:
        cars: list[dict] = []
        for path in sorted(package_dir.rglob("*.json")):
            try:
                doc = _read_json(str(path), path.stat().st_mtime)
            except (OSError, ValueError):
                continue  # an unreadable file must not break the whole car table
            cars.extend(_mod_cars_from(doc))
        return cars

    def describe_packfile(self, package_dir: Path) -> dict:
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

    @staticmethod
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

    def mod_car_names(self, mods_dir: Path | None) -> set[str]:
        """Every car name the store can currently supply."""
        return {car["name"]
                for package in (iter_packages(mods_dir) if mods_dir else [])
                for car in self.mod_cars(package.path)}

    def events_for(self, game_dir: Path, game_type: str) -> list[dict]:
        filename = EVENTS_FILE.get(game_type)
        if filename is None:
            return []
        return _load_game_file(game_dir, filename).get("events", [])

    @staticmethod
    def track_value(event: dict) -> str:
        """The pipe-packed string the season definition expects."""
        return "|".join(str(event[k]) for k in
                        ("track", "layout", "event_name", "track_length"))

    # -- form ----------------------------------------------------------------

    def fields(self) -> list[Field]:
        return [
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

    def apply_form(self, cfg: dict, form: dict[str, list[str]]) -> dict:
        def first(name: str) -> str | None:
            values = form.get(name)
            return values[0] if values else None

        # The launcher had no FreeroamSession before the mode existed, so a config
        # written back then has nothing to switch to until it is filled in.
        sessions = cfg.setdefault("Sessions", {})
        if "FreeroamSession" not in sessions:
            sessions["FreeroamSession"] = \
                self.default_config()["Sessions"]["FreeroamSession"]

        # An unticked checkbox is indistinguishable from one that was never
        # rendered, so a form saved in another mode must not touch these.
        freeroam_shown = "freeroam_present" in form

        # Saved levels mean the same after this, and are stamped with the current
        # defaults' version (see acevo_args.LOG_LEVELS_VERSION).
        acevo_args.upgrade_log_levels(cfg)

        for field in self.fields():
            if field.section == "Freeroam" and not freeroam_shown:
                continue
            raw = first(field.path)
            if (channel := LOG_FIELDS.get(field.path)) is not None:
                if raw is not None:
                    self._apply_log_level(cfg["Debug"], channel, raw)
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

        self._apply_sessions(cfg, form)
        self._apply_cars(cfg, form)
        return cfg

    @staticmethod
    def _apply_log_level(debug: dict, channel: str, level: str) -> None:
        """A channel left at its default stores nothing, so it follows the default
        if a later version changes it."""
        key = acevo_args.log_level_key(channel)
        if level == acevo_args.default_level(channel):
            debug.pop(key, None)
        else:
            debug[key] = level

    def _apply_sessions(self, cfg: dict, form: dict[str, list[str]]) -> None:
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

    def _apply_cars(self, cfg: dict, form: dict[str, list[str]]) -> None:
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

    def ports(self, cfg: dict) -> list[PortSpec]:
        server = cfg.get("Server", {})
        specs = [
            PortSpec(int(server.get("TcpPort", 0)), "tcp", "game"),
            PortSpec(int(server.get("UdpPort", 0)), "udp", "game"),
            PortSpec(int(server.get("HttpPort", 0)), "tcp", "http"),
        ]
        # TCP and UDP commonly share a number; dedupe on port+protocol.
        seen, unique = set(), []
        for spec in specs:
            if spec.port and spec.key not in seen:
                seen.add(spec.key)
                unique.append(spec)
        return unique

    def container_env(self, cfg: dict, game_dir: str) -> dict[str, str]:
        return {
            "GAME_DIR": game_dir,
            "GAME_EXE": self.executable,
            "CONFIG": f"/config/{self.config_filename}",
        }

    def validate(self, cfg: dict, game_dir: Path | None,
                 mods_dir: Path | None = None) -> list[str]:
        errors: list[str] = []
        server = cfg.get("Server", {})
        event = cfg.get("Event", {})

        if not str(server.get("ServerName", "")).strip():
            errors.append("Server name must not be empty")

        for label in ("TcpPort", "UdpPort", "HttpPort"):
            try:
                port = int(server.get(label, 0))
            except (TypeError, ValueError):
                errors.append(f"{label} must be a number")
                continue
            if not 1024 <= port <= 65535:
                errors.append(f"{label} must be between 1024 and 65535")

        game_type = event.get("SelectedSessionTypeValue")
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

        if not self.selected_cars(cfg):
            errors.append("At least one car must be selected")

        # A mod car whose package has been deleted stays selected in the config and
        # would still be advertised in allowed_cars_list_full -- a server offering a
        # car no client can load. The car table cannot show the problem, because it
        # renders from the store, so say it here.
        available = self.mod_car_names(mods_dir)
        for car in event.get("Cars", []):
            if car.get("is_selected") and car.get("is_mod") and \
                    car.get("name") not in available:
                errors.append(
                    f"Selected mod car {car.get('name')!r} is not in the mods "
                    "folder — upload it again or deselect it")

        if game_dir is not None:
            if not (game_dir / self.executable).is_file():
                errors.append(
                    f"{self.executable} not found in {game_dir} — install the game "
                    "into this library first")
            elif game_type in EVENTS_FILE and len(track.split("|")) == 4:
                events = {self.track_value(e): e
                          for e in self.events_for(game_dir, game_type)}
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
                cap = self._pit_slots(game_dir, game_type, track)
                if cap and int(server.get("MaxPlayers", 0)) > cap:
                    errors.append(
                        f"Max players {server.get('MaxPlayers')} exceeds this "
                        f"track's {cap} pit slots")

        # Surface encoder failures here rather than at container start.
        try:
            acevo_args.build_documents(cfg, game_dir)
        except Exception as exc:  # noqa: BLE001 - any failure is a config problem
            errors.append(f"Could not build launch arguments: {exc}")

        return errors

    def _pit_slots(self, game_dir: Path, game_type: str, track: str) -> int | None:
        for event in self.events_for(game_dir, game_type):
            if self.track_value(event) == track:
                return int(event.get("max_pit_slot", 0)) or None
        return None

    def summary(self, cfg: dict) -> dict[str, str]:
        event = cfg.get("Event", {})
        track = (event.get("SelectedTrackValue") or "").split("|")
        return {
            "Track": f"{track[0]} ({track[1]})" if len(track) == 4 else "—",
            "Mode": dict(GAME_TYPES).get(
                event.get("SelectedSessionTypeValue", ""), "—"),
            "Cars": str(len(self.selected_cars(cfg))),
        }

    def selected_cars(self, cfg: dict) -> set[str]:
        return {car.get("name") for car in cfg.get("Event", {}).get("Cars", [])
                if car.get("is_selected")}

    def max_players(self, cfg: dict) -> int | None:
        try:
            return int(cfg.get("Server", {}).get("MaxPlayers")) or None
        except (TypeError, ValueError):
            return None

    def query_players(self, host: str, cfg: dict,
                      timeout: float = 1.0) -> int | None:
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
        except (OSError, ValueError):
            return None  # starting up, crashed, or not this game on that port
        clients = doc.get("clients") if isinstance(doc, dict) else None
        if isinstance(clients, bool) or not isinstance(clients, int) or clients < 0:
            return None
        return clients

    def new_roster(self) -> AcEvoRoster:
        return AcEvoRoster()

    def has_laps(self, cfg: dict) -> bool:
        """Whether this config's sessions are timed laps. Freeroam is not, so the
        Players list leaves its lap columns out."""
        return cfg.get("Event", {}).get("SelectedSessionTypeValue") != FREEROAM

    def cars_advice(self, cfg: dict) -> str:
        if acevo_args.log_levels(cfg)["messages"] in CAR_LOG_LEVELS:
            return ("This server was started without the messages log level at "
                    "Debug, so it does not report cars. Its saved settings have it: "
                    "Restart to apply them.")
        return ("Cars are only reported when the messages log level is Debug (or "
                "Trace). Change it in this server's settings, then Restart.")

    # -- edit form -----------------------------------------------------------

    def edit_context(self, cfg: dict, catalog: dict) -> dict:
        game_type = cfg.get("Event", {}).get("SelectedSessionTypeValue", "")
        events = catalog["events"].get(game_type, [])
        emitted = acevo_args.GAME_TYPE_SESSIONS.get(game_type, [])
        freeroam = "FreeroamSession" in emitted
        # Spawns belong to the selected track; right after a mode switch the saved
        # track is still the old mode's, and the browser will preselect the first.
        track = cfg.get("Event", {}).get("SelectedTrackValue")
        current = next((e for e in events if self.track_value(e) == track),
                       events[0] if events else {})
        levels = acevo_args.log_levels(cfg)
        return {
            "fields": self.fields(),
            # The level each channel runs at, which is what its select shows: an
            # unknown or outdated value in the file is not one the server uses.
            "shown_values": {path: levels[channel]
                             for path, channel in LOG_FIELDS.items()},
            "track_value": self.track_value,
            "session_keys": SESSION_KEYS,
            "sections": ["Server", "Event"] + (["Freeroam"] if freeroam else []),
            "freeroam": freeroam,
            "spawns": current.get("spawns", []),
            "events": events,
            "emitted_sessions": emitted,
            "cars": catalog["cars"],
            "car_state": {c.get("name"): c
                          for c in cfg.get("Event", {}).get("Cars", [])},
        }

    def preview(self, cfg: dict, game_dir: Path | None) -> str:
        try:
            docs = acevo_args.build_documents(cfg, game_dir)
        except Exception as exc:  # noqa: BLE001 - shown to the user as-is
            return f"Could not build launch arguments:\n{exc}"
        return "\n\n".join(
            f"=== -{name} ===\n{json.dumps(doc, indent=2, ensure_ascii=False)}"
            for name, doc in docs.items())


adapter: GameAdapter = register(AcEvoAdapter())
