"""Helpers shared by the test modules (plain functions, not fixtures)."""

from __future__ import annotations

import html
import io
import json
import os
import socket
import time
import zipfile
from pathlib import Path

from app.config import Settings
from app.games import ac, acevo
from app.util.dotpath import get_path

TESTS = Path(__file__).resolve().parent
FIXTURES = TESTS / "fixtures"
FIXTURE_GAME = FIXTURES / "game"
FIXTURE_AC_GAME = FIXTURES / "ac_game"
PASSWORD = "hunter2"


def make_settings(root: Path, **overrides) -> Settings:
    """Settings for a throwaway data dir, with both fixture games "installed" in a
    library under it (symlinks, so nothing is copied)."""
    library = root / "library"
    for game, fixture in ((acevo, FIXTURE_GAME), (ac, FIXTURE_AC_GAME)):
        game_dir = game.game_dir_in(library)
        game_dir.parent.mkdir(parents=True, exist_ok=True)
        if not game_dir.exists():
            game_dir.symlink_to(fixture, target_is_directory=True)
    (root / "data" / "instances").mkdir(parents=True, exist_ok=True)
    values = dict(
        data_dir=root / "data", library_dir=library,
        host_data_dir=str(root / "data"), host_library_dir=str(library),
        admin_password=PASSWORD, session_secret="test-secret-not-random",
        session_max_age=3600, steam_user="", steam_pass="",
        server_image="acevo-server:latest", container_prefix="acevo", server_uid=os.getuid(),
        game_host="127.0.0.1",
    )
    values.update(overrides)
    return Settings(**values)


def unescaped(response) -> str:
    """A page's text as a reader sees it: messages quote names ('First'), which
    the template escapes."""
    return html.unescape(response.text)


def login(client) -> None:
    r = client.post("/login", data={"password": PASSWORD})
    assert r.status_code == 303, r.status_code


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def parse_sse(lines) -> list[tuple[str, str | None]]:
    """Turn an iterator of SSE lines into (event, data) tuples.

    Mirrors EventSource: a frame with no `data:` field is dropped, not
    dispatched, so a server event that a browser would never see is not seen
    here either.
    """
    frames, event, data = [], None, None
    for raw in lines:
        line = raw.rstrip("\r")
        if not line:
            if data is not None:
                frames.append((event or "message", data))
            event = data = None
        elif line.startswith(":"):
            continue  # heartbeat comment
        elif line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            # One leading space after "data:" is part of the wire format, not data.
            chunk = line[len("data:"):].removeprefix(" ")
            data = chunk if data is None else data + "\n" + chunk
    return frames


def edit_form(track_event: dict, **overrides) -> dict:
    """A complete, valid practice-mode edit form, as the browser would post it."""
    form = {
        "cars_present": "1",
        "display_name": "COTA Practice",
        "Server.ServerName": "COTA for the poors",
        "Server.MaxPlayers": "30",
        "Server.SelectedServerTypeValue": "MultiplayerServerListSessionType_RANKED",
        "Server.SelectedTuningTypeValue": "TuningAllowed",
        "Server.TcpPort": "9750", "Server.UdpPort": "9750", "Server.HttpPort": "8750",
        "Server.AdminPassword": "secret", "Server.DriverPassword": "",
        "Server.SpectatorPassword": "",
        "Event.SelectedSessionTypeValue": "GameModeType_PRACTICE",
        "Event.SelectedWeatherTypeValue": "GameModeSelectionWeatherType_SCATTERED_CLOUDS",
        "Event.SelectedWeatherBehaviorValue": "GameModeSelectionWeatherBehaviour_STATIC",
        "Event.SelectedInitialGripValue": "InitialGrip_GREEN",
        "Event.SelectedTrackValue": acevo.track_value(track_event),
        "Sessions.PracticeSession.Length": "21600",
        "Sessions.PracticeSession.Hour": "10",
        "Sessions.PracticeSession.Minute": "0",
        "Sessions.PracticeSession.TimeMultiplier": "1",
        "Sessions.PracticeSession.MaxWaitToBox": "10",
        "Sessions.PracticeSession.OvertimeWaitingNextSession": "10",
        "Sessions.PracticeSession.forceTimeDuration": "on",
        "cars": ["preset_695b_mech_1", "preset_gtam_mech_1"],
        "ballast.preset_695b_mech_1": "25",
        "restrictor.preset_695b_mech_1": "0.1",
    }
    form.update(overrides)
    return form


# A modded car and a modded track with two layouts, zipped the way mods come: inside
# a folder of their own, with far more in them than a server reads.
AC_CAR = {
    "My Mod v2/content/cars/my_car/data.acd": b"my car's physics",
    "My Mod v2/content/cars/my_car/my_car.kn5": b"a big model",
    "My Mod v2/content/cars/my_car/ui/ui_car.json":
        b'{"name": "My Car GT", "version": "1.2"}',
    "My Mod v2/content/cars/my_car/skins/01_red/livery.dds": b"paint",
    "My Mod v2/content/cars/my_car/skins/02_blue/livery.dds": b"paint",
}
AC_TRACK = {
    "my_track/models_gp.ini": b"[MODEL_0]\nFILE=gp.kn5\n",
    "my_track/models_club.ini": b"[MODEL_0]\nFILE=club.kn5\n",
    "my_track/gp.kn5": b"a big model",
    "my_track/gp/data/surfaces.ini": b"[SURFACE_0]\nKEY=GP\n",
    "my_track/gp/ai/fast_lane.ai": b"a line round the gp layout",
    "my_track/club/data/surfaces.ini": b"[SURFACE_0]\nKEY=CLUB\n",
    "my_track/ui/gp/ui_track.json":
        b'{"name": "My Track - GP", "pitboxes": "24", "version": "3.0"}',
    "my_track/ui/club/ui_track.json": b'{"name": "My Track - Club", "pitboxes": "6"}',
}


def zipped(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def add_ac_mod(services, name: str = "pack",
               files: dict[str, bytes] | None = None) -> None:
    """Upload a mod the way the Mods page does; by default the car and the track."""
    staged = services.settings.data_dir / "upload.tmp"
    staged.write_bytes(zipped(AC_CAR | AC_TRACK if files is None else files))
    try:
        services.ac_mods.upload(f"{name}.zip", staged)
    finally:
        staged.unlink()


def ac_form(**overrides) -> dict:
    """A complete, valid Assetto Corsa edit form, as the browser would post it."""
    form = {
        "ac_present": "1", "display_name": "AC Server",
        "track": "magione|",
        "slots.abarth500": "4", "ballast.abarth500": "0", "restrictor.abarth500": "0",
        "ai.abarth500": "none",
    }
    for field in ac.FIELDS:
        value = get_path(ac.DEFAULTS, field.path)
        if field.kind != "bool":
            form[field.path] = str(value)
        elif value:
            form[field.path] = "on"
    form |= {"Server.Name": "A server", "Server.AdminPassword": "longenough1"}
    form.update(overrides)
    return {name: value for name, value in form.items() if value is not None}


def wait_for(check, timeout: float = 2.0):
    """Poll `check` until it returns something truthy, and return that."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (value := check()):
            return value
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


# -- AC EVO server log lines, as the Players list reads them ----------------------- #
#
# Same shapes as the anonymized captures in fixtures/logs, \r endings included.

AVA, MID, SAM = "76561198000000001", "76561198000000002", "76561198000000003"
CAR_A = "a1a1a1a1a1a1a1a1-b1b1b1b1b1b1b1b1"
CAR_B = "a2a2a2a2a2a2a2a2-b2b2b2b2b2b2b2b2"
CAR_C = "a3a3a3a3a3a3a3a3-b3b3b3b3b3b3b3b3"


def join_line(name: str, steam_id: str, car: str = CAR_A,
              stamp: str = "2026-12-12 10:00:00.000") -> str:
    return f"[{stamp}] [server] [info] Car [{car}] #0 for driver {name} [{steam_id}]\r"


def lap_line(car: str, lap_time: str, stamp: str = "2026-12-12 10:05:00.000") -> str:
    return f"[{stamp}] [gameplay] [info] New lap carId {car}: {lap_time}\r"


def launch_line(extra_args: str = "-log_debug=gameplay,messages") -> str:
    """The entrypoint's line naming the flags a run was started with."""
    return ("[entrypoint] starting AssettoCorsaEVOServer.exe "
            f"(WINEDEBUG=-all; extra args: {extra_args})")


def car_line(*cars: tuple[str, str, str], key: str = "added",
             stamp: str = "2026-12-12 10:00:05.000") -> str:
    """The player update naming cars, as logged at messages Debug: one (car id,
    steam id, car name) per player."""
    players = []
    for car, steam_id, name in cars:
        a, b = (str(int(half, 16)) for half in car.split("-"))
        players.append({"car_id": {"a": a, "b": b}, "car_name": name,
                        "net_id_string": steam_id})
    update = {"added": [], "updated": [], "removed": [], key: players}
    return (f"[{stamp}] [messages] [debug] clientTcp: submitted command payload "
            f"{json.dumps(update, separators=(',', ':'))}\r")


def leaderboard_lines(*cars: tuple[str, int, int]) -> list[str]:
    """A [Leaderboard] block as the server prints it at gameplay Debug, one entry
    per (car id, last lap ms, last lap flags), ending in its blank line."""
    lines = ["[2026-12-12 10:05:00.010] [gameplay] [debug] [Leaderboard]: lines {"]
    for i, (car, ms, flags) in enumerate(cars):
        a, b = (int(half, 16) for half in car.split("-"))
        if i:
            lines.append("lines {")
        lines += ["  car_id {", f"    a: {a}", f"    b: {b}", "  }",
                  "  laps: 1", "  car_state {", "    last_lap {",
                  "      splits: 60378", f"      laptime_ms: {ms}",
                  f"      flags: {flags}", "    }", "    best_personal_lap {",
                  "    }", "    current_flags: 2", "  }", "  is_connected: true", "}"]
    return [*lines, "\r"]
