"""The server list: creating, the live status band, lifecycle actions, deletion."""

from __future__ import annotations

from playwright.sync_api import expect

from conftest import POLL_WAIT


def card(page, instance):
    return page.locator(f'[data-testid="instance-card"][data-instance="{instance.id}"]')


def test_empty_state_leads_to_create(signed_in) -> None:
    page = signed_in.page
    expect(page.get_by_test_id("empty")).to_be_visible()
    page.get_by_test_id("empty").get_by_role("link", name="New server").click()
    page.fill("#name", "COTA practice")
    page.get_by_role("button", name="Create").click()
    expect(page).to_have_url(signed_in.url("/instances/cota-practice/edit"))
    signed_in.toast("Created COTA practice")
    expect(page.get_by_role("heading", name="COTA practice")).to_be_visible()


def test_start_stop_restart_without_reloading(signed_in, new_instance, docker) -> None:
    instance = new_instance("Practice")
    page = signed_in.goto("/")
    signed_in.mark_page()
    c = card(page, instance)
    expect(c.get_by_test_id("state")).to_have_text("missing")

    c.get_by_test_id("start").click()
    expect(c.get_by_test_id("state")).to_have_text("running")
    signed_in.toast("Started Practice.")
    assert docker.status(instance).running

    c.get_by_test_id("restart").click()
    signed_in.toast("Restarted Practice.")

    c.get_by_test_id("stop").click()
    expect(c.get_by_test_id("state")).to_have_text("stopped")
    expect(c.get_by_test_id("start")).to_be_visible()
    signed_in.assert_not_reloaded()


def test_failed_start_shows_an_error_toast(signed_in, new_instance, docker) -> None:
    instance = new_instance("Practice")
    docker.fail_next["start"] = "port is already allocated"
    page = signed_in.goto("/")
    card(page, instance).get_by_test_id("start").click()
    toast = signed_in.toast("port is already allocated")
    expect(toast).to_have_attribute("data-kind", "error")
    expect(card(page, instance).get_by_test_id("state")).to_have_text("missing")


def test_refused_start_lands_on_the_edit_page_with_reasons(signed_in, new_instance) -> None:
    new_instance("First", port=9750)
    second = new_instance("Second", port=9750)
    page = signed_in.goto("/")
    card(page, second).get_by_test_id("start").click()
    expect(page).to_have_url(signed_in.url(f"/instances/{second.id}/edit"))
    signed_in.toast("Second cannot start")
    expect(page.get_by_test_id("errors")).to_contain_text("already used by 'First'")


def test_player_count_updates_live(signed_in, new_instance, docker, game_server) -> None:
    instance = new_instance("Practice", http_port=game_server.port)
    docker.set_state(instance, "running")
    game_server.clients = 2
    page = signed_in.goto("/")
    players = card(page, instance).get_by_test_id("players")
    expect(players).to_have_text("2 / 8")
    signed_in.mark_page()

    game_server.clients = 6
    expect(players).to_have_text("6 / 8", timeout=POLL_WAIT)

    docker.set_state(instance, "exited")  # stopped elsewhere: the poll notices
    expect(players).to_have_text("—", timeout=POLL_WAIT)
    expect(card(page, instance).get_by_test_id("start")).to_be_visible()
    signed_in.assert_not_reloaded()


def test_delete_asks_first_even_with_a_quote_in_the_name(signed_in, new_instance,
                                                          services) -> None:
    keep = new_instance("Keeper", port=9800)
    instance = new_instance("Bob's server")
    page = signed_in.goto("/")
    dialog = page.get_by_test_id("confirm-dialog")

    card(page, instance).get_by_test_id("delete").click()
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Delete Bob's server?")
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_be_hidden()
    expect(card(page, instance)).to_be_visible()
    assert services.store.dir_for(instance.id).exists()

    card(page, instance).get_by_test_id("delete").click()
    dialog.get_by_role("button", name="Delete").click()
    expect(card(page, instance)).to_have_count(0)
    signed_in.toast("Deleted Bob's server.")
    assert not services.store.dir_for(instance.id).exists()
    expect(card(page, keep)).to_be_visible()


def test_deleting_the_last_server_shows_the_empty_state(signed_in, new_instance) -> None:
    instance = new_instance("Only")
    page = signed_in.goto("/")
    card(page, instance).get_by_test_id("delete").click()
    page.get_by_test_id("confirm-dialog").get_by_role("button", name="Delete").click()
    expect(page.get_by_test_id("empty")).to_be_visible()


def test_toasts_can_be_dismissed(signed_in, new_instance) -> None:
    instance = new_instance("Practice")
    page = signed_in.goto("/")
    card(page, instance).get_by_test_id("start").click()
    toast = signed_in.toast("Started Practice.")
    toast.get_by_role("button", name="Dismiss").click()
    expect(toast).to_have_count(0)


def test_unknown_instance_page(signed_in) -> None:
    page = signed_in.goto("/instances/nope/edit")
    expect(page.get_by_test_id("error-page")).to_contain_text("No such instance")
