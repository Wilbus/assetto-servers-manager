"""The Steam page against the fake steamcmd: a live job log, Steam Guard, cancel."""

from __future__ import annotations

import shutil

import pytest
from playwright.sync_api import expect

from helpers import TESTS, make_settings

FAKE_STEAMCMD = TESTS / "fake_steamcmd" / "steamcmd.sh"


@pytest.fixture
def settings(tmp_path):
    """A library with credentials and the fake steamcmd already "installed"."""
    settings = make_settings(tmp_path, steam_user="tester", steam_pass="pw")
    target = settings.library_dir / "steamcmd" / "steamcmd.sh"
    target.parent.mkdir(parents=True)
    shutil.copy(FAKE_STEAMCMD, target)
    target.chmod(0o755)
    return settings


def knobs(settings, **values) -> None:
    (settings.library_dir / "steamcmd" / "fake.env").write_text(
        "".join(f"{k}={v}\n" for k, v in values.items()))


def test_idle_page(signed_in) -> None:
    page = signed_in.goto("/steam")
    expect(page.get_by_text("No Steam job has run since the manager started.")).to_be_visible()
    expect(page.get_by_test_id("joblog")).to_be_hidden()
    expect(page.get_by_test_id("install")).to_be_enabled()


def test_install_with_steam_guard(signed_in, settings) -> None:
    knobs(settings, FAKE_STEP_LINES=3, FAKE_STEP_DELAY=0.05, FAKE_NEEDS_GUARD=1,
          FAKE_EXIT=0)
    page = signed_in.goto("/steam")
    signed_in.mark_page()
    page.get_by_test_id("install").click()
    signed_in.toast("Started installing Assetto Corsa EVO.")

    log = page.get_by_test_id("joblog")
    expect(log).to_contain_text("Downloading update 3/3")
    guard = page.get_by_test_id("guard")
    expect(guard).to_be_visible()
    expect(page.get_by_test_id("install")).to_be_disabled()  # one job at a time

    # A refused code is shown under the input, which keeps what was typed.
    page.route("**/steam/guard", lambda route: route.fulfill(
        status=400, body="That code was not accepted."))
    page.fill("#code", "WRONG")
    guard.get_by_role("button", name="Submit").click()
    expect(page.get_by_test_id("guard-msg")).to_have_text("That code was not accepted.")
    expect(page.locator("#code")).to_have_value("WRONG")
    page.unroute("**/steam/guard")

    page.fill("#code", "ABCDE")
    guard.get_by_role("button", name="Submit").click()
    expect(guard).to_be_hidden()
    expect(log).to_contain_text("Guard code accepted: ABCDE")
    expect(page.get_by_test_id("job-badge")).to_have_text("done")
    expect(log).to_contain_text("Done.")
    expect(page.get_by_test_id("install")).to_be_enabled()
    signed_in.assert_not_reloaded()


def test_failed_install_shows_the_exit_code(signed_in, settings) -> None:
    knobs(settings, FAKE_STEP_LINES=2, FAKE_STEP_DELAY=0.02, FAKE_NEEDS_GUARD=0,
          FAKE_EXIT=5)
    page = signed_in.goto("/steam")
    page.get_by_test_id("install").click()
    expect(page.get_by_test_id("job-badge")).to_have_text("exit 5")
    expect(page.get_by_test_id("job-badge")).to_have_class("pill pill-failed")
    expect(page.get_by_test_id("joblog")).to_contain_text("steamcmd exited with status 5.")


def test_cancel_stops_the_job(signed_in, settings) -> None:
    knobs(settings, FAKE_STEP_LINES=400, FAKE_STEP_DELAY=0.05, FAKE_NEEDS_GUARD=0,
          FAKE_EXIT=0)
    page = signed_in.goto("/steam")
    page.get_by_test_id("install").click()
    expect(page.get_by_test_id("joblog")).to_contain_text("Downloading update 2/400")
    page.get_by_test_id("cancel").click()
    signed_in.toast("Cancelling the Steam job.")
    expect(page.get_by_test_id("job-badge")).to_have_class("pill pill-failed")
    expect(page.get_by_test_id("cancel")).to_be_hidden()


def test_a_finished_job_is_replayed_on_reload(signed_in, settings) -> None:
    knobs(settings, FAKE_STEP_LINES=2, FAKE_STEP_DELAY=0.01, FAKE_NEEDS_GUARD=0,
          FAKE_EXIT=0)
    page = signed_in.goto("/steam")
    page.get_by_test_id("install").click()
    expect(page.get_by_test_id("job-badge")).to_have_text("done")
    page.reload()
    expect(page.get_by_test_id("job-badge")).to_have_text("done")
    expect(page.get_by_test_id("joblog")).to_contain_text("Verifying update 2/2")


def test_validate_files_toggle_reaches_the_install(signed_in, services,
                                                   monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(services.steam, "install_app", lambda **kw: calls.append(kw))
    page = signed_in.goto("/steam")
    box = page.locator('[data-game="acevo"]').get_by_label("Validate files")
    for validate in (False, True, False):
        box.set_checked(validate)
        with page.expect_response("**/steam/install"):
            page.get_by_test_id("install").click()
        signed_in.settled()
    assert [c["validate"] for c in calls] == [False, True, False]
