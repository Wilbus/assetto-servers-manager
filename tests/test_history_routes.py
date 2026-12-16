"""The Players dialog's History tab, and a server's history lasting as long as the
server does: through manager restarts, gone with a delete."""

from __future__ import annotations

import html
import json
import re
import time

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.history import PlayerHistory
from helpers import login

HX = {"HX-Request": "true"}


def chart(page: str) -> dict:
    match = re.search(r"data-chart='([^']*)'", page)
    assert match, "no chart on the page"
    return json.loads(html.unescape(match.group(1)))


def current_tab(page: str) -> str:
    [tab] = re.findall(r'data-testid="tab-(\w+)"\s+aria-current="true"', page)
    return tab


def test_the_history_tab_carries_the_recorded_counts(client, services,
                                                     new_instance) -> None:
    instance = new_instance("COTA")
    now = int(time.time())
    services.history.record(now - 600, {instance.id: 3})
    services.history.record(now - 60, {instance.id: 5})

    r = client.get(f"/instances/{instance.id}/history", headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    assert current_tab(r.text) == "history"
    assert 'data-testid="players-table"' not in r.text and "<table" not in r.text
    data = chart(r.text)
    assert data["range"] == "24h" and data["bucket"] == 300
    assert [n for _, n in data["points"]] == [3, 5]
    assert 'data-testid="history-peak">5<' in r.text
    assert "highest count per 5 minutes" in r.text
    # It keeps its range when it re-fetches itself.
    assert f'hx-get="/instances/{instance.id}/history?range=24h"' in r.text


def test_a_range_can_be_chosen(client, services, new_instance) -> None:
    instance = new_instance()
    services.history.record(int(time.time()) - 3 * 86400, {instance.id: 4})
    day = client.get(f"/instances/{instance.id}/history?range=24h", headers=HX).text
    assert 'data-testid="history-empty"' in day
    week = client.get(f"/instances/{instance.id}/history?range=7d", headers=HX).text
    assert chart(week)["bucket"] == 1800 and chart(week)["range"] == "7d"
    assert re.search(r'data-testid="range-7d"\s+aria-current="true"', week)


def test_an_unknown_range_is_the_last_24_hours(client, new_instance) -> None:
    instance = new_instance()
    page = client.get(f"/instances/{instance.id}/history?range=forever", headers=HX).text
    assert 'data-range="24h"' in page


def test_nothing_recorded_yet(client, new_instance) -> None:
    instance = new_instance()
    page = client.get(f"/instances/{instance.id}/history?range=all", headers=HX).text
    assert "No player counts recorded yet." in page
    assert "data-chart" not in page


def test_the_players_tab_is_the_list(client, new_instance) -> None:
    instance = new_instance()
    page = client.get(f"/instances/{instance.id}/players", headers=HX).text
    assert current_tab(page) == "players"
    assert "data-chart" not in page
    assert f'hx-get="/instances/{instance.id}/history"' in page


def test_without_htmx_the_history_is_a_page(client, services, new_instance) -> None:
    instance = new_instance()
    services.history.record(int(time.time()) - 60, {instance.id: 2})
    r = client.get(f"/instances/{instance.id}/history")
    assert "<html" in r.text and "<h1>Players</h1>" in r.text
    assert "history-chart.js" in r.text
    assert f'href="/instances/{instance.id}/players"' in r.text
    assert f'href="/instances/{instance.id}/history?range=7d"' in r.text


def test_an_unknown_instance_is_404(client) -> None:
    assert client.get("/instances/nope/history").status_code == 404


def test_an_unreadable_history_is_said_not_a_500(settings, docker, players,
                                                 tmp_path) -> None:
    (tmp_path / "not-a-file").mkdir()
    app = create_app(settings, docker=docker, players=players,
                     history=PlayerHistory(tmp_path / "not-a-file"))
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        instance = app.state.services.store.create(name="COTA")
        r = client.get(f"/instances/{instance.id}/history", headers=HX)
    assert r.status_code == 200
    assert 'data-testid="history-error"' in r.text and "not-a-file" in r.text


def test_the_history_survives_a_manager_restart(settings, docker, players,
                                                new_instance, services) -> None:
    instance = new_instance("COTA")
    services.history.record(int(time.time()) - 60, {instance.id: 7})
    services.history.close()

    restarted = create_app(settings, docker=docker, players=players)
    with TestClient(restarted, follow_redirects=False) as client:
        login(client)
        page = client.get(f"/instances/{instance.id}/history", headers=HX).text
    assert [n for _, n in chart(page)["points"]] == [7]


def test_deleting_a_server_deletes_its_history(client, services, new_instance) -> None:
    instance = new_instance("COTA")
    other = new_instance("Spa", port=9710)
    now = int(time.time())
    services.history.record(now - 60, {instance.id: 4, other.id: 1})
    services.history.compact(now + 200 * 86400)  # some rolled up as well
    services.history.record(now, {instance.id: 2})

    assert client.post(f"/instances/{instance.id}/delete", headers=HX).status_code == 200
    assert services.history.first_sample(instance.id) is None
    assert services.history.first_sample(other.id) is not None

    # A new server of the same name gets the same id, and starts with nothing.
    again = services.instances.create("COTA", None)
    assert again.id == instance.id
    page = client.get(f"/instances/{again.id}/history?range=all", headers=HX).text
    assert "No player counts recorded yet." in page


def test_a_new_server_never_inherits_an_old_history(client, services) -> None:
    """A directory removed by hand was never forgotten; the id's next server
    must not show what it left."""
    services.history.record(int(time.time()) - 60, {"cota": 9})
    instance = services.instances.create("COTA", None)
    assert instance.id == "cota"
    assert services.history.first_sample("cota") is None


def test_a_failed_delete_keeps_the_history(client, services, docker,
                                           new_instance) -> None:
    instance = new_instance("COTA")
    docker.set_state(instance, "running")
    services.history.record(int(time.time()) - 60, {instance.id: 4})
    docker.fail_next["remove"] = "container is stuck"
    client.post(f"/instances/{instance.id}/delete", headers=HX)
    assert services.store.get(instance.id)  # still listed
    assert services.history.first_sample(instance.id) is not None
