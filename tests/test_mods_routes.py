"""The mods page and its actions, through the routes.

A synthetic package is enough to prove the store, the car table, the save path and
the materialised per-instance subset all agree. Whether the game itself accepts
this schema is the one thing only a real mod can answer.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest

import acevo_args
from app.games import acevo
from helpers import edit_form

HX = {"HX-Request": "true"}


def smoke_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("smokecar/smokecar.json",
                    json.dumps({"cars": [{"name": "smoke_car_1",
                                          "display_name": "Smoke Test Special"}]}))
        zf.writestr("smokecar/smokecar.kspkg", b"not really content")
    return buf.getvalue()


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _str_field(number: int, text: str) -> bytes:
    raw = text.encode()
    return _varint(number << 3 | 2) + _varint(len(raw)) + raw


def generated_packfile() -> bytes:
    """A .kspkg with no .json: the definition has to be generated from it. Hand
    encoded rather than shipped -- a real packfile is hundreds of megabytes, and
    test_kspkg covers the decoder properly."""
    subcat = _varint(1 << 3) + _varint(1)  # CarSubCategorizations{1: rwd}
    return (bytes(2048)
            + _str_field(4, "Smoke Generated GT") + _varint(5 << 3) + _varint(2024)
            + _str_field(10, "Smokewagen")
            + _varint(30 << 3 | 2) + _varint(len(subcat)) + subcat
            + _varint(41 << 3) + _varint(1) + _varint(42 << 3) + _varint(2)
            + _str_field(1, r"content\cars\genpack\textures\a.texture")
            + _str_field(1, r"content\cars\genpack\presets\preset_gen_mech_1.mechanicalcarpreset")
            + bytes(2048))


def upload(client, name: str, payload: bytes, **kwargs):
    return client.post("/mods/upload", files={"archive": (name, payload,
                                                          "application/octet-stream")},
                       **kwargs)


@pytest.fixture
def instance(new_instance):
    return new_instance("COTA Practice", port=9750)


@pytest.fixture
def form(services, instance):
    events = acevo.events_for(services.store.game_dir(instance),
                                "GameModeType_PRACTICE")
    cota = next(e for e in events if e["track"] == "Circuit Of The Americas")
    return edit_form(cota)


def test_empty_store(client) -> None:
    assert "No mods installed" in client.get("/mods").text


def test_upload_zip_offers_its_car(client, instance) -> None:
    r = upload(client, "Smoke Car.zip", smoke_zip())
    assert r.status_code == 200 and "Uploaded" in r.text
    assert "Smoke-Car" in r.text and "smoke_car_1" in r.text
    assert "Smoke Test Special" in client.get(f"/instances/{instance.id}/edit").text


def test_upload_over_htmx_toasts(client) -> None:
    r = upload(client, "Smoke Car.zip", smoke_zip(), headers=HX)
    items = json.loads(r.headers["HX-Trigger"])["toast"]["items"]
    assert items[0]["kind"] == "success" and "Uploaded 'Smoke-Car'" in items[0]["message"]
    assert 'id="mods-list"' in r.text


def test_duplicate_upload_is_refused(client) -> None:
    upload(client, "Smoke Car.zip", smoke_zip())
    assert "already exists" in upload(client, "Smoke Car.zip", smoke_zip()).text


def test_unsupported_upload_is_refused(client) -> None:
    r = upload(client, "readme.txt", b"hello", headers=HX)
    assert "Unsupported file type" in r.headers["HX-Trigger"]


def test_selected_mod_reaches_server_and_is_materialised(
        client, services, instance, new_instance, form) -> None:
    other = new_instance("Other", port=9800)
    upload(client, "Smoke Car.zip", smoke_zip())
    with_mod = dict(form, cars=["preset_695b_mech_1", "smoke_car_1"],
                    **{"mod.smoke_car_1": "1", "ballast.smoke_car_1": "25"})
    r = client.post(f"/instances/{instance.id}/edit", data=with_mod)
    assert "Saved." in r.text and "Not saved" not in r.text

    cfg = services.store.load_config(instance)
    entry = next(c for c in cfg["Event"]["Cars"] if c["name"] == "smoke_car_1")
    assert entry["is_mod"] and entry["IsMod"]
    allowed = acevo_args.build_server_config(cfg)["allowed_cars_list_full"]
    assert any(c["car_name"] == "smoke_car_1" and c["ballast"] == 25 for c in allowed)

    live = services.store.mods_dir_for(instance.id)
    assert sorted(p.name for p in live.iterdir()) == ["smokecar.json", "smokecar.kspkg"]
    assert (live / "smokecar.kspkg").stat().st_nlink == 2  # hardlinked, not copied
    assert not list(services.store.mods_dir_for(other.id).iterdir())

    page = client.get("/mods").text
    assert "COTA Practice" in page  # "Used by"
    assert "still selected by COTA Practice" in page  # the delete confirmation


def test_bare_kspkg_generates_a_definition(client, services, instance, form) -> None:
    r = upload(client, "genpack.kspkg", generated_packfile())
    assert "generated a definition" in r.text
    assert "preset_gen_mech_1" in r.text
    assert "Smoke Generated GT" in r.text and "Smokewagen" in r.text and "rwd" in r.text

    generated = json.loads((services.settings.mods_dir / "genpack" /
                            "genpack.json").read_text())["cars"][0]
    assert generated["name"] == "preset_gen_mech_1"
    assert (generated["property_1"], generated["property_2"]) == (1, 2)
    assert generated["is_mod"] is True
    assert generated["brand"] == "Smokewagen" and generated["year"] == 2024
    assert generated["sub_categories"] == ["rwd"]

    gen = dict(form, cars=["preset_695b_mech_1", "preset_gen_mech_1"],
               **{"mod.preset_gen_mech_1": "1"})
    assert "Saved." in client.post(f"/instances/{instance.id}/edit", data=gen).text
    live = sorted(p.name for p in services.store.mods_dir_for(instance.id).iterdir())
    assert live == ["genpack.json", "genpack.kspkg"]  # never our sidecar


def test_rescan_and_edit_a_generated_definition(client, services, instance,
                                                form) -> None:
    upload(client, "genpack.kspkg", generated_packfile())
    package_dir = services.settings.mods_dir / "genpack"

    r = client.post("/mods/rescan", data={"name": "genpack"})
    assert "Re-read" in r.text
    regen = json.loads((package_dir / "genpack.json").read_text())["cars"][0]
    assert regen["name"] == "preset_gen_mech_1" and regen["sub_categories"] == ["rwd"]

    # Select it, then rename it out from under the instance.
    gen = dict(form, cars=["preset_695b_mech_1", "preset_gen_mech_1"],
               **{"mod.preset_gen_mech_1": "1"})
    client.post(f"/instances/{instance.id}/edit", data=gen)
    r = client.post("/mods/edit", data={"name": "genpack", "car_id": "corrected_id",
                                        "display_name": "Corrected Name"})
    assert "now declares" in r.text and "corrected_id" in r.text
    assert sorted(p.name for p in package_dir.iterdir()) == [
        ".generated.json", "genpack.json", "genpack.kspkg"]
    assert json.loads((package_dir / "genpack.json").read_text())["cars"][0]["name"] \
        == "corrected_id"
    page = client.get(f"/instances/{instance.id}/edit").text
    assert "preset_gen_mech_1" in page and "not in the mods folder" in page


@pytest.mark.parametrize("car_id", ["", "has space", "x" * 81, "ok, bad/slash"])
def test_edit_rejects_bad_ids(client, car_id) -> None:
    upload(client, "genpack.kspkg", generated_packfile())
    r = client.post("/mods/edit", data={"name": "genpack", "car_id": car_id or " "})
    assert "A car id must be" in r.text


def test_supplied_definitions_are_not_edited_or_rescanned(client) -> None:
    upload(client, "Smoke Car.zip", smoke_zip())
    r = client.post("/mods/edit", data={"name": "Smoke-Car", "car_id": "x"})
    assert "supplied with the mod" in r.text
    r = client.post("/mods/rescan", data={"name": "Smoke-Car"})
    assert "supplied with the mod" in r.text


def test_actions_on_a_missing_package_are_errors(client) -> None:
    for url, data in (("/mods/rescan", {"name": "ghost"}),
                      ("/mods/edit", {"name": "ghost", "car_id": "a"}),
                      ("/mods/delete", {"name": "ghost"})):
        r = client.post(url, data=data, headers=HX)
        assert r.status_code == 200
        assert "No such mod package" in r.headers["HX-Trigger"], url


def test_deleting_a_selected_mod_blocks_the_server_until_deselected(
        client, services, instance, form) -> None:
    upload(client, "Smoke Car.zip", smoke_zip())
    with_mod = dict(form, cars=["preset_695b_mech_1", "smoke_car_1"],
                    **{"mod.smoke_car_1": "1"})
    client.post(f"/instances/{instance.id}/edit", data=with_mod)

    r = client.post("/mods/delete", data={"name": "Smoke-Car"})
    assert r.status_code == 200 and "Deleted" in r.text
    page = client.get(f"/instances/{instance.id}/edit").text
    assert "smoke_car_1" in page and "not in the mods folder" in page

    r = client.post(f"/instances/{instance.id}/edit", data=form)
    assert "Saved." in r.text and "not in the mods folder" not in r.text
    assert not list(services.store.mods_dir_for(instance.id).iterdir())


def test_a_package_is_in_use_even_if_another_server_shares_the_name(
        client, services, instance, form) -> None:
    upload(client, "Smoke Car.zip", smoke_zip())
    client.post(f"/instances/{instance.id}/edit",
                data=dict(form, cars=["smoke_car_1"], **{"mod.smoke_car_1": "1"}))
    saved = services.store.get(instance.id)
    services.store.create(name=saved.name)  # listed later, selects no mod

    [package] = services.mods.packages()
    assert package["used_by"] == [saved.name]
