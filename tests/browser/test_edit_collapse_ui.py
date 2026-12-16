"""The edit form's cards collapse to their heading and remember it per server.

Every card on the edit page gets a toggle at the top of the box. Collapsing hides
the body with CSS (the fields stay in the form, so a save keeps every value), and
the state is remembered in sessionStorage per instance, re-applied after the
mode/track swap and after a save swaps the whole form back in.
"""

from __future__ import annotations

from playwright.sync_api import expect

MODE = '[name="Event.SelectedSessionTypeValue"]'
MAX_PLAYERS = '[name="Server.MaxPlayers"]'

# The keys the edit form renders in practice mode (a fresh instance), in page
# order. Switching to freeroam swaps in a Freeroam card and drops Sessions.
PRACTICE_KEYS = ["instance", "restart", "server", "event", "sessions",
                 "cars", "debug", "logging"]


def open_edit(signed_in, instance):
    page = signed_in.goto(f"/instances/{instance.id}/edit")
    expect(page.get_by_test_id("car-count")).not_to_be_empty()  # Alpine is up
    return page


def card(page, key):
    return page.locator(f'[data-collapse-key="{key}"]')


def toggle(page, key):
    return card(page, key).locator("[data-collapse-toggle]")


def body(page, key):
    return page.locator(f"#card-body-{key}")


def collapse_all(page) -> None:
    for key in PRACTICE_KEYS:
        toggle(page, key).click()


# -- markup ------------------------------------------------------------------------


def test_every_card_has_a_toggle_pointing_at_its_body(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    for key in PRACTICE_KEYS:
        # A visible toggle at the top of the box, expanded to start.
        expect(toggle(page, key)).to_be_visible()
        expect(toggle(page, key)).to_have_attribute("aria-expanded", "true")
        # It names the card's body, and that id exists and is on the page.
        expect(toggle(page, key)).to_have_attribute("aria-controls", f"card-body-{key}")
        expect(body(page, key)).to_be_attached()
        expect(body(page, key)).to_be_visible()
        # The toggle is a button that cannot submit the form.
        expect(toggle(page, key)).to_have_attribute("type", "button")


# -- collapse / expand ---------------------------------------------------------------


def test_collapsing_and_expanding_a_card_leaves_the_others_alone(
        signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    debug_body, debug_toggle = body(page, "debug"), toggle(page, "debug")

    expect(debug_body).to_be_visible()
    expect(debug_toggle).to_have_attribute("aria-expanded", "true")

    debug_toggle.click()
    expect(debug_body).to_be_hidden()
    expect(debug_toggle).to_have_attribute("aria-expanded", "false")
    expect(debug_toggle).to_have_attribute("aria-label", "Expand Debug")
    expect(debug_toggle).to_have_attribute("title", "Expand")

    # A sibling card is untouched.
    expect(body(page, "server")).to_be_visible()
    expect(toggle(page, "server")).to_have_attribute("aria-expanded", "true")
    expect(toggle(page, "server")).to_have_attribute("aria-label", "Collapse Server")

    debug_toggle.click()
    expect(debug_body).to_be_visible()
    expect(debug_toggle).to_have_attribute("aria-expanded", "true")
    expect(debug_toggle).to_have_attribute("aria-label", "Collapse Debug")


# -- collapsing is not an edit ---------------------------------------------------------


def test_collapsing_does_not_mark_the_form_dirty(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    dirty = page.get_by_test_id("dirty")
    expect(dirty).to_be_hidden()
    collapse_all(page)
    expect(dirty).to_be_hidden()


# -- a collapsed card still saves every value (the regression guard) -------------------


def test_a_collapsed_card_still_saves_every_value(
        signed_in, new_instance, services) -> None:
    """The guard against collapsing hiding fields by removing or disabling them:
    a field the POST does not carry reads as unset, and a missing checkbox reads
    as false, so a collapse that dropped nodes would quietly flip settings off."""
    instance = new_instance()
    page = open_edit(signed_in, instance)

    # Something distinctive in several sections, while they are all expanded.
    page.fill('[name="Server.ServerName"]', "Collapsed Save")
    page.fill(MAX_PLAYERS, "20")  # the seed ships 8
    page.locator('[name="Server.IsCycleEnabled"]').check()
    page.get_by_test_id("select-none").click()  # clear the six
    cars = page.get_by_test_id("cars")
    cars.locator('[data-car="preset_695b_mech_1"] input[name=cars]').check()
    cars.locator('[data-car="preset_gtam_mech_1"] input[name=cars]').check()
    page.fill('[name="Sessions.PracticeSession.Length"]', "1234")
    schedule = page.get_by_test_id("restart-schedule")
    schedule.get_by_test_id("restart-enabled").check()
    schedule.get_by_test_id("restart-times").fill("04:00")

    # Collapse every card, then save: nothing may be dropped on the way out.
    collapse_all(page)
    page.get_by_test_id("save").click()
    signed_in.toast("Saved.")

    cfg = services.store.load_config(instance)
    assert cfg["Server"]["ServerName"] == "Collapsed Save"
    assert cfg["Server"]["MaxPlayers"] == 20
    assert cfg["Server"]["IsCycleEnabled"] is True
    assert sum(1 for c in cfg["Event"]["Cars"] if c.get("is_selected")) == 2
    assert cfg["Sessions"]["PracticeSession"]["Length"] == 1234
    stored = services.store.get(instance.id).restart_schedule
    assert stored.enabled and stored.times == ["04:00"]


# -- the state is remembered -------------------------------------------------------------


def test_collapse_state_survives_the_mode_swap(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    toggle(page, "server").click()
    expect(body(page, "server")).to_be_hidden()
    signed_in.mark_page()

    page.select_option(MODE, "GameModeType_FREEROAM")
    signed_in.settled()
    # The fragment swapped in fresh (expanded) markup; the state was re-applied.
    expect(body(page, "server")).to_be_hidden()
    expect(body(page, "freeroam")).to_be_visible()  # the new card starts open
    signed_in.assert_not_reloaded()


def test_collapse_state_survives_a_save(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    toggle(page, "debug").click()
    page.fill('[name="Server.ServerName"]', "Persist Check")
    signed_in.mark_page()
    page.get_by_test_id("save").click()
    signed_in.toast("Saved.")
    # The whole form was swapped back in; the collapsed card stayed collapsed.
    expect(body(page, "debug")).to_be_hidden()
    expect(body(page, "server")).to_be_visible()
    signed_in.assert_not_reloaded()


def test_collapse_state_survives_a_rejected_save(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    toggle(page, "debug").click()
    page.fill('[name="Server.ServerName"]', "")  # refused: must not be empty
    signed_in.mark_page()
    page.get_by_test_id("save").click()
    expect(page.get_by_test_id("errors")).to_be_visible()
    signed_in.settled()
    expect(body(page, "debug")).to_be_hidden()
    signed_in.assert_not_reloaded()


def test_collapse_state_survives_a_reload(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())
    toggle(page, "logging").click()
    page.reload()
    expect(body(page, "logging")).to_be_hidden()
    expect(body(page, "server")).to_be_visible()


def test_collapse_state_is_per_server(signed_in, new_instance) -> None:
    first = new_instance("First Server")
    second = new_instance("Second Server")
    page = open_edit(signed_in, first)
    toggle(page, "debug").click()

    page = open_edit(signed_in, second)
    expect(body(page, "debug")).to_be_visible()  # the other server is untouched

    page = signed_in.goto(f"/instances/{first.id}/edit")
    expect(body(page, "debug")).to_be_hidden()  # and this one is remembered


# -- keyboard and assistive technology ---------------------------------------------------


def test_a_collapsed_cards_fields_cannot_be_focused(signed_in, new_instance) -> None:
    page = open_edit(signed_in, new_instance())

    # The toggle is a real button: it can take focus, so it is in the tab order.
    debug_toggle = toggle(page, "debug")
    debug_toggle.focus()
    expect(debug_toggle).to_be_focused()

    field = page.locator("#card-body-debug input").first
    expect(field).to_be_visible()
    field.focus()
    expect(field).to_be_focused()  # expanded, the field can be focused

    debug_toggle.click()
    expect(field).to_be_hidden()

    # Collapsed, the field is display:none: focus() is a no-op and Tab skips it,
    # so the active element never lands inside the collapsed body.
    page.evaluate("document.querySelector('#card-body-debug input').focus()")
    expect(field).not_to_be_focused()
    assert page.evaluate(
        "document.getElementById('card-body-debug').contains(document.activeElement)"
    ) is False
