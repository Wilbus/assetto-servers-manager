"""The settings page's section menu: built from the cards, beside the form."""

from __future__ import annotations

from playwright.sync_api import expect

from app.games import ac

MODE = '[name="Event.SelectedSessionTypeValue"]'


def menu(page):
    return page.get_by_test_id("section-menu").get_by_role("button")


def headings(page) -> list[str]:
    return [text.strip() for text in
            page.locator("#edit-form [data-collapse-key] h2").all_text_contents()]


def test_the_menu_lists_the_cards_of_each_game(signed_in, services, new_instance) -> None:
    for instance, own in ((new_instance(), "Log levels"),
                          (services.instances.create("AC One", None, ac.KEY), "Realism")):
        page = signed_in.goto(f"/instances/{instance.id}/edit")
        expect(menu(page)).to_have_text(headings(page))
        expect(menu(page).filter(has_text=own)).to_be_visible()
        expect(menu(page).first).to_have_attribute("aria-current", "true")


def test_an_entry_opens_its_card_and_goes_there(signed_in, new_instance) -> None:
    page = signed_in.goto(f"/instances/{new_instance().id}/edit")
    body = page.locator("#card-body-logging")
    page.locator('[data-collapse-key="logging"] [data-collapse-toggle]').click()
    expect(body).to_be_hidden()
    page.evaluate("window.scrollTo(0, 0)")

    entry = menu(page).filter(has_text="Log levels")
    entry.click()
    expect(body).to_be_visible()
    expect(page.locator('[data-collapse-key="logging"] h2')).to_be_in_viewport()
    expect(entry).to_have_attribute("aria-current", "true")
    expect(page.locator('.section-menu [aria-current]')).to_have_count(1)
    # Looking around is not an edit.
    expect(page.get_by_test_id("dirty")).to_be_hidden()

    # It is remembered as open, as if the card's own toggle had been used.
    page.reload()
    expect(body).to_be_visible()


def test_scrolling_marks_the_section_in_view(signed_in, new_instance) -> None:
    page = signed_in.goto(f"/instances/{new_instance().id}/edit")
    page.evaluate("""() => document.querySelector('[data-collapse-key="cars"]')
                     .scrollIntoView({block: 'start'})""")
    expect(menu(page).filter(has_text="Cars")).to_have_attribute("aria-current", "true")
    expect(menu(page).first).not_to_have_attribute("aria-current", "true")


def test_the_menu_follows_the_mode_and_survives_a_save(signed_in, new_instance) -> None:
    page = signed_in.goto(f"/instances/{new_instance().id}/edit")
    expect(menu(page).filter(has_text="Sessions")).to_have_count(1)
    page.locator(MODE).select_option("GameModeType_FREEROAM")
    expect(menu(page).filter(has_text="Freeroam")).to_have_count(1)
    expect(menu(page).filter(has_text="Sessions")).to_have_count(0)
    signed_in.settled()

    page.get_by_test_id("save").click()
    signed_in.toast("Saved")
    expect(menu(page)).to_have_text(headings(page))


def test_a_narrow_screen_has_no_menu(signed_in, new_instance) -> None:
    signed_in.page.set_viewport_size({"width": 800, "height": 900})
    page = signed_in.goto(f"/instances/{new_instance().id}/edit")
    expect(page.get_by_test_id("section-menu")).to_be_hidden()
