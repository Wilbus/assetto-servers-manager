"""Moving a server to another manager: exporting its settings and importing them."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.games import ac, acevo
from app.instances import RestartSchedule
from app.main import create_app
from app.mods import ModError
from app.services.settings_file import MAX_BYTES
from fakes import FakeDocker
from helpers import add_ac_mod, login, make_settings, unescaped

ERRORS = 'data-testid="errors"'     # the edit page's list of what stops a start


@pytest.fixture
def server(services):
    """An Assetto Corsa server on a mod, with a setting changed in every place that
    one is kept."""
    add_ac_mod(services)
    instance = services.instances.create("Fridays — GT", None, ac.KEY)
    cfg = services.store.load_config(instance)
    cfg["Server"].update(Name="Fridays", Password="for friends")
    cfg["Event"].update(Track="my_track", Layout="gp")
    cfg["Cars"] = {"my_car": {"Slots": 3, "Reserved": ["76561198000000001"]}}
    cfg["Downloads"]["Cars"] = {"my_car": {"Url": "https://example.com/car.zip"}}
    cfg["Extra"] = {"MaxPing": 300}
    services.store.save_config(instance, cfg)
    instance.log_max_mb = 250
    instance.steam_library = "/only/on/this/host"
    instance.restart_schedule = RestartSchedule(
        enabled=True, times=["04:00"], days=[0, 4], zone="Europe/Amsterdam",
        warn_minutes=10, message="Back in a minute")
    services.store.save_meta(instance)
    return instance


@pytest.fixture
def other_host(tmp_path):
    """Another manager: nothing on it but the games."""
    settings = make_settings(tmp_path / "other")
    app = create_app(settings, docker=FakeDocker(settings))
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        yield client


def export(client, instance) -> dict:
    return client.get(f"/instances/{instance.id}/export").json()


def send(client, doc, **form):
    data = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    return client.post("/instances/import", data=form,
                       files={"settings": ("settings.json", data)})


def test_export_is_a_download_of_the_saved_settings(client, services, server) -> None:
    response = client.get(f"/instances/{server.id}/export")
    assert response.headers["content-disposition"] == \
        'attachment; filename="fridays-gt-settings.json"'
    assert response.headers["cache-control"] == "no-store"      # it has passwords
    doc = response.json()
    assert doc["config"] == services.store.load_config(server)
    # Nothing that only means something on this host.
    assert set(doc) == {"format", "version", "game", "name", "log_max_mb",
                        "restart_schedule", "config"}
    assert "/only/on/this/host" not in response.text


def test_export_needs_a_login(anon, services) -> None:
    services.instances.create("Private", None, ac.KEY)
    assert anon.get("/instances/private/export").headers["location"].startswith("/login")
    assert send(anon, {}).headers["location"].startswith("/login")


def test_a_server_arrives_on_another_host_as_it_was(client, server, services,
                                                    other_host) -> None:
    response = send(other_host, export(client, server))
    assert response.headers["location"] == "/instances/fridays-gt/edit"
    there = other_host.app.state.services
    arrived = there.store.get("fridays-gt")
    assert there.store.load_config(arrived) == services.store.load_config(server)
    assert (arrived.name, arrived.game) == ("Fridays — GT", "ac")
    assert arrived.log_max_mb == 250
    assert arrived.restart_schedule == server.restart_schedule
    assert arrived.steam_library is None

    # Its mods did not come along. It says so, and starts once they are there.
    page = unescaped(other_host.get("/instances/fridays-gt/edit"))
    assert ERRORS in page
    assert "Track 'my_track' was not found" in page and "Car 'my_car'" in page
    add_ac_mod(there)
    assert ERRORS not in other_host.get("/instances/fridays-gt/edit").text
    other_host.post("/instances/fridays-gt/start")
    assert there.docker.status(arrived).running
    assert (there.store.dir_for("fridays-gt")
            / "generated/content/cars/my_car/data.acd").is_file()


def test_an_ac_evo_server_can_be_moved_too(client, services, new_instance,
                                           other_host) -> None:
    server = new_instance("Evo", port=9750)
    assert send(other_host, export(client, server)).status_code == 303
    there = other_host.app.state.services
    assert there.store.get("evo").game == acevo.KEY
    assert there.store.load_config(there.store.get("evo")) == \
        services.store.load_config(server)
    assert there.instances.preflight(
        there.store.get("evo"), services.store.load_config(server)) == []


def test_importing_on_the_same_host_makes_a_second_server(client, services,
                                                          server) -> None:
    doc = export(client, server)
    assert send(client, doc).headers["location"] == "/instances/fridays-gt-2/edit"
    assert send(client, doc, name=" Saturdays ").headers["location"] == \
        "/instances/saturdays/edit"
    assert services.store.get("saturdays").name == "Saturdays"
    assert services.store.get(server.id).steam_library == "/only/on/this/host"
    assert "is already used by" in client.get("/instances/saturdays/edit").text


def changed(doc: dict, path: str, value) -> dict:
    *parents, last = path.split(".")
    part = doc
    for key in parents:
        part = part[key]
    part[last] = value
    return doc


@pytest.mark.parametrize("data, reason", [
    (b"", "not valid JSON"),
    (b"PK\x03\x04", "not valid JSON"),
    (b"[" * 100_000, "not valid JSON"),
    (b"[]", "This is not a settings file"),
    # The game's own file, which is not the whole of a server.
    (b'{"Server": {}, "Event": {}}', "This is not a settings file"),
    (b" " * (MAX_BYTES + 1), "too large"),
])
def test_a_file_that_is_not_one_is_refused(client, services, data, reason) -> None:
    assert reason in unescaped(send(client, data))
    assert services.store.list() == []


def test_no_file_is_said_so(client) -> None:
    # As a browser sends a file field that was left empty.
    response = client.post(
        "/instances/import", headers={"Content-Type": "multipart/form-data; boundary=x"},
        content=b'--x\r\nContent-Disposition: form-data; name="settings"; filename=""\r\n'
                b"Content-Type: application/octet-stream\r\n\r\n\r\n--x--\r\n")
    assert response.status_code == 200
    assert "No file was selected." in response.text


@pytest.mark.parametrize("path, value, reason", [
    ("version", 2, "from another version of the manager"),
    ("game", "rally", "a game this manager does not know: 'rally'"),
    ("game", ["ac"], "a game this manager does not know"),
    ("log_max_mb", 1, "Log size limit must be between"),
    ("config", None, "damaged: config is not"),
    ("config.Cars", [], "damaged: config.Cars is not"),
    ("config.Extra.AiParams", 5, "damaged: config.Extra.AiParams is not"),
    ("config.Event.Track", 5, "damaged: config.Event.Track is not"),
    ("config.Sessions.Race", "on", "damaged: config.Sessions.Race is not"),
    ("config.Event.Grip", float("inf"), "not valid JSON"),
    ("config.Server.Name", "\ud800", "not valid JSON"),
])
def test_a_damaged_file_is_refused(client, services, server, path, value,
                                   reason) -> None:
    assert reason in unescaped(send(client, changed(export(client, server), path, value)))
    assert [one.id for one in services.store.list()] == [server.id]


def test_a_damaged_ac_evo_file_does_not_take_the_list_down(client, new_instance) -> None:
    doc = export(client, new_instance("Evo"))
    doc["config"]["Event"]["Cars"][1] = "a car"
    assert "damaged: config.Event.Cars[1] is not" in unescaped(send(client, doc))
    assert client.get("/").status_code == 200


@pytest.mark.parametrize("path, value", [
    # Written before anything has checked them: see place_files.
    ("config.Event.Layout", "../../../../../escaped"),
    ("config.Event.Layout", "x" * 5000),
    ("config.Cars.my_car.Slots", 10**300),
    ("config.Cars.my_car.Ai", ["auto"]),
    ("config.Extra", {"IgnoreConfigurationErrors": None}),
    ("config.Extra", {"AiParams": {"MaxSpeedKph": "fast", "LaneWidthMeters": None}}),
])
def test_settings_that_cannot_run_are_listed_on_the_page(client, server, services,
                                                         path, value) -> None:
    track = services.settings.ac_mods_dir / "pack/content/tracks/my_track"
    if "escaped" in str(value):     # give it something to find
        found = (track / value).resolve() / "data"
        found.mkdir(parents=True)
        (found / "surfaces.ini").write_text("[SURFACE_0]")
    before = {file for file in services.settings.data_dir.parent.rglob("*")}
    response = send(client, changed(export(client, server), path, value), name="Bad")
    assert ERRORS in client.get(response.headers["location"]).text
    assert client.get("/").status_code == 200
    new = {file for file in services.settings.data_dir.parent.rglob("*")} - before
    bad = services.store.dir_for("bad")
    assert {file for file in new if file != bad and bad not in file.parents} == set()


def test_an_import_that_fails_leaves_nothing_behind(client, services, server,
                                                    monkeypatch) -> None:
    def refuse(*_args) -> None:
        raise ModError("Mod packages 'a' and 'b' both contain 'x'")
    doc = export(client, server)
    monkeypatch.setattr(ac, "place_files", refuse)
    assert "both contain 'x'" in unescaped(send(client, doc, name="Half"))
    assert not services.store.dir_for("half").exists()
