"""Behaviours away from the main flows: warnings, dropped connections, secondary
links, toggles flipped more than once, and what happens when things go wrong."""

from __future__ import annotations

import io
import json
import shutil
import zipfile

from playwright.sync_api import expect

from app.games import get_adapter, resolve_game_dir
from conftest import POLL_WAIT
from helpers import TESTS
from test_mods_routes import generated_packfile

FAKE_STEAMCMD = TESTS / "fake_steamcmd" / "steamcmd.sh"


def card(page, instance):
    return page.locator(f'[data-testid="instance-card"][data-instance="{instance.id}"]')


def package(page, name):
    return page.locator(f'[data-testid="package"][data-package="{name}"]')


def upload(page, name: str, payload: bytes) -> None:
    page.get_by_test_id("upload-file").set_input_files(
        {"name": name, "mimeType": "application/octet-stream", "buffer": payload})
    page.get_by_test_id("upload").click()


def definition(car: str) -> bytes:
    return json.dumps({"cars": [{"name": car}]}).encode()


# -- navigation and the new-server form ----------------------------------------- #


def test_card_and_header_links(signed_in, new_instance) -> None:
    instance = new_instance("Practice")
    page = signed_in.goto("/")
    card(page, instance).get_by_test_id("edit").click()
    expect(page).to_have_url(signed_in.url(f"/instances/{instance.id}/edit"))
    page.get_by_role("link", name="Logs").click()
    expect(page).to_have_url(signed_in.url(f"/instances/{instance.id}/logs"))
    page.get_by_role("link", name="Edit").click()
    expect(page).to_have_url(signed_in.url(f"/instances/{instance.id}/edit"))
    page.locator(".back-link").click()
    card(page, instance).get_by_test_id("logs").click()
    page.locator(".back-link").click()
    card(page, instance).get_by_role("heading").get_by_role("link").click()
    expect(page).to_have_url(signed_in.url(f"/instances/{instance.id}/edit"))
    page.locator(".brand").click()
    expect(page).to_have_url(signed_in.url("/"))


def test_new_server_cancel_and_custom_library(signed_in, settings, services) -> None:
    page = signed_in.goto("/")
    page.get_by_test_id("new-server").click()
    page.fill("#name", "Abandoned")
    page.get_by_role("link", name="Cancel").click()
    assert services.store.list() == []

    page.get_by_test_id("new-server").click()
    for name, library in (("Draft", "/tmp/draft"),
                          ("Final Name", str(settings.library_dir / "beta"))):
        page.fill("#name", name)
        page.fill("#steam_library", library)
    expect(page.locator("#game")).to_have_value("acevo")  # the only game there is
    page.get_by_role("button", name="Create").click()
    signed_in.toast("Created Final Name")
    instance = services.store.get("final-name")
    assert instance.steam_library == str(settings.library_dir / "beta")


# -- the edit page -------------------------------------------------------------- #


def test_leaving_with_unsaved_changes_asks_first(signed_in, new_instance) -> None:
    instance = new_instance()
    page = signed_in.goto(f"/instances/{instance.id}/edit")
    expect(page.get_by_test_id("car-count")).not_to_be_empty()
    page.fill('[name="Server.ServerName"]', "Not yet saved")
    asked = []

    def stay(dialog):
        asked.append(dialog.type)
        dialog.dismiss()

    page.once("dialog", stay)
    page.locator(".back-link").click()
    page.wait_for_timeout(500)
    assert asked == ["beforeunload"]
    expect(page).to_have_url(signed_in.url(f"/instances/{instance.id}/edit"))

    page.once("dialog", lambda dialog: dialog.accept())
    page.locator(".back-link").click()
    expect(page).to_have_url(signed_in.url("/"))


def test_restart_and_stop_from_the_edit_page(signed_in, new_instance, docker) -> None:
    instance = new_instance()
    docker.set_state(instance, "running")
    page = signed_in.goto(f"/instances/{instance.id}/edit")
    signed_in.mark_page()
    page.get_by_test_id("restart").click()
    signed_in.toast("Restarted")
    page.get_by_test_id("stop").click()
    expect(page.get_by_test_id("state")).to_have_text("stopped")
    signed_in.assert_not_reloaded()


def test_missing_game_warning_links_to_steam(signed_in, new_instance, settings) -> None:
    instance = new_instance()
    resolve_game_dir(settings.library_dir, get_adapter("acevo")).unlink()
    page = signed_in.goto(f"/instances/{instance.id}/edit")
    expect(page.get_by_text("was not found in")).to_be_visible()
    expect(page.get_by_text("No car list available")).to_be_visible()
    page.get_by_role("link", name="install it").click()
    expect(page).to_have_url(signed_in.url("/steam"))


def test_recreate_warning_and_notice(signed_in, new_instance, docker) -> None:
    instance = new_instance()
    docker.set_state(instance, "running")
    docker.stale = "its ports changed"
    page = signed_in.goto(f"/instances/{instance.id}/edit")
    expect(page.get_by_test_id("recreate-warning")).to_contain_text(
        "because its ports changed.")
    page.fill('[name="Server.ServerName"]', "Changed")
    page.get_by_test_id("save").click()
    signed_in.toast("The container will be recreated on the next Restart rather "
                    "than simply restarted, because its ports changed.")


# -- failures, expiry, toasts, polling ------------------------------------------ #


def test_unreachable_manager_says_so(signed_in, new_instance) -> None:
    instance = new_instance()
    page = signed_in.goto("/")
    page.route("**/start", lambda route: route.abort())
    card(page, instance).get_by_test_id("start").click()
    signed_in.toast("Could not reach the manager.")


def test_server_error_without_a_toast_still_reports(signed_in, new_instance) -> None:
    instance = new_instance()
    page = signed_in.goto("/")
    page.route("**/start", lambda route: route.fulfill(status=502, body="Bad gateway"))
    card(page, instance).get_by_test_id("start").click()
    signed_in.toast("Bad gateway")


def test_expired_session_sends_the_next_action_to_login(signed_in,
                                                        new_instance) -> None:
    instance = new_instance()
    page = signed_in.goto("/")
    page.context.clear_cookies()
    card(page, instance).get_by_test_id("start").click()
    expect(page).to_have_url(signed_in.url("/login"))


def test_success_toasts_close_themselves_and_errors_stay(signed_in, new_instance,
                                                         docker) -> None:
    instance = new_instance("Practice")
    page = signed_in.goto("/")
    docker.fail_next["start"] = "boom"
    card(page, instance).get_by_test_id("start").click()
    error = signed_in.toast("boom")
    card(page, instance).get_by_test_id("start").click()
    success = signed_in.toast("Started Practice.")
    expect(success).to_have_count(0, timeout=8_000)
    expect(error).to_be_visible()


def test_polling_pauses_in_a_hidden_tab(signed_in, new_instance) -> None:
    new_instance()
    page = signed_in.goto("/")
    polls = []
    page.on("request", lambda r: polls.append(r.url)
            if r.url.endswith("/instances/status") else None)
    set_visibility = """state => Object.defineProperty(document, 'visibilityState',
                        {configurable: true, get: () => state})"""
    page.evaluate(set_visibility, "hidden")
    page.wait_for_timeout(6_000)
    assert polls == []
    page.evaluate(set_visibility, "visible")
    with page.expect_request("**/instances/status", timeout=POLL_WAIT):
        pass


def test_escape_cancels_a_delete(signed_in, new_instance, services) -> None:
    instance = new_instance()
    page = signed_in.goto("/")
    card(page, instance).get_by_test_id("delete").click()
    page.keyboard.press("Escape")
    expect(page.get_by_test_id("confirm-dialog")).to_be_hidden()
    expect(card(page, instance)).to_be_visible()
    assert services.store.dir_for(instance.id).exists()


# -- mods ----------------------------------------------------------------------- #


def test_zip_upload_shows_progress(signed_in) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("big/big.json", definition("big_mech_1"))
        zf.writestr("big/big.kspkg", bytes(8 * 1024 * 1024))
    page = signed_in.goto("/mods")
    page.evaluate("""() => {
        const bar = document.querySelector('[data-testid="upload-progress"]');
        new MutationObserver(() => { if (!bar.hidden) window.__sawProgress = true; })
          .observe(bar, {attributes: true});
    }""")
    upload(page, "big.zip", archive.getvalue())
    signed_in.toast("Uploaded 'big'")
    expect(package(page, "big")).to_contain_text("big_mech_1")
    assert page.evaluate("window.__sawProgress === true")
    expect(page.get_by_test_id("upload-progress")).to_be_hidden()


def test_generated_ids_and_names_edited_twice(signed_in, services) -> None:
    page = signed_in.goto("/mods")
    upload(page, "genpack.kspkg", generated_packfile())
    for car_id, name in (("first_mech_1", "First Name"),
                         ("second_mech_1", "Second Name")):
        form = package(page, "genpack").get_by_test_id("edit-package")
        form.get_by_label("Car id(s)").fill(car_id)
        form.get_by_label("Display name").fill(name)
        form.get_by_role("button", name="Save").click()
        signed_in.toast(f"now declares {car_id}")
        signed_in.settled()
        form = package(page, "genpack").get_by_test_id("edit-package")
        expect(form.get_by_label("Car id(s)")).to_have_value(car_id)
        expect(form.get_by_label("Display name")).to_have_value(name)
        saved = json.loads((services.settings.mods_dir / "genpack" /
                            "genpack.json").read_text())["cars"][0]
        assert (saved["name"], saved["display_name"]) == (car_id, name)


def test_cancel_then_delete_an_unused_mod(signed_in) -> None:
    page = signed_in.goto("/mods")
    upload(page, "spare.json", definition("spare_mech_1"))
    dialog = page.get_by_test_id("confirm-dialog")

    package(page, "spare").get_by_test_id("delete-package").click()
    expect(dialog).to_contain_text("Delete spare?")
    dialog.get_by_role("button", name="Cancel").click()
    expect(package(page, "spare")).to_be_visible()

    package(page, "spare").get_by_test_id("delete-package").click()
    dialog.get_by_role("button", name="Delete").click()
    expect(page.get_by_test_id("no-mods")).to_be_visible()


# -- log panes ------------------------------------------------------------------ #


def test_follow_off_leaves_the_scroll_alone(signed_in, new_instance, docker) -> None:
    instance = new_instance()
    docker.logs[instance.id] = [f"line {i}" for i in range(400)]
    page = signed_in.goto(f"/instances/{instance.id}/logs")
    expect(page.locator("#log")).to_contain_text("[log ended")
    for follow, stays_at_top in ((False, True), (True, False),
                                 (False, True), (True, False)):
        page.set_checked("#follow", follow)
        page.evaluate("""() => {
            const el = document.getElementById('log');
            // Following only sticks when the reader is already at the bottom.
            el.scrollTop = document.getElementById('follow').checked ? el.scrollHeight : 0;
            createLogPane(el, document.getElementById('follow')).append('extra');
        }""")
        page.wait_for_timeout(100)
        top = page.evaluate("document.getElementById('log').scrollTop")
        assert (top == 0) is stays_at_top, (follow, top)


def test_dropped_log_stream_offers_a_reconnect(signed_in, new_instance, docker) -> None:
    instance = new_instance()
    docker.logs[instance.id] = ["after reconnect"]
    page = signed_in.page
    pattern = "**/logs/stream"
    page.route(pattern, lambda route: route.fulfill(
        content_type="text/event-stream", body="event: line\ndata: partial\n\n"))
    signed_in.goto(f"/instances/{instance.id}/logs")
    expect(page.locator("#log")).to_contain_text("[stream closed — reload to reconnect]")
    expect(page.get_by_test_id("log-state")).to_have_text("disconnected")
    page.unroute(pattern)
    page.get_by_role("link", name="Reconnect").click()
    expect(page.locator("#log")).to_contain_text("after reconnect")


def test_log_wrap_toggled_twice(signed_in, new_instance) -> None:
    instance = new_instance()
    page = signed_in.goto(f"/instances/{instance.id}/logs")
    for wrap in (False, True, False, True):
        page.set_checked("#wrap", wrap)
        page.reload()
        expect(page.locator("#wrap")).to_be_checked(checked=wrap)
        expect(page.locator("#log")).to_have_class("log" if wrap else "log nowrap")


# -- steam ---------------------------------------------------------------------- #


def fake_steam(settings, **knobs) -> None:
    target = settings.library_dir / "steamcmd" / "steamcmd.sh"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FAKE_STEAMCMD, target)
    target.chmod(0o755)
    (target.parent / "fake.env").write_text(
        "".join(f"{k}={v}\n" for k, v in knobs.items()))


def test_install_is_disabled_without_an_account(signed_in) -> None:
    page = signed_in.goto("/steam")
    expect(page.get_by_test_id("install")).to_be_disabled()
    expect(page.get_by_text("No Steam account configured")).to_be_visible()


def test_steam_log_toggles_and_dropped_stream(signed_in) -> None:
    page = signed_in.page
    page.route("**/steam/job/stream", lambda route: route.fulfill(
        content_type="text/event-stream",
        body='event: status\ndata: {"title": "Installing", "state": "running", '
             '"exit_code": null, "needs_guard": false}\n\n'
             "event: line\ndata: working\n\n"))
    signed_in.goto("/steam")
    log = page.get_by_test_id("joblog")
    expect(log).to_contain_text("[stream closed — reload to reconnect]")
    for wrap in (False, True, False, True):
        page.set_checked("#wrap", wrap)
        expect(log).to_have_class("log short" if wrap else "log short nowrap")
    for follow in (False, True, False, True):
        page.set_checked("#follow", follow)
        expect(page.locator("#follow")).to_be_checked(checked=follow)
