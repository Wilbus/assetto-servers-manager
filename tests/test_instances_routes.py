"""Instance routes end to end, in-process: auth, create, the edit form and its
validation, the mode fragment, lifecycle actions, live status and player counts.

Runs against the fixture game install (tests/fixtures/game), an in-memory Docker
and a stub game server, so it needs neither the real game nor a daemon.
"""

from __future__ import annotations

import json
import re
import socket
import threading
from pathlib import Path

import pytest

import acevo_args
from app.games import acevo
from app.instances import RestartSchedule
from helpers import edit_form, unescaped

HX = {"HX-Request": "true"}


def counts(response) -> list[str]:
    """The player count of each server on the page, as a reader sees it."""
    spans = re.findall(r'data-testid="players".*?<span>(.*?)</span>', response.text, re.S)
    return [re.sub(r"<[^>]+>", "", span) for span in spans]


def toasts(response) -> list[dict]:
    trigger = response.headers.get("HX-Trigger")
    return json.loads(trigger)["toast"]["items"] if trigger else []


@pytest.fixture
def created(client, services):
    """An instance made through the real create route."""
    r = client.post("/instances/new", data={"name": "COTA Practice", "steam_library": ""})
    assert r.status_code == 303, r.status_code
    return services.store.get(r.headers["location"].split("/")[2])


@pytest.fixture
def cota(services, created):
    game_dir = services.store.game_dir(created)
    return next(e for e in acevo.events_for(game_dir, "GameModeType_PRACTICE")
                if e["track"] == "Circuit Of The Americas")


@pytest.fixture
def form(cota):
    return edit_form(cota)


# -- auth ----------------------------------------------------------------------- #


def test_anonymous_is_sent_to_login(anon) -> None:
    r = anon.get("/")
    assert r.status_code == 307 and r.headers["location"] == "/login"


def test_anonymous_htmx_request_is_told_to_redirect(anon) -> None:
    r = anon.get("/instances/status", headers=HX)
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login"


def test_wrong_password_is_rejected(anon) -> None:
    r = anon.post("/login", data={"password": "wrong"})
    assert r.status_code == 200 and "Incorrect password" in r.text
    assert "acevo_session" not in r.cookies


def test_login_and_logout(anon) -> None:
    assert anon.post("/login", data={"password": "hunter2"}).status_code == 303
    assert anon.get("/").status_code == 200
    anon.post("/logout")
    assert anon.get("/").status_code == 307


def test_login_page_redirects_when_signed_in(client) -> None:
    assert client.get("/login").status_code == 303


def test_healthz_is_public(anon) -> None:
    assert anon.get("/healthz").text == "ok"


# -- create --------------------------------------------------------------------- #


def test_create_slugifies_and_seeds(client, services, created) -> None:
    assert created.id == "cota-practice"
    cfg = services.store.load_config(created)
    assert len(cfg["Event"]["Cars"]) > 50
    assert cfg["Server"]["AdminPassword"] == ""


def test_create_lands_on_edit_with_a_toast(client) -> None:
    r = client.post("/instances/new", data={"name": "Fresh"})
    page = client.get(r.headers["location"])
    assert "Created Fresh" in page.text
    # The flash is shown once, not on every later page.
    assert "Created Fresh" not in client.get("/").text


def test_same_name_gets_a_distinct_id(client, services) -> None:
    for _ in range(2):
        client.post("/instances/new", data={"name": "Twin"})
    assert sorted(i.id for i in services.store.list()) == ["twin", "twin-2"]


def test_long_names_keep_ids_within_the_limit(client, services) -> None:
    for _ in range(2):
        client.post("/instances/new", data={"name": "x" * 60})
    ids = sorted(i.id for i in services.store.list())
    assert len(ids) == 2 and all(len(i) <= 40 for i in ids), ids


# -- the edit page -------------------------------------------------------------- #


def test_edit_form_renders_the_catalog(client, created) -> None:
    r = client.get(f"/instances/{created.id}/edit")
    assert r.status_code == 200
    assert "Abarth 695 Biposto" in r.text
    assert "Circuit Of The Americas" in r.text
    assert r.text.count('class="inactive"') == 3  # practice greys out the rest


def test_every_edit_card_carries_a_collapse_toggle(client, created) -> None:
    """The collapse markup is rendered server-side, so with JavaScript off every
    card is expanded and savable: one toggle per card, each pointing at a body id
    that is on the page, and nothing collapsed."""
    html = client.get(f"/instances/{created.id}/edit").text
    keys = re.findall(r'data-collapse-key="([^"]+)"', html)
    # A fresh instance is in practice mode: no Freeroam card.
    assert set(keys) == {"instance", "restart", "server", "event", "sessions",
                         "cars", "debug", "logging"}
    for key in keys:
        assert html.count(f'data-collapse-key="{key}"') == 1
        assert html.count(f'aria-controls="card-body-{key}"') == 1
        assert html.count(f'id="card-body-{key}"') == 1
    assert html.count('aria-expanded="true"') == len(keys)
    assert 'class="card collapsed"' not in html


def test_unknown_instance_is_a_404_page(client) -> None:
    r = client.get("/instances/does-not-exist/edit")
    assert r.status_code == 404 and "No such instance" in r.text


def test_unknown_instance_over_htmx_is_a_404_toast(client) -> None:
    r = client.post("/instances/does-not-exist/start", headers=HX)
    assert r.status_code == 404 and r.headers["HX-Reswap"] == "none"
    assert toasts(r)[0]["kind"] == "error"


def test_path_traversal_is_not_an_instance(client) -> None:
    assert client.get("/instances/..%2F..%2Fetc/edit").status_code == 404


def test_valid_save_persists(client, services, created, form) -> None:
    r = client.post(f"/instances/{created.id}/edit", data=form)
    assert r.status_code == 200
    assert "Saved." in r.text and "Not saved" not in r.text

    cfg = services.store.load_config(created)
    assert cfg["Server"]["ServerName"] == "COTA for the poors"
    selected = [c["name"] for c in cfg["Event"]["Cars"] if c["is_selected"]]
    assert selected == ["preset_695b_mech_1", "preset_gtam_mech_1"]
    car = next(c for c in cfg["Event"]["Cars"] if c["name"] == "preset_695b_mech_1")
    assert car["ballast"] == 25.0
    assert car["IsSelected"] is True and car["Ballast"] == 25.0
    unselected = next(c for c in cfg["Event"]["Cars"]
                      if c["name"] == "preset_75t_mech_1")
    assert unselected["IsSelected"] is False


def test_save_over_htmx_toasts(client, created, form) -> None:
    r = client.post(f"/instances/{created.id}/edit", data=form, headers=HX)
    assert toasts(r) == [{"message": "Saved. Restart the server to apply.",
                          "kind": "success"}]


def test_save_renames_the_instance(client, services, created, form) -> None:
    client.post(f"/instances/{created.id}/edit",
                data=dict(form, display_name="Renamed"))
    assert services.store.get(created.id).name == "Renamed"


def meta(services, instance) -> dict:
    return json.loads((services.store.dir_for(instance.id) / "instance.json").read_text())


def test_a_new_server_gets_the_default_log_limit(services, created) -> None:
    assert created.log_max_mb == 1000 and meta(services, created)["log_max_mb"] == 1000


def test_the_log_limit_saves(client, services, created, form) -> None:
    r = client.post(f"/instances/{created.id}/edit", data=dict(form, log_max_mb="2000"))
    assert r.status_code == 200 and "Not saved" not in r.text
    assert services.store.get(created.id).log_max_mb == 2000
    assert meta(services, created)["log_max_mb"] == 2000
    assert 'name="log_max_mb"' in r.text and 'value="2000"' in r.text


@pytest.mark.parametrize("value, message", [
    ("5", "between 10 and 100000"),
    ("200000", "between 10 and 100000"),
    ("lots", "whole number"),
    ("", "whole number"),
])
def test_a_bad_log_limit_saves_nothing(client, services, created, form, value,
                                       message) -> None:
    r = client.post(f"/instances/{created.id}/edit",
                    data=dict(form, log_max_mb=value, display_name="Renamed",
                              **{"Server.ServerName": "Changed"}))
    assert "Not saved" in r.text and message in r.text
    # What was typed stays in the form...
    assert f'value="{value}"' in r.text and 'value="Renamed"' in r.text
    # ...and nothing was written.
    saved = services.store.get(created.id)
    assert (saved.log_max_mb, saved.name) == (1000, created.name)
    assert services.store.load_config(created)["Server"]["ServerName"] != "Changed"


def test_a_server_saved_before_the_log_limit_existed_gets_the_default(
        services, created) -> None:
    path = services.store.dir_for(created.id) / "instance.json"
    doc = json.loads(path.read_text())
    for value in (None, "garbage"):
        if value is None:
            del doc["log_max_mb"]
        else:
            doc["log_max_mb"] = value
        path.write_text(json.dumps(doc))
        assert services.store.get(created.id).log_max_mb == 1000


def test_a_form_without_the_log_limit_leaves_it_alone(client, services, created,
                                                      form) -> None:
    created.log_max_mb = 500
    services.store.save_meta(created)
    client.post(f"/instances/{created.id}/edit", data=form)  # no log_max_mb field
    assert services.store.get(created.id).log_max_mb == 500


def test_saved_config_encodes(client, services, created, form) -> None:
    client.post(f"/instances/{created.id}/edit", data=form)
    cfg = services.store.load_config(created)
    argv = acevo_args.build_launch_args(cfg)
    assert argv[0] == "-serverconfig" and argv[2] == "-seasondefinition"
    # A config saved without choosing log levels gets the defaults.
    assert argv[4:] == ["-log_debug=gameplay,messages"]
    season = acevo_args.build_season_definition(cfg)
    assert season["event"]["track"] == "Circuit Of The Americas"
    r = client.get(f"/instances/{created.id}/preview")
    assert "-serverconfig" in r.text and "-seasondefinition" in r.text


def test_debug_settings_save_and_switch_back_off(client, services, created, form) -> None:
    url = f"/instances/{created.id}/edit"
    client.post(url, data=dict(form, **{"Debug.CrashDumps": "on",
                                        "Debug.WineDebug": "errors",
                                        "Debug.GameplayLog": "trace"}))
    cfg = services.store.load_config(created)
    assert cfg["Debug"] == {"CrashDumps": True, "WineDebug": "errors",
                            "KeepAllMessages": False, "GameplayLog": "trace",
                            "LogLevelsVersion": 2}
    assert acevo_args.build_launch_args(cfg)[4:] == ["-veh_crashdumps",
                                                     "-log_trace=gameplay",
                                                     "-log_debug=messages"]

    # An unticked box is simply absent from the post.
    client.post(url, data=dict(form, **{"Debug.WineDebug": "off",
                                        "Debug.KeepAllMessages": "on",
                                        "Debug.GameplayLog": "default",
                                        "Debug.ServerLog": "debug",
                                        "Debug.TrafficLog": "off"}))
    cfg = services.store.load_config(created)
    assert cfg["Debug"] == {"CrashDumps": False, "WineDebug": "off",
                            "KeepAllMessages": True, "GameplayLog": "default",
                            "ServerLog": "debug", "TrafficLog": "off",
                            "LogLevelsVersion": 2}
    assert not acevo_args.filters_messages(cfg)
    assert acevo_args.build_launch_args(cfg)[4:] == ["-log_debug=server,messages",
                                                     "-log_off=traffic"]


def test_a_level_left_at_its_default_is_not_stored(client, services, created,
                                                  form) -> None:
    # So it follows the default if a later version changes it.
    client.post(f"/instances/{created.id}/edit",
                data=dict(form, **{"Debug.MessagesLog": "debug",
                                   "Debug.GameplayLog": "debug",
                                   "Debug.ServerLog": "default",
                                   "Debug.NetworkLog": "info"}))
    debug = services.store.load_config(created)["Debug"]
    assert {k: v for k, v in debug.items() if k.endswith("Log")} == {
        "NetworkLog": "info"}


def selected(html: str, path: str) -> str:
    """The option a select on the edit page starts on."""
    select = html.split(f'name="{path}"', 1)[1].split("</select>", 1)[0]
    return select.split(" selected>", 1)[0].rsplit('value="', 1)[1].split('"', 1)[0]


def warned(html: str, path: str) -> bool:
    tag = html.split(f'data-testid="warning-{path}"', 1)[1].split(">", 1)[0]
    return "display: none" not in tag


def test_a_server_saved_before_this_version_moves_messages_to_debug(
        client, services, created, form) -> None:
    cfg = services.store.load_config(created)
    cfg["Debug"] = {"MessagesLog": "default", "ServerLog": "default",
                    "GameplayLog": "debug"}  # as every version 1 save left it
    services.store.save_config(created, cfg)
    html = client.get(f"/instances/{created.id}/edit").text
    assert selected(html, "Debug.MessagesLog") == "debug"
    assert not warned(html, "Debug.MessagesLog")
    assert "-log_debug=gameplay,messages" in acevo_args.log_flags(cfg)

    client.post(f"/instances/{created.id}/edit", data=form)  # a save of anything
    debug = services.store.load_config(created)["Debug"]
    assert "MessagesLog" not in debug and debug["LogLevelsVersion"] == 2


@pytest.mark.parametrize("stored, shown", [
    ("Debug", "debug"),        # unknown: the server runs messages at its default
    ("verbose", "debug"),
    ("info", "info"),
])
def test_the_edit_page_shows_the_level_the_server_runs_at(
        client, services, created, stored, shown) -> None:
    cfg = services.store.load_config(created)
    cfg["Debug"] = {"MessagesLog": stored, "LogLevelsVersion": 2}
    services.store.save_config(created, cfg)
    html = client.get(f"/instances/{created.id}/edit").text
    assert selected(html, "Debug.MessagesLog") == shown
    assert warned(html, "Debug.MessagesLog") == (shown != "debug")


@pytest.mark.parametrize("overrides, message", [
    ({"Server.ServerName": "", "cars": []}, "Server name must not be empty"),
    ({"cars": []}, "At least one car must be selected"),
    ({"Server.TcpPort": "80"}, "between 1024 and 65535"),
    ({"Server.MaxPlayers": "99"}, "pit slots"),
    ({"Server.MaxPlayers": "lots"}, "Invalid value"),
    ({"Server.MaxPlayers": "0"}, "Max players must be at least 1"),
    ({"Server.HttpPort": "9750"}, "HttpPort and TcpPort must be different"),
    ({"Sessions.PracticeSession.Hour": "99"},
     "PracticeSession Hour must be between 0 and 23"),
])
def test_invalid_saves_are_rejected_and_not_persisted(
        client, services, created, form, overrides, message) -> None:
    before = services.store.load_config(created)
    r = client.post(f"/instances/{created.id}/edit", data=dict(form, **overrides))
    assert r.status_code == 200
    assert "Not saved" in r.text and message in r.text
    assert services.store.load_config(created) == before


def test_rejected_save_keeps_what_was_typed(client, created, form) -> None:
    r = client.post(f"/instances/{created.id}/edit",
                    data=dict(form, **{"Server.ServerName": "", "cars": [],
                                       "Server.TcpPort": "9888"}))
    assert 'name="Server.TcpPort"\n             value="9888"' in r.text


def test_rejected_save_over_htmx_scrolls_to_the_errors(client, created, form) -> None:
    r = client.post(f"/instances/{created.id}/edit", headers=HX,
                    data=dict(form, **{"cars": []}))
    assert r.headers["HX-Reswap"] == "outerHTML show:window:top"
    assert toasts(r)[0]["kind"] == "error"


def test_race_weekend_emits_all_four_sessions(client, services, created, form) -> None:
    weekend = _weekend(services, created, form)
    r = client.post(f"/instances/{created.id}/edit", data=weekend)
    assert "Saved." in r.text and "Not saved" not in r.text
    season = acevo_args.build_season_definition(services.store.load_config(created))
    assert sorted({k.split("_")[0] for k in season["game_config"]}) == [
        "practice", "qualify", "race", "warmup"]
    assert "Race" in season["event"]["event_name"]


def test_practice_track_is_rejected_in_race_weekend(client, services, created,
                                                    form, cota) -> None:
    weekend = _weekend(services, created, form)
    weekend["Event.SelectedTrackValue"] = acevo.track_value(cota)
    r = client.post(f"/instances/{created.id}/edit", data=weekend)
    assert "not in this build" in r.text


def _weekend(services, instance, form) -> dict:
    weekend = dict(form)
    weekend["Event.SelectedSessionTypeValue"] = "GameModeType_RACE_WEEKEND"
    events = acevo.events_for(services.store.game_dir(instance),
                                "GameModeType_RACE_WEEKEND")
    rw_cota = next(e for e in events if e["track"] == "Circuit Of The Americas")
    weekend["Event.SelectedTrackValue"] = acevo.track_value(rw_cota)
    for key in ("QualifyingSession", "WarmupSession", "RaceSession"):
        for name, value in (("Length", "600"), ("Hour", "14"), ("Minute", "0"),
                            ("TimeMultiplier", "1"), ("MaxWaitToBox", "10"),
                            ("OvertimeWaitingNextSession", "10"),
                            ("forceTimeDuration", "on")):
            weekend[f"Sessions.{key}.{name}"] = value
    return weekend


# -- the mode fragment and freeroam ---------------------------------------------- #


def test_fragment_offers_freeroam_tracks_and_section(client, created) -> None:
    r = client.get(f"/instances/{created.id}/edit/mode-fragment",
                   params={"cars_present": "1",
                           "Event.SelectedSessionTypeValue": "GameModeType_FREEROAM"})
    assert "Adenau" in r.text and "Müllenbach" in r.text
    assert "Traffic quantity" in r.text and "freeroam_present" in r.text
    assert 'class="sessions"' not in r.text


def test_fragment_keeps_in_flight_edits(client, created, cota) -> None:
    r = client.get(f"/instances/{created.id}/edit/mode-fragment",
                   params={"cars_present": "1",
                           "Event.SelectedSessionTypeValue": "GameModeType_PRACTICE",
                           "Event.SelectedTrackValue": acevo.track_value(cota),
                           "Sessions.PracticeSession.Length": "1234"})
    assert 'class="sessions"' in r.text and "freeroam_present" not in r.text
    assert f'value="{acevo.track_value(cota)}" selected' in r.text
    assert 'name="Sessions.PracticeSession.Length"\n               value="1234"' in r.text


def test_fragment_without_the_form_falls_back_to_saved(client, created) -> None:
    r = client.get(f"/instances/{created.id}/edit/mode-fragment")
    assert 'value="GameModeType_PRACTICE" selected' in r.text


def test_freeroam_round_trip(client, services, created, form) -> None:
    S = "Sessions.FreeroamSession."
    # As a config saved before the mode existed.
    old = services.store.load_config(created)
    old["Sessions"].pop("FreeroamSession", None)
    services.store.save_config(created, old)

    # Step one of the switch: the mode changes but the track is still COTA.
    switch = dict(form, **{"Event.SelectedSessionTypeValue": "GameModeType_FREEROAM"})
    r = client.post(f"/instances/{created.id}/edit", data=switch)
    assert "not in this build" in r.text
    assert "Traffic quantity" in r.text and "Adenau" in r.text
    assert 'class="sessions"' not in r.text
    assert "Could not build" not in r.text and "valid traffic" not in r.text

    fr_events = acevo.events_for(services.store.game_dir(created),
                                   "GameModeType_FREEROAM")
    fr = dict(switch, **{
        "freeroam_present": "1",
        "Event.SelectedTrackValue": acevo.track_value(fr_events[0]),
        S + "Hour": "9", S + "Minute": "30", S + "TimeMultiplier": "2",
        S + "SelectedTrafficModeValue": "FreeRoamTrafficMode_Realistic",
        S + "SelectedTrafficQuantityValue": "FreeRoamTrafficQuantity_High",
        S + "EnableTrafficCollisions": "on",
        S + "SelectedSpawnValue": "Adenau"})
    r = client.post(f"/instances/{created.id}/edit", data=fr)
    assert "Saved." in r.text and "Not saved" not in r.text
    preview = client.get(f"/instances/{created.id}/preview").text
    assert '"freeroam_spawn_park": 2' in preview
    assert '"hour": 9' in preview and "FreeRoamTrafficQuantity_High" in preview
    assert '"freeroam_enable_traffic_collisions": true' in preview

    r = client.post(f"/instances/{created.id}/edit",
                    data=dict(fr, **{S + "SelectedSpawnValue": "Atlantis"}))
    assert "Atlantis" in r.text and "Not saved" in r.text
    r = client.post(f"/instances/{created.id}/edit",
                    data=dict(fr, **{S + "SelectedTrafficQuantityValue": "Lots"}))
    assert "valid traffic quantity" in r.text

    def free():
        return services.store.load_config(created)["Sessions"]["FreeroamSession"]

    off = {k: v for k, v in fr.items() if k != S + "EnableTrafficCollisions"}
    client.post(f"/instances/{created.id}/edit", data=off)
    assert free()["EnableTrafficCollisions"] is False
    client.post(f"/instances/{created.id}/edit", data=fr)

    r = client.post(f"/instances/{created.id}/edit", data=form)
    assert "Saved." in r.text
    assert free()["EnableTrafficCollisions"] is True
    assert free()["SelectedSpawnValue"] == "Adenau" and not free()["IsVisible"]


# -- ports ---------------------------------------------------------------------- #


def test_port_conflicts_between_instances(services, new_instance) -> None:
    first = new_instance("First", port=9750)
    second = new_instance("Second", port=9760)
    cfg = services.store.load_config(second)
    cfg["Server"].update(TcpPort=9750, UdpPort=9750)
    conflicts = services.store.port_conflicts(second, cfg)
    assert conflicts and any(first.name in c for c in conflicts)
    cfg["Server"].update(TcpPort=9751, UdpPort=9751)
    assert services.store.port_conflicts(second, cfg) == []


def test_ports_dedupe_by_number_and_protocol() -> None:
    specs = acevo.ports({"Server": {"TcpPort": 9750, "UdpPort": 9750,
                                      "HttpPort": 8750}})
    assert sorted(s.key for s in specs) == ["8750/tcp", "9750/tcp", "9750/udp"]


def test_the_proxy_listens_where_the_http_port_is_published() -> None:
    [http] = [s for s in acevo.ports({"Server": {"HttpPort": 8750}})]
    assert (http.key, http.container_key) == ("8750/tcp", f"{acevo.PROXY_PORT}/tcp")
    conf = (Path(__file__).parents[1]
            / "images/acevo-server/status_proxy.conf").read_text()
    assert f"listen {acevo.PROXY_PORT};" in conf
    assert all(field.minimum > acevo.PROXY_PORT for field in acevo.FIELDS
               if field.path.endswith("Port"))


def test_edit_page_shows_a_port_conflict_before_any_save(client, new_instance) -> None:
    new_instance("First", port=9750)
    second = new_instance("Second", port=9750)
    page = unescaped(client.get(f"/instances/{second.id}/edit"))
    assert "This server will not start" in page and "already used by 'First'" in page


# -- lifecycle ------------------------------------------------------------------ #


def test_start_stop_restart(client, docker, new_instance) -> None:
    instance = new_instance()
    r = client.post(f"/instances/{instance.id}/start", headers=HX)
    assert r.status_code == 200
    assert f'id="status-{instance.id}"' in r.text and 'data-testid="stop"' in r.text
    assert toasts(r) == [{"message": f"Started {instance.name}.", "kind": "success"}]
    # start() creates the container itself; the route must not create it twice.
    assert [c for c in docker.calls if c[0] == "create"] == [("create", instance.id)]

    r = client.post(f"/instances/{instance.id}/restart", headers=HX)
    assert toasts(r)[0]["message"] == f"Restarted {instance.name}."
    r = client.post(f"/instances/{instance.id}/stop", headers=HX)
    assert 'data-testid="start"' in r.text
    assert docker.status(instance).state == "exited"


def test_start_without_htmx_redirects_home_with_a_flash(client, new_instance) -> None:
    instance = new_instance()
    r = client.post(f"/instances/{instance.id}/start")
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert f"Started {instance.name}." in client.get("/").text


def test_tampered_flash_is_ignored(client) -> None:
    client.cookies.set("acevo_flash", "not-a-signed-value")
    assert client.get("/").status_code == 200


def test_refused_start_shows_the_reason_on_the_edit_page(
        client, docker, new_instance) -> None:
    """The bug this fixes: a start refused for a port clash bounced to an edit
    page that only ran the config's own checks, so it showed no reason."""
    new_instance("First", port=9750)
    second = new_instance("Second", port=9750)
    r = client.post(f"/instances/{second.id}/start", headers=HX)
    assert r.headers["HX-Redirect"] == f"/instances/{second.id}/edit"
    page = unescaped(client.get(f"/instances/{second.id}/edit"))
    assert "cannot start until the problems below are fixed" in page
    assert "already used by 'First'" in page
    assert not docker.calls


def test_start_refused_when_docker_holds_the_port(client, docker, new_instance) -> None:
    instance = new_instance(port=9700)
    docker.taken_ports["9700/udp"] = "jenkins"
    client.post(f"/instances/{instance.id}/start")
    page = unescaped(client.get(f"/instances/{instance.id}/edit"))
    assert "already published by container 'jenkins'" in page


def test_restart_is_refused_like_start(client, docker, new_instance) -> None:
    instance = new_instance()
    docker.set_state(instance, "running")
    docker.taken_ports["9700/udp"] = "jenkins"
    r = client.post(f"/instances/{instance.id}/restart", headers=HX)
    assert r.headers["HX-Redirect"].endswith("/edit")
    assert ("restart", instance.id) not in docker.calls


def test_docker_failure_is_a_toast_with_the_real_state(client, docker,
                                                       new_instance) -> None:
    instance = new_instance()
    docker.fail_next["start"] = "port is already allocated"
    r = client.post(f"/instances/{instance.id}/start", headers=HX)
    assert r.status_code == 200
    assert toasts(r) == [{"message": "port is already allocated", "kind": "error"}]
    assert 'data-testid="start"' in r.text  # still stopped, and says so


def test_delete(client, services, docker, new_instance) -> None:
    keep, doomed = new_instance("Keep", port=9700), new_instance("Doomed", port=9800)
    docker.set_state(doomed, "running")
    r = client.post(f"/instances/{doomed.id}/delete", headers=HX)
    assert r.status_code == 200 and 'id="instances"' not in r.text
    assert not services.store.dir_for(doomed.id).exists()
    assert ("remove", doomed.id) in docker.calls
    assert services.store.game_dir(keep).joinpath("AssettoCorsaEVOServer.exe").is_file()

    r = client.post(f"/instances/{keep.id}/delete", headers=HX)
    assert 'id="instances" hx-swap-oob="true"' in r.text and "No servers yet" in r.text


def test_delete_survives_an_unreachable_daemon(client, services, docker,
                                                new_instance) -> None:
    instance = new_instance()
    docker.down = True
    r = client.post(f"/instances/{instance.id}/delete")
    assert r.status_code == 303 and not services.store.dir_for(instance.id).exists()


def test_old_string_dispatched_action_is_gone(client, new_instance) -> None:
    instance = new_instance()
    assert client.post(f"/instances/{instance.id}/explode").status_code in (404, 405)


# -- status and players ----------------------------------------------------------- #


def test_status_poll_reports_players(client, services, docker, game_server,
                                     new_instance) -> None:
    instance = new_instance(http_port=game_server.port)
    docker.set_state(instance, "running")
    game_server.clients = 3
    r = client.get("/instances/status", headers=HX)
    assert f'id="status-{instance.id}"' in r.text and 'hx-swap-oob="true"' in r.text
    assert counts(r) == ["3 / 8"]
    game_server.clients = 5
    assert counts(client.get(f"/instances/{instance.id}/status")) == ["5 / 8"]


def test_stopped_server_shows_no_count(client, docker, game_server, new_instance) -> None:
    instance = new_instance(http_port=game_server.port)
    docker.set_state(instance, "exited", exit_code=1)
    r = client.get("/instances/status")
    assert "—" in r.text and "failed (1)" in r.text


def test_running_server_that_does_not_answer(client, docker, new_instance) -> None:
    instance = new_instance(http_port=1)  # nothing listens on port 1
    docker.set_state(instance, "running")
    assert counts(client.get("/instances/status")) == ["? / 8"]


@pytest.mark.parametrize("body", [b"<html>not json</html>", b'{"clients": "3"}',
                                  b'{"clients": -1}', b'{"clients": true}', b"[]"])
def test_odd_status_answers_are_not_counts(game_server, body) -> None:
    game_server.body = body
    cfg = {"Server": {"HttpPort": game_server.port}}
    assert acevo.query_players("127.0.0.1", cfg, timeout=1) is None


def test_list_page_shows_cards_and_polls(client, docker, game_server,
                                         new_instance) -> None:
    instance = new_instance("Bob's server", http_port=game_server.port)
    docker.set_state(instance, "running")
    game_server.clients = 2
    r = client.get("/")
    assert "Bob&#39;s server" in r.text and "2 / 8" in counts(r)
    assert 'hx-get="/instances/status"' in r.text
    # Confirmation text is plain attribute text, so a quote cannot break it.
    assert 'hx-confirm="Delete Bob&#39;s server?' in r.text


def test_docker_down_is_shown_not_fatal(client, docker, new_instance) -> None:
    new_instance()
    docker.down = True
    r = client.get("/")
    assert r.status_code == 200 and "docker error" in r.text


def test_static_assets_are_versioned_and_cached(client) -> None:
    page = client.get("/").text
    url = page.split('href="/static/app.css?v=')[1].split('"')[0]
    r = client.get(f"/static/app.css?v={url}")
    assert r.status_code == 200 and "immutable" in r.headers["cache-control"]
    assert client.get("/").headers["cache-control"] == "no-store"


def test_saving_in_one_mode_keeps_another_modes_timed_race(client, services,
                                                           created, form) -> None:
    weekend = _weekend(services, created, form)
    client.post(f"/instances/{created.id}/edit", data=weekend)

    def race_timed() -> bool:
        cfg = services.store.load_config(created)
        return cfg["Sessions"]["RaceSession"]["forceTimeDuration"]

    assert race_timed() is True
    client.post(f"/instances/{created.id}/edit", data=form)  # practice: row greyed
    assert race_timed() is True
    off = {k: v for k, v in weekend.items()
           if k != "Sessions.RaceSession.forceTimeDuration"}
    client.post(f"/instances/{created.id}/edit", data=off)  # shown and unticked
    assert race_timed() is False


# -- broken files and odd answers ----------------------------------------------- #


def test_a_port_that_does_not_speak_http_has_no_count() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        def answer() -> None:
            connection, _ = listener.accept()
            with connection:
                connection.recv(1024)
                connection.sendall(b"\x00\x01garbage\r\n")

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        cfg = {"Server": {"HttpPort": listener.getsockname()[1]}}
        assert acevo.query_players("127.0.0.1", cfg, timeout=2) is None
        thread.join(timeout=2)


@pytest.mark.parametrize("filename, content", [
    ("server_launcher.json", '{"Server": {},}'),
    ("server_launcher.json", "[]"),
    ("server_launcher.json", '{"Server": null}'),
    ("instance.json", '{"name": "x",}'),
    ("instance.json", "null"),
])
def test_one_broken_file_leaves_the_other_servers_working(
        client, services, new_instance, filename, content) -> None:
    good = new_instance("Good", port=9700)
    bad = new_instance("Bad", port=9800)
    (services.store.dir_for(bad.id) / filename).write_text(content)

    assert client.get("/").status_code == 200
    assert client.get("/instances/status").status_code == 200
    assert services.instances.preflight(good, services.store.load_config(good)) == []
    # Opening the broken one says which file, rather than failing with a 500.
    r = client.get(f"/instances/{bad.id}/edit")
    assert r.status_code == 400 and filename in r.text


@pytest.mark.parametrize("value", [None, "", "http"])
def test_a_port_that_is_not_a_number_is_reported(
        client, services, new_instance, value) -> None:
    good = new_instance("Good", port=9700)
    bad = new_instance("Bad", port=9800)
    cfg = services.store.load_config(bad)
    cfg["Server"]["HttpPort"] = value
    services.store.save_config(bad, cfg)

    assert client.get("/").status_code == 200
    assert services.instances.preflight(good, services.store.load_config(good)) == []
    page = client.get(f"/instances/{bad.id}/edit")
    assert page.status_code == 200 and "HttpPort must be a number" in page.text


@pytest.mark.parametrize("path, value, message", [
    ("MaxPlayers", None, None),           # not said: nothing to check
    ("MaxPlayers", "many", "Max players must be a number"),
    ("MaxPlayers", -1, "Max players must be at least 1"),
])
def test_max_players_is_checked_in_the_file_too(
        services, new_instance, path, value, message) -> None:
    instance = new_instance()
    cfg = services.store.load_config(instance)
    cfg["Server"][path] = value
    errors = services.instances.preflight(instance, cfg)
    assert (message in errors) if message else not errors


def test_freeroam_limits_only_apply_in_freeroam(services, new_instance) -> None:
    instance = new_instance()
    cfg = services.store.load_config(instance)
    cfg["Sessions"]["FreeroamSession"]["Hour"] = 99
    message = "Start hour must be between 0 and 23"
    assert message not in acevo.validate(cfg, None)
    cfg["Event"]["SelectedSessionTypeValue"] = acevo.FREEROAM
    assert message in acevo.validate(cfg, None)


# -- deleting ------------------------------------------------------------------- #


def test_delete_keeps_a_server_whose_container_will_not_go(
        client, services, docker, new_instance) -> None:
    instance = new_instance()
    docker.set_state(instance, "running")
    docker.fail_next["remove"] = "removal already in progress"
    r = client.post(f"/instances/{instance.id}/delete", headers=HX)
    assert r.status_code == 400 and "already in progress" in toasts(r)[0]["message"]
    assert services.store.dir_for(instance.id).exists()


def test_delete_removes_the_container_even_if_stopping_failed(
        client, services, docker, new_instance) -> None:
    instance = new_instance()
    docker.set_state(instance, "running")
    docker.fail_next["stop"] = "stop timed out"
    r = client.post(f"/instances/{instance.id}/delete", headers=HX)
    assert r.status_code == 200
    assert ("remove", instance.id) in docker.calls
    assert not services.store.dir_for(instance.id).exists()


# -- scheduled restarts ---------------------------------------------------------- #


def schedule_section(**overrides) -> dict:
    """The schedule card's fields as the browser posts them."""
    section = {"restart_present": "1", "restart_enabled": "on",
               "restart_times": "04:00, 16:30", "restart_zone": "Europe/Amsterdam",
               "restart_warn_minutes": "5", "restart_days.2": "on",
               "restart_message": "Back in {minutes} minutes"}
    section.update(overrides)
    return {name: value for name, value in section.items() if value is not None}


def test_a_schedule_is_saved_with_the_rest_of_the_form(client, services, created,
                                                       form) -> None:
    r = client.post(f"/instances/{created.id}/edit",
                    data=dict(form, **schedule_section()))
    assert r.status_code == 200, r.status_code
    stored = services.store.get(created.id).restart_schedule
    assert stored == RestartSchedule(enabled=True, times=["04:00", "16:30"],
                                     days=[2], zone="Europe/Amsterdam", warn_minutes=5,
                                     message="Back in {minutes} minutes")


def test_an_unticked_schedule_is_saved_off(client, services, created, form) -> None:
    section = schedule_section(restart_enabled=None, restart_zone=None,
                               restart_warn_minutes=None, restart_message=None)
    client.post(f"/instances/{created.id}/edit", data=dict(form, **section))
    assert services.store.get(created.id).restart_schedule.enabled is False


def test_a_form_from_elsewhere_does_not_clear_a_schedule(client, services, created,
                                                         form) -> None:
    client.post(f"/instances/{created.id}/edit",
                data=dict(form, **schedule_section()))
    # No restart_present: an older or partial form must leave it alone.
    client.post(f"/instances/{created.id}/edit", data=form)
    assert services.store.get(created.id).restart_schedule.enabled is True


def test_a_bad_restart_time_is_refused_and_the_form_comes_back(
        client, services, created, form) -> None:
    r = client.post(f"/instances/{created.id}/edit",
                    data=dict(form, **schedule_section(restart_times="half eight")))
    assert "not a 24-hour HH:MM time" in unescaped(r)
    assert services.store.get(created.id).restart_schedule.times == []
    # What was typed is still on the page.
    assert 'value="half eight"' in r.text


def test_an_unknown_zone_is_refused(client, created, form) -> None:
    r = client.post(f"/instances/{created.id}/edit",
                    data=dict(form, **schedule_section(restart_zone="Europe/X")))
    assert "Unknown time zone" in unescaped(r)


def test_a_rejected_save_keeps_what_was_typed_in_the_schedule(
        client, created, form) -> None:
    """Both halves of one bug: a game field that is not a number bailed out
    before the schedule was read at all, and a schedule with every day unticked
    was not carried back, so the page showed the saved one instead."""
    r = client.post(f"/instances/{created.id}/edit", data=dict(
        form, **schedule_section(restart_times="half eight"),
        **{"Server.MaxPlayers": "soon"}))
    assert "not a 24-hour HH:MM time" in unescaped(r)
    assert 'value="half eight"' in r.text

    no_days = {name: value for name, value in schedule_section().items()
               if not name.startswith("restart_days")}
    r = client.post(f"/instances/{created.id}/edit", data=dict(
        form, **no_days, **{"Server.MaxPlayers": "99"}))
    assert "pit slots" in unescaped(r)
    days = r.text.split('<div class="days"')[1].split("</div>")[0]
    assert "checked" not in days


def test_the_zone_hint_resolves_as_it_is_typed(client, created) -> None:
    url = f"/instances/{created.id}/edit/zone-hint"
    good = client.get(url, params={"restart_zone": "Europe/Amsterdam"}, headers=HX)
    assert "UTC+0" in good.text and "hint-warn" not in good.text
    bad = client.get(url, params={"restart_zone": "Europe/Amsterdan"}, headers=HX)
    assert "not a time zone" in bad.text and "hint-warn" in bad.text


def test_a_card_shows_when_a_server_next_restarts(client, services, docker,
                                                  new_instance) -> None:
    instance = new_instance()
    instance.restart_schedule = RestartSchedule(enabled=True, times=["04:00"],
                                                zone="Europe/Amsterdam")
    services.store.save_meta(instance)
    docker.set_state(instance, "running")

    html = unescaped(client.get("/"))
    assert "Restarts 04:00 Europe/Amsterdam" in html
    assert 'data-testid="next-restart"' in html


def test_a_server_without_a_schedule_shows_nothing(client, new_instance) -> None:
    new_instance()
    assert "next-restart" not in client.get("/").text


def test_a_stopped_server_is_not_counting_down_to_a_restart(
        client, services, docker, new_instance) -> None:
    """The schedule says nothing about starting a server, so a stopped one has no
    restart coming."""
    instance = new_instance()
    instance.restart_schedule = RestartSchedule(enabled=True, times=["04:00"])
    services.store.save_meta(instance)
    docker.set_state(instance, "exited")
    assert "next-restart" not in client.get("/").text
