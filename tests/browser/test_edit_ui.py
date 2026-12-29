"""The edit form: live mode/track switching, the car table, saving, validation."""

from __future__ import annotations

from playwright.sync_api import expect

from conftest import POLL_WAIT

MODE = '[name="Event.SelectedSessionTypeValue"]'
TRACK = '[name="Event.SelectedTrackValue"]'
SPAWN = '[name="Sessions.FreeroamSession.SelectedSpawnValue"]'
MAX_PLAYERS = '[name="Server.MaxPlayers"]'


def open_edit(signed_in, instance):
    page = signed_in.goto(f"/instances/{instance.id}/edit")
    expect(page.get_by_test_id("car-count")).not_to_be_empty()  # Alpine is up
    return page


def test_mode_switch_swaps_tracks_sections_and_sessions(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    signed_in.mark_page()
    sessions = page.locator('[data-section="Sessions"]')
    expect(sessions.locator("tr.inactive")).to_have_count(3)  # practice only

    page.select_option(MODE, "GameModeType_RACE_WEEKEND")
    signed_in.settled()
    expect(page.locator(f"{TRACK} option[value*='GP Race']")).to_have_count(2)
    expect(sessions.locator("tr.inactive")).to_have_count(0)

    page.select_option(MODE, "GameModeType_FREEROAM")
    signed_in.settled()
    expect(page.locator('[data-section="Freeroam"]')).to_be_visible()
    expect(page.locator(TRACK)).to_contain_text("Eifel")
    expect(page.locator(SPAWN)).to_contain_text("Adenau")
    expect(page.locator('[data-section="Sessions"]')).to_have_count(0)
    signed_in.assert_not_reloaded()


def test_typed_values_survive_a_mode_switch(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    page.fill(MAX_PLAYERS, "20")
    page.fill('[name="Sessions.PracticeSession.Length"]', "1234")
    page.select_option(MODE, "GameModeType_RACE_WEEKEND")
    signed_in.settled()
    expect(page.locator(f"{TRACK} option[value*='GP Race']")).to_have_count(2)
    expect(page.locator(MAX_PLAYERS)).to_have_value("20")
    expect(page.locator('[name="Sessions.PracticeSession.Length"]')).to_have_value("1234")


def test_track_change_updates_the_spawns(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    page.select_option(MODE, "GameModeType_FREEROAM")
    signed_in.settled()
    expect(page.locator(SPAWN)).to_contain_text("Adenau")
    page.select_option(TRACK, label="Test Island — Coast (40 pits, 0 m)")
    signed_in.settled()
    expect(page.locator(SPAWN)).to_contain_text("Harbour")
    expect(page.locator(SPAWN)).not_to_contain_text("Adenau")


def test_car_filter_and_bulk_selection(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    cars = page.get_by_test_id("cars")
    count = page.get_by_test_id("car-count")
    rows = cars.locator("tbody tr")
    expect(count).to_have_text("6 of 6 selected")  # a fresh config selects all

    page.get_by_test_id("select-none").click()
    expect(count).to_have_text("0 of 6 selected")

    page.get_by_test_id("car-filter").fill("alfa")
    expect(rows.locator("visible=true")).to_have_count(2)
    page.get_by_test_id("select-all").click()
    expect(count).to_have_text("2 of 6 selected")

    # Ids match too, not only display names.
    page.get_by_test_id("car-filter").fill("m4gt3")
    expect(rows.locator("visible=true")).to_have_count(1)

    page.get_by_test_id("car-filter").fill("")
    expect(rows.locator("visible=true")).to_have_count(6)
    page.get_by_test_id("selected-only").check()
    expect(rows.locator("visible=true")).to_have_count(2)

    # Ticking a box by hand keeps the count honest.
    page.get_by_test_id("selected-only").uncheck()
    cars.locator('[data-car="preset_m4gt3_mech_1"] input[name=cars]').check()
    expect(count).to_have_text("3 of 6 selected")


def test_filtering_does_not_mark_the_form_dirty(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    page.get_by_test_id("selected-only").check()
    page.get_by_test_id("car-filter").fill("alfa")
    # Once this shows, whatever the clicks above set off has shown as well.
    rows = page.get_by_test_id("cars").locator("tbody tr")
    expect(rows.locator("visible=true")).to_have_count(2)
    expect(page.get_by_test_id("dirty")).to_be_hidden()


def test_save_and_the_dirty_flag(signed_in, new_instance, services) -> None:
    instance = new_instance()
    page = open_edit(signed_in, instance)
    dirty = page.get_by_test_id("dirty")
    expect(dirty).to_be_hidden()

    page.fill('[name="Server.ServerName"]', "Saved From Browser")
    expect(dirty).to_be_visible()
    signed_in.mark_page()
    page.get_by_test_id("save").click()

    signed_in.toast("Saved. Restart the server to apply.")
    expect(dirty).to_be_hidden()
    signed_in.assert_not_reloaded()
    cfg = services.store.load_config(instance)
    assert cfg["Server"]["ServerName"] == "Saved From Browser"


def test_bulk_selection_marks_the_form_dirty(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    page.get_by_test_id("select-none").click()
    expect(page.get_by_test_id("dirty")).to_be_visible()


def test_invalid_save_lists_errors_and_keeps_input(signed_in, new_instance,
                                                   services) -> None:
    instance = new_instance()
    page = open_edit(signed_in, instance)
    page.fill('[name="Server.ServerName"]', "")
    page.fill(MAX_PLAYERS, "99")
    page.get_by_test_id("save").click()

    errors = page.get_by_test_id("errors")
    expect(errors).to_contain_text("Not saved")
    expect(errors).to_contain_text("Server name must not be empty")
    expect(errors).to_contain_text("pit slots")
    expect(page.locator(MAX_PLAYERS)).to_have_value("99")
    toast = signed_in.toast("Not saved")
    expect(toast).to_have_attribute("data-kind", "error")
    assert services.store.load_config(instance)["Server"]["ServerName"] != ""


def test_preview_opens_the_generated_config(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    with page.context.expect_page() as popup_info:
        page.get_by_test_id("preview").click()
    popup = popup_info.value
    expect(popup.locator("body")).to_contain_text("=== -serverconfig ===")


def test_start_from_the_edit_page(signed_in, new_instance, docker, game_server) -> None:
    instance = new_instance(http_port=game_server.port)
    game_server.clients = 1
    page = open_edit(signed_in, instance)
    page.get_by_test_id("start").click()
    expect(page.get_by_test_id("state")).to_have_text("running")
    expect(page.get_by_test_id("players")).to_have_text("1 / 8")
    assert docker.status(instance).running


# -- unsaved changes ------------------------------------------------------------ #


def leave(signed_in) -> list[str]:
    """Click back to the list, staying put if the browser asks. Returns what it
    asked."""
    page, asked = signed_in.page, []

    def stay(dialog):
        asked.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", stay)
    page.locator(".back-link").click()
    page.wait_for_timeout(500)
    page.remove_listener("dialog", stay)
    return asked


def test_a_rejected_save_is_still_unsaved(signed_in, new_instance) -> None:
    instance = new_instance()
    page = open_edit(signed_in, instance)
    page.fill(MAX_PLAYERS, "99")
    page.get_by_test_id("save").click()
    expect(page.get_by_test_id("errors")).to_be_visible()
    signed_in.settled()

    expect(page.get_by_test_id("dirty")).to_be_visible()
    assert leave(signed_in) == ["beforeunload"]
    expect(page).to_have_url(signed_in.url(f"/instances/{instance.id}/edit"))


def test_no_warning_after_a_successful_save(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    for players in ("99", "20"):  # refused first, then accepted
        page.fill(MAX_PLAYERS, players)
        with page.expect_response(lambda r: r.request.method == "POST"):
            page.get_by_test_id("save").click()
        signed_in.settled()

    expect(page.get_by_test_id("dirty")).to_be_hidden()
    assert leave(signed_in) == []
    expect(page).to_have_url(signed_in.url("/"))


def test_start_and_restart_wait_for_a_save(signed_in, new_instance, docker) -> None:
    instance = new_instance()
    page = open_edit(signed_in, instance)
    start = page.get_by_test_id("start")
    expect(start).to_be_enabled()

    page.fill(MAX_PLAYERS, "20")
    expect(start).to_be_disabled()

    # Started elsewhere: the poll swaps in new buttons, which must be held too.
    docker.set_state(instance, "running")
    restart = page.get_by_test_id("restart")
    expect(restart).to_be_disabled(timeout=POLL_WAIT)
    expect(page.get_by_test_id("stop")).to_be_enabled()  # needs no config

    page.get_by_test_id("save").click()
    signed_in.toast("Saved.")
    expect(restart).to_be_enabled()


def test_leaving_messages_below_debug_warns_at_once(signed_in, new_instance,
                                                    services) -> None:
    instance = new_instance()
    url = f"/instances/{instance.id}/edit"
    page = signed_in.goto(url)
    select = page.locator('[id="Debug.MessagesLog"]')
    warning = page.get_by_test_id("warning-Debug.MessagesLog")
    expect(select).to_have_value("debug")
    expect(warning).to_be_hidden()

    select.select_option("info")
    expect(warning).to_contain_text("Must be Debug")
    select.select_option("trace")
    expect(warning).to_be_hidden()

    # Only a warning: the level saves, and the saved page still says so.
    select.select_option("default")
    page.get_by_test_id("save").click()
    expect(page.get_by_test_id("dirty")).to_be_hidden()
    assert services.store.load_config(instance)["Debug"]["MessagesLog"] == "default"
    page = signed_in.goto(url)
    expect(warning).to_be_visible()


# -- scheduled restarts ---------------------------------------------------------- #


def schedule_card(page):
    return page.get_by_test_id("restart-schedule")


def test_the_schedule_card_saves_and_the_list_counts_down(signed_in, new_instance,
                                                          services, docker) -> None:
    instance = new_instance()
    docker.set_state(instance, "running")  # a stopped server counts down to nothing
    page = open_edit(signed_in, instance)
    card = schedule_card(page)
    card.get_by_test_id("restart-enabled").check()
    card.get_by_test_id("restart-times").fill("4:00, 16:30")
    card.get_by_test_id("restart-zone").fill("Europe/Amsterdam")
    card.get_by_test_id("restart-message").fill("Back in {minutes} minutes")
    page.get_by_test_id("save").click()
    signed_in.toast("Saved. Restart the server to apply.")

    stored = services.store.get(instance.id).restart_schedule
    assert stored.enabled and stored.times == ["04:00", "16:30"]
    assert stored.zone == "Europe/Amsterdam"
    assert stored.message == "Back in {minutes} minutes"

    # Whichever of the two comes first, the card counts down to it in its zone.
    page.goto(signed_in.url("/"))
    card_on_list = page.locator(f'[data-testid="instance-card"]'
                                f'[data-instance="{instance.id}"]')
    expect(card_on_list.get_by_test_id("next-restart")).to_contain_text(
        "Restarts ")
    expect(card_on_list.get_by_test_id("next-restart")).to_contain_text(
        "Europe/Amsterdam · in ")


def type_zone(page, text: str) -> None:
    """Typed rather than filled: the hint follows keys, and a blur."""
    zone = page.get_by_test_id("restart-zone")
    zone.click()
    zone.fill("")
    zone.type(text, delay=10)


def test_a_misspelled_zone_is_flagged_as_it_is_typed(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    hint = page.get_by_test_id("zone-hint")

    type_zone(page, "Europe/Amsterdan")
    expect(hint).to_contain_text("not a time zone")
    type_zone(page, "Europe/Amsterdam")
    expect(hint).to_contain_text("UTC+")
    expect(hint).not_to_contain_text("not a time zone")


def test_a_bad_restart_time_is_refused_and_keeps_what_was_typed(
        signed_in, new_instance, services) -> None:
    instance = new_instance()
    page = open_edit(signed_in, instance)
    card = schedule_card(page)
    card.get_by_test_id("restart-enabled").check()
    card.get_by_test_id("restart-times").fill("half eight")
    page.get_by_test_id("save").click()

    expect(page.get_by_test_id("errors")).to_contain_text("not a 24-hour HH:MM time")
    expect(card.get_by_test_id("restart-times")).to_have_value("half eight")
    assert services.store.get(instance.id).restart_schedule.times == []
