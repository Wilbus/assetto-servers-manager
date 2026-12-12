"""The Players list: names from the followed log, laps outside freeroam."""

from __future__ import annotations

import html

import pytest

from helpers import (
    AVA,
    CAR_A,
    CAR_C,
    SAM,
    car_line,
    join_line,
    lap_line,
    launch_line,
    leaderboard_lines,
    wait_for,
)

HX = {"HX-Request": "true"}


def set_messages_level(services, instance, level: str) -> None:
    cfg = services.store.load_config(instance)
    # Stamped as the edit form saves it, so "default" is a choice (see acevo_args).
    cfg["Debug"] = {"MessagesLog": level, "LogLevelsVersion": 2}
    services.store.save_config(instance, cfg)


def set_mode(services, instance, mode: str) -> None:
    cfg = services.store.load_config(instance)
    cfg["Event"]["SelectedSessionTypeValue"] = mode
    services.store.save_config(instance, cfg)


def follow(services, instance) -> None:
    """Have the watcher pick the server up now, and wait for its first lines."""
    services.roster.sync()
    wait_for(lambda: services.roster.snapshot(instance) is not None)


@pytest.fixture
def server(services, docker, game_server, new_instance):
    instance = new_instance("COTA", http_port=game_server.port)
    docker.logs[instance.id] = [
        launch_line(),
        join_line("Ava Racer", AVA, CAR_A), join_line("Sam Drift", SAM, CAR_C),
        lap_line(CAR_A, "1:58.250"), lap_line(CAR_C, "1:57.900"),
        lap_line(CAR_A, "1:59.000"), car_line((CAR_A, AVA, "BMW M2 <Coupe>")),
    ]
    game_server.clients = 2
    docker.set_state(instance, "running")
    return instance


def test_lists_drivers_with_laps_fastest_first(client, services, server) -> None:
    set_mode(services, server, "GameModeType_PRACTICE")
    follow(services, server)
    r = client.get(f"/instances/{server.id}/players", headers=HX)
    assert r.status_code == 200
    html = r.text
    assert 'data-testid="players-list"' in html and "<html" not in html
    assert html.index("Sam Drift") < html.index("Ava Racer")  # 1:57.900 first
    assert "<th class=\"num\">Best</th>" in html
    assert "1:57.900" in html and "1:58.250" in html and "1:59.000" in html
    assert f"https://steamcommunity.com/profiles/{AVA}" in html
    assert 'class="num mono fastest"' in html
    assert "players-mismatch" not in html  # the server counts 2, the log names 2


def test_freeroam_has_no_lap_columns(client, services, server) -> None:
    set_mode(services, server, "GameModeType_FREEROAM")
    follow(services, server)
    html = client.get(f"/instances/{server.id}/players", headers=HX).text
    assert "Ava Racer" in html and "Sam Drift" in html
    assert "Best" not in html and "Laps" not in html
    assert html.index("Ava Racer") < html.index("Sam Drift")  # join order


def cars_shown(html: str) -> list[str]:
    return [cell.split(">", 1)[1].split("</td>", 1)[0].strip()
            for cell in html.split('data-testid="car"')[1:]]


@pytest.mark.parametrize("mode", ["GameModeType_PRACTICE", "GameModeType_FREEROAM"])
def test_each_driver_is_listed_with_their_car(client, services, server, mode) -> None:
    set_mode(services, server, mode)
    follow(services, server)
    html = client.get(f"/instances/{server.id}/players", headers=HX).text
    assert "<th>Car</th>" in html
    assert sorted(cars_shown(html)) == ["BMW M2 &lt;Coupe&gt;", "—"]
    assert "players-no-cars" not in html  # messages defaults to Debug


def advice(page: str) -> str | None:
    if 'data-testid="players-no-cars"' not in page:
        return None
    return " ".join(html.unescape(page.split('data-testid="players-no-cars"', 1)[1]
                                 .split("</div>", 1)[0]).split())


@pytest.mark.parametrize("flags, saved, says", [
    # The running server's flags decide; the saved level only changes the advice.
    ("-log_debug=gameplay,messages", "info", None),
    ("-log_trace=messages -log_debug=gameplay", "info", None),
    ("-log_debug=gameplay", "debug", "Restart to apply them"),
    ("", "debug", "Restart to apply them"),
    ("-log_debug=gameplay", "info", "Change it in this server's settings"),
    ("-log_debug=messages -log_info=messages", "default",  # the last flag wins
     "Change it in this server's settings"),
])
def test_a_run_that_hides_cars_is_pointed_out(client, services, docker, server,
                                              flags, saved, says) -> None:
    docker.logs[server.id][0] = launch_line(flags)
    set_messages_level(services, server, saved)
    follow(services, server)
    html = client.get(f"/instances/{server.id}/players", headers=HX).text
    if says is None:
        assert advice(html) is None
    else:
        assert says in advice(html) and f"/instances/{server.id}/edit" in advice(html)


def test_no_advice_until_the_run_says(client, services, docker, server) -> None:
    del docker.logs[server.id][0]  # the entrypoint's line rotated away
    set_messages_level(services, server, "info")
    follow(services, server)
    html = client.get(f"/instances/{server.id}/players", headers=HX).text
    assert advice(html) is None


def test_a_broken_debug_block_still_lists_players(client, services, docker,
                                                  server) -> None:
    docker.logs[server.id][0] = launch_line("")
    cfg = services.store.load_config(server)
    cfg["Debug"] = None
    services.store.save_config(server, cfg)
    follow(services, server)
    r = client.get(f"/instances/{server.id}/players", headers=HX)
    assert r.status_code == 200 and "Ava Racer" in r.text
    assert "Restart to apply them" in advice(r.text)


def test_a_count_mismatch_is_pointed_out(client, services, server, game_server) -> None:
    follow(services, server)
    game_server.clients = 3
    html = client.get(f"/instances/{server.id}/players", headers=HX).text
    assert 'data-testid="players-mismatch"' in html
    assert "The server reports 3 connected" in html


def test_a_stopped_server_says_so(client, docker, new_instance) -> None:
    instance = new_instance()
    docker.set_state(instance, "exited")
    html = client.get(f"/instances/{instance.id}/players", headers=HX).text
    assert "The server is not running." in html


def test_no_one_connected(client, services, docker, game_server, new_instance) -> None:
    instance = new_instance(http_port=game_server.port)
    docker.set_state(instance, "running")
    follow(services, instance)
    html = client.get(f"/instances/{instance.id}/players", headers=HX).text
    assert "No one is connected." in html


def test_without_htmx_it_is_a_page(client, services, server) -> None:
    follow(services, server)
    r = client.get(f"/instances/{server.id}/players")
    assert "<html" in r.text and "<h1>Players</h1>" in r.text
    assert "Ava Racer" in r.text


def test_cards_have_a_players_button(client, server) -> None:
    html = client.get("/").text
    assert f'hx-get="/instances/{server.id}/players"' in html
    assert 'id="players-dialog"' in html


def test_unknown_instance_is_404(client) -> None:
    assert client.get("/instances/nope/players").status_code == 404


def test_a_cut_lap_is_struck_through_and_not_best(client, services, docker,
                                                  game_server, new_instance) -> None:
    instance = new_instance("COTA", http_port=game_server.port)
    docker.logs[instance.id] = [
        join_line("Ava Racer", AVA, CAR_A), lap_line(CAR_A, "02:43.419"),
        *leaderboard_lines((CAR_A, 163_419, 1)),
    ]
    game_server.clients = 1
    docker.set_state(instance, "running")
    set_mode(services, instance, "GameModeType_PRACTICE")
    follow(services, instance)
    html = client.get(f"/instances/{instance.id}/players", headers=HX).text
    assert 'data-testid="invalid"' in html and "2:43.419</s>" in html
    best = html.split('data-testid="best">', 1)[1].split("</td>", 1)[0]
    assert best.strip() == "—"
