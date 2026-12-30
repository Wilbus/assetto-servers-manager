"""Small pieces with no route of their own: helpers, status parsing, settings."""

from __future__ import annotations

import json

import pytest

from app.config import load_settings
from app.docker_ctl import MISSING, DockerController, Status, _status_from_summary
from app.games import acevo
from app.instances import InstanceError
from app.services.instances import InstanceRow
from app.util.dotpath import get_path, set_path
from app.util.text import strip_ansi, visible_line
from fakes import StubDockerClient

# -- dotpath -------------------------------------------------------------------- #


def test_get_path() -> None:
    doc = {"Server": {"TcpPort": 9700, "Off": False, "Empty": {}}, "List": [1]}
    assert get_path(doc, "Server.TcpPort") == 9700
    assert get_path(doc, "Server.Off") is False          # falsy values are answers
    assert get_path(doc, "Server.Empty") == {}
    assert get_path(doc, "Server.Missing", "d") == "d"
    assert get_path(doc, "List.0") is None               # never indexes into lists
    assert get_path(doc, "Server.TcpPort.deeper") is None


def test_set_path_creates_parents() -> None:
    doc: dict = {}
    set_path(doc, "Sessions.FreeroamSession.Hour", 9)
    set_path(doc, "Sessions.FreeroamSession.Minute", 30)
    assert doc == {"Sessions": {"FreeroamSession": {"Hour": 9, "Minute": 30}}}


# -- terminal text -------------------------------------------------------------- #


def test_text_helpers() -> None:
    assert strip_ansi("\x1b[32mgreen\x1b[0m") == "green"
    assert visible_line("10%\r50%\r100%") == "100%"
    assert visible_line("done\r") == "done"


# -- docker ps rows ------------------------------------------------------------- #


@pytest.mark.parametrize("row, state, exit_code, health, badge", [
    ({"Id": "abc123def4567890", "State": "running", "Status": "Up 32 minutes"},
     "running", None, None, "running"),
    ({"State": "running", "Status": "Up 2 minutes (healthy)"},
     "running", None, "healthy", "running"),
    ({"State": "running", "Status": "Up 5 seconds (health: starting)"},
     "running", None, "starting", "running"),
    ({"State": "exited", "Status": "Exited (0) 14 months ago"},
     "exited", 0, None, "stopped"),
    ({"State": "exited", "Status": "Exited (137) 2 hours ago"},
     "exited", 137, None, "failed"),
    ({"State": "created", "Status": "Created"}, "created", None, None, "stopped"),
])
def test_status_from_docker_ps_row(row, state, exit_code, health, badge) -> None:
    status = _status_from_summary(row)
    assert (status.state, status.exit_code, status.health, status.badge) == (
        state, exit_code, health, badge)


def test_status_keeps_a_short_id() -> None:
    assert _status_from_summary({"Id": "abc123def4567890", "State": "running",
                                 "Status": "Up"}).container_id == "abc123def456"


def _controller(settings, client) -> DockerController:
    controller = DockerController(settings, store=None)
    controller._client = client
    return controller


def test_statuses_are_keyed_by_container_name(settings) -> None:
    client = StubDockerClient([
        {"Names": ["/acevo-one"], "State": "running", "Status": "Up 1 minute"},
        {"Names": ["/acevo-two"], "State": "exited", "Status": "Exited (1) now"},
    ])
    statuses = _controller(settings, client).statuses()
    assert statuses["acevo-one"].running
    assert statuses["acevo-two"].badge == "failed"
    assert statuses.get("acevo-three", MISSING) is MISSING


def test_statuses_asks_only_for_the_servers_containers(settings) -> None:
    """The daemon spends CPU on every container it lists, so the host's others
    are filtered out there rather than here."""
    client = StubDockerClient([
        {"Names": ["/acevo-one"], "State": "running", "Status": "Up 1 minute"},
        {"Names": ["/my-acevo-one"], "State": "running", "Status": "Up 1 minute"},
        {"Names": ["/zen_vaughan"], "State": "exited", "Status": "Exited (0) now"},
    ])
    assert set(_controller(settings, client).statuses()) == {"acevo-one"}


def test_server_image_setting_is_used(settings, services, new_instance) -> None:
    """SERVER_IMAGE used to be read and then ignored."""
    from dataclasses import replace

    instance = new_instance()
    client = StubDockerClient()
    controller = DockerController(
        replace(settings, server_image="registry.local/acevo:test"), services.store)
    controller._client = client
    controller.create(instance)
    assert client.created["image"] == "registry.local/acevo:test"


def test_old_instance_keys_are_dropped_on_save(services, new_instance) -> None:
    """instance.json written when a server chose its own networking: that key
    goes, anything else unknown is kept."""
    instance = new_instance()
    path = services.store.dir_for(instance.id) / "instance.json"
    meta = json.loads(path.read_text())
    assert "network_mode" not in meta
    path.write_text(json.dumps({**meta, "network_mode": "bridge", "note": "mine"}))

    services.store.save_meta(services.store.get(instance.id))

    saved = json.loads(path.read_text())
    assert saved == {**meta, "note": "mine"}


def test_a_server_that_names_no_game_is_ac_evo(services, new_instance) -> None:
    """Every server saved before the manager hosted more than one."""
    instance = new_instance()
    path = services.store.dir_for(instance.id) / "instance.json"
    meta = json.loads(path.read_text())
    assert meta.pop("game") == "acevo"
    path.write_text(json.dumps(meta))

    found = services.store.get(instance.id)
    assert found.game == "acevo"
    assert found.adapter is acevo


def test_a_server_for_an_unknown_game_is_left_out(services, new_instance) -> None:
    """One saved by a newer manager, say: the rest are still listed."""
    kept, other = new_instance("Kept"), new_instance("Other", port=9710)
    path = services.store.dir_for(other.id) / "instance.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "game": "chess"}))

    assert [one.id for one in services.store.list()] == [kept.id]
    with pytest.raises(InstanceError, match="chess"):
        services.store.get(other.id)
    with pytest.raises(InstanceError, match="chess"):
        services.store.create("New", game="chess")


# -- players -------------------------------------------------------------------- #


def _row(state: str | None, players=None, cap=8) -> InstanceRow:
    status = None if state is None else Status(True, state, None, None, 0, "x")
    return InstanceRow(instance=None, status=status, error=None, players=players,
                       max_players=cap)


def test_players_label() -> None:
    assert _row("running", 3).players_label == "3 / 8"
    assert _row("running", 0).players_label == "0 / 8"
    assert _row("running", None).players_label == "? / 8"
    assert _row("running", 2, cap=None).players_label == "2"
    assert _row("exited", 3).players_label == "—"
    assert _row(None).players_label == "—"


def test_probe_reads_the_stub_server(game_server, new_instance, services,
                                     players) -> None:
    instance = new_instance(http_port=game_server.port)
    game_server.clients = 4
    cfg = services.store.load_config(instance)
    assert players.counts([(instance, cfg)]) == {instance.id: 4}


# -- settings ------------------------------------------------------------------- #


def test_settings_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", "x")
    monkeypatch.setenv("SESSION_SECRET", "s")
    monkeypatch.delenv("GAME_HOST", raising=False)
    monkeypatch.delenv("SERVER_IMAGE", raising=False)
    settings = load_settings()
    assert settings.game_host == "host.docker.internal"
    assert settings.server_image == "acevo-server:latest"

    monkeypatch.setenv("GAME_HOST", "172.17.0.1")
    monkeypatch.setenv("SERVER_IMAGE", "mine:1")
    settings = load_settings()
    assert (settings.game_host, settings.server_image) == ("172.17.0.1", "mine:1")


def test_steam_api_key_is_optional(monkeypatch) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", "x")
    monkeypatch.setenv("SESSION_SECRET", "s")
    monkeypatch.delenv("STEAM_API_KEY", raising=False)
    assert load_settings().steam_api_key == ""
    monkeypatch.setenv("STEAM_API_KEY", " abc123\n")  # as pasted into .env
    assert load_settings().steam_api_key == "abc123"


def test_settings_require_a_password(monkeypatch) -> None:
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD"):
        load_settings()


# -- time formatting ------------------------------------------------------------- #


def test_format_lap() -> None:
    from app.util.text import format_lap
    assert format_lap(None) == "—"
    assert format_lap(118_250) == "1:58.250"
    assert format_lap(59_005) == "0:59.005"
    assert format_lap(3_723_456) == "1:02:03.456"


def test_format_duration() -> None:
    from app.util.text import format_duration
    assert format_duration(-5) == "just now"
    assert format_duration(59) == "just now"
    assert format_duration(60) == "1 min"
    assert format_duration(59 * 60 + 59) == "59 min"
    assert format_duration(3 * 3600 + 5 * 60) == "3 h 05 min"
