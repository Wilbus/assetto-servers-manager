"""Assetto Corsa EVO dedicated server adapter.

The config document is the launcher's own `server_launcher.json`, kept in its
native shape so the stock ServerLauncher.exe can still open an instance directory.
Turning it into a command line is `acevo_args`, which is byte-for-byte verified
against launcher-produced output (tests/test_acevo_args.py).
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import acevo_args

from .base import Field, GameAdapter, PortSpec, register

HERE = Path(__file__).resolve().parent
SEED = HERE / "default_server_launcher.json"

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
# Only these two game types have a shipped event list, so only these two are
# offerable for a dedicated server. See GAME_TYPE_SESSIONS in acevo_args.
GAME_TYPES = [
    ("GameModeType_PRACTICE", "Practice"),
    ("GameModeType_RACE_WEEKEND", "Race weekend"),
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

# Which events file backs which game type.
EVENTS_FILE = {
    "GameModeType_PRACTICE": "events_practice.json",
    "GameModeType_RACE_WEEKEND": "events_race_weekend.json",
}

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


def _get(cfg: dict, path: str):
    node = cfg
    for part in path.split("."):
        node = node.get(part, {})
    return node if node != {} else None


def _set(cfg: dict, path: str, value) -> None:
    parts = path.split(".")
    node = cfg
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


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

    def catalog(self, game_dir: Path) -> dict:
        """Cars and per-mode event lists, straight from the installed game files."""
        cars = _load_game_file(game_dir, "cars.json").get("cars", [])
        events = {
            game_type: _load_game_file(game_dir, filename).get("events", [])
            for game_type, filename in EVENTS_FILE.items()
        }
        return {"cars": cars, "events": events}

    def events_for(self, game_dir: Path, game_type: str) -> list[dict]:
        return self.catalog(game_dir)["events"].get(game_type, [])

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
                  help="Changing this changes the available tracks and sessions."),
            Field("Event.SelectedWeatherTypeValue", "Weather", "select", "Event",
                  options=WEATHER_TYPES),
            Field("Event.SelectedWeatherBehaviorValue", "Weather behaviour", "select",
                  "Event", options=WEATHER_BEHAVIOURS),
            Field("Event.SelectedInitialGripValue", "Initial grip", "select", "Event",
                  options=INITIAL_GRIP),
        ]

    def apply_form(self, cfg: dict, form: dict[str, list[str]]) -> dict:
        def first(name: str) -> str | None:
            values = form.get(name)
            return values[0] if values else None

        for field in self.fields():
            raw = first(field.path)
            if field.kind == "bool":
                _set(cfg, field.path, raw is not None)
            elif raw is None:
                continue
            elif field.kind == "int":
                _set(cfg, field.path, int(raw))
            else:
                _set(cfg, field.path, raw)

        if (track := first("Event.SelectedTrackValue")) is not None:
            _set(cfg, "Event.SelectedTrackValue", track)

        self._apply_sessions(cfg, form)
        self._apply_cars(cfg, form)
        return cfg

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
            block["forceTimeDuration"] = (
                f"Sessions.{key}.forceTimeDuration" in form)
            # IsVisible is the launcher's own UI state; mirror what we emit so the
            # stock launcher opens the file showing the same session set.
            block["IsVisible"] = key in emitted

    def _apply_cars(self, cfg: dict, form: dict[str, list[str]]) -> None:
        selected = set(form.get("cars", []))
        # An edit form that never rendered the car table must not clear the grid.
        if "cars_present" not in form:
            return
        for car in cfg.get("Event", {}).get("Cars", []):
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

    def validate(self, cfg: dict, game_dir: Path | None) -> list[str]:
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

        if not any(c.get("is_selected") for c in event.get("Cars", [])):
            errors.append("At least one car must be selected")

        if game_dir is not None:
            if not (game_dir / self.executable).is_file():
                errors.append(
                    f"{self.executable} not found in {game_dir} — install the game "
                    "into this library first")
            elif game_type in EVENTS_FILE and len(track.split("|")) == 4:
                known = {self.track_value(e)
                         for e in self.events_for(game_dir, game_type)}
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
            acevo_args.build_documents(cfg)
        except Exception as exc:  # noqa: BLE001 - any failure is a config problem
            errors.append(f"Could not build launch arguments: {exc}")

        return errors

    def _pit_slots(self, game_dir: Path, game_type: str, track: str) -> int | None:
        for event in self.events_for(game_dir, game_type):
            if self.track_value(event) == track:
                return int(event.get("max_pit_slot", 0)) or None
        return None

    def summary(self, cfg: dict) -> dict[str, str]:
        server = cfg.get("Server", {})
        event = cfg.get("Event", {})
        track = (event.get("SelectedTrackValue") or "").split("|")
        cars = sum(1 for c in event.get("Cars", []) if c.get("is_selected"))
        return {
            "Track": f"{track[0]} ({track[1]})" if len(track) == 4 else "—",
            "Mode": dict(GAME_TYPES).get(
                event.get("SelectedSessionTypeValue", ""), "—"),
            "Cars": str(cars),
            "Slots": str(server.get("MaxPlayers", "—")),
        }


adapter: GameAdapter = register(AcEvoAdapter())
