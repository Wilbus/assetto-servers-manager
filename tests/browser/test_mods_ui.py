"""The mods page: upload, correcting a generated definition, deleting."""

from __future__ import annotations

import json

from playwright.sync_api import expect

from test_mods_routes import generated_packfile


def package(page, name):
    return page.locator(f'[data-testid="package"][data-package="{name}"]')


def opened(page, name):
    """The package's row, opened. It stays open when an action swaps the list."""
    row = package(page, name)
    row.locator("summary").click()
    return row


def upload(page, name: str, payload: bytes) -> None:
    page.get_by_test_id("upload-file").set_input_files(
        {"name": name, "mimeType": "application/octet-stream", "buffer": payload})
    page.get_by_test_id("upload").click()


def test_upload_a_definition(signed_in) -> None:
    page = signed_in.goto("/mods")
    expect(page.get_by_test_id("no-mods")).to_be_visible()
    signed_in.mark_page()
    upload(page, "gt3pack.json", json.dumps(
        {"cars": [{"name": "gt3_mech_1", "display_name": "Test GT3"}]}).encode())
    signed_in.toast("Uploaded 'gt3pack'")
    expect(package(page, "gt3pack")).to_contain_text("Test GT3")
    expect(page.get_by_test_id("no-mods")).to_have_count(0)
    # The form is ready for the next one.
    expect(page.get_by_test_id("upload-file")).to_have_value("")
    expect(page.get_by_test_id("upload-progress")).to_be_hidden()
    signed_in.assert_not_reloaded()


def test_refused_upload_is_an_error_toast(signed_in) -> None:
    page = signed_in.goto("/mods")
    upload(page, "notes.txt", b"hello")
    toast = signed_in.toast("Unsupported file type")
    expect(toast).to_have_attribute("data-kind", "error")


def test_generated_definition_can_be_corrected(signed_in) -> None:
    page = signed_in.goto("/mods")
    upload(page, "genpack.kspkg", generated_packfile())
    pack = opened(page, "genpack")
    expect(pack).to_contain_text("auto-generated")
    expect(pack).to_contain_text("preset_gen_mech_1")

    edit = pack.get_by_test_id("edit-package")
    edit.get_by_label("Car id(s)").fill("not valid!")
    edit.get_by_role("button", name="Save").click()
    signed_in.toast("A car id must be")

    edit = package(page, "genpack").get_by_test_id("edit-package")
    edit.get_by_label("Car id(s)").fill("preset_fixed_mech_1, preset_fixed_mech_2")
    edit.get_by_role("button", name="Save").click()
    signed_in.toast("now declares preset_fixed_mech_1, preset_fixed_mech_2")
    expect(package(page, "genpack")).to_contain_text("preset_fixed_mech_2")

    package(page, "genpack").get_by_test_id("rescan").click()
    signed_in.toast("Re-read 'genpack'")
    expect(package(page, "genpack")).to_contain_text("preset_gen_mech_1")


def test_delete_a_package_in_use(signed_in, new_instance, services) -> None:
    instance = new_instance("Racer")
    page = signed_in.goto("/mods")
    upload(page, "gt3pack.json", json.dumps({"cars": [{"name": "gt3_mech_1"}]}).encode())
    expect(package(page, "gt3pack")).to_be_visible()

    cfg = services.store.load_config(instance)
    cfg["Event"]["Cars"].append({"name": "gt3_mech_1", "is_selected": True,
                                 "is_mod": True})
    services.store.save_config(instance, cfg)
    page.reload()
    expect(package(page, "gt3pack")).to_contain_text("Racer")  # used by

    opened(page, "gt3pack").get_by_test_id("delete-package").click()
    dialog = page.get_by_test_id("confirm-dialog")
    expect(dialog).to_contain_text("still selected by Racer")
    dialog.get_by_role("button", name="Delete").click()
    signed_in.toast("Deleted 'gt3pack'")
    expect(package(page, "gt3pack")).to_have_count(0)
