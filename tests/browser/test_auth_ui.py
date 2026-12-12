"""Signing in and out in a real browser."""

from __future__ import annotations

from playwright.sync_api import expect


def test_wrong_password_shows_an_error(ui) -> None:
    page = ui.goto("/login")
    page.fill("#password", "wrong")
    page.click("button[type=submit]")
    expect(page.get_by_test_id("login-error")).to_have_text("Incorrect password.")


def test_anonymous_visit_lands_on_login_then_home(ui) -> None:
    page = ui.goto("/mods")
    expect(page).to_have_url(ui.url("/login"))
    ui.login()
    expect(page.get_by_role("heading", name="Servers", exact=True)).to_be_visible()


def test_sign_out(signed_in) -> None:
    page = signed_in.page
    page.get_by_role("button", name="Sign out").click()
    expect(page).to_have_url(signed_in.url("/login"))
    signed_in.goto("/")
    expect(page).to_have_url(signed_in.url("/login"))


def test_navigation_marks_the_current_page(signed_in) -> None:
    page = signed_in.page
    nav = page.get_by_role("navigation", name="Main")
    expect(nav.get_by_role("link", name="Servers")).to_have_attribute("aria-current", "page")
    nav.get_by_role("link", name="Mods").click()
    expect(page).to_have_url(signed_in.url("/mods"))
    expect(nav.get_by_role("link", name="Mods")).to_have_attribute("aria-current", "page")
    nav.get_by_role("link", name="Steam").click()
    expect(nav.get_by_role("link", name="Steam")).to_have_attribute("aria-current", "page")
