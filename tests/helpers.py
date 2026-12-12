"""Helpers shared by the test modules (plain functions, not fixtures)."""

from __future__ import annotations

import html
import os
import socket
from pathlib import Path

from app.config import Settings
from app.games import get_adapter, resolve_game_dir

TESTS = Path(__file__).resolve().parent
FIXTURES = TESTS / "fixtures"
FIXTURE_GAME = FIXTURES / "game"
PASSWORD = "hunter2"


def make_settings(root: Path, **overrides) -> Settings:
    """Settings for a throwaway data dir, with the fixture game "installed" in a
    library under it (a symlink, so nothing is copied)."""
    library = root / "library"
    game_dir = resolve_game_dir(library, get_adapter("acevo"))
    game_dir.parent.mkdir(parents=True, exist_ok=True)
    if not game_dir.exists():
        game_dir.symlink_to(FIXTURE_GAME, target_is_directory=True)
    (root / "data" / "instances").mkdir(parents=True, exist_ok=True)
    values = dict(
        data_dir=root / "data", library_dir=library,
        host_data_dir=str(root / "data"), host_library_dir=str(library),
        admin_password=PASSWORD, session_secret="test-secret-not-random",
        session_max_age=3600, steam_user="", steam_pass="",
        server_image="", container_prefix="acevo", server_uid=os.getuid(),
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


def edit_form(adapter, track_event: dict, **overrides) -> dict:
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
        "Event.SelectedTrackValue": adapter.track_value(track_event),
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
