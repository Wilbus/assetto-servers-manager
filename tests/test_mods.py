#!/usr/bin/env python3
"""Mod store, catalog merge and per-instance materialisation.

The three pieces that have to agree: the store holds packages, the catalog offers
their cars, and each instance materialises only the packages its grid selects. A
mismatch between any two of them is silent -- a car that renders but never saves,
or a server that advertises content it cannot load -- so they are tested together.

Run:  scripts/test.sh tests/test_mods.py
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path

from app import instances, mods
from app.config import Settings
from app.games import acevo
from app.instances import InstanceError, InstanceStore
from app.mods import Package


def _settings(root: Path) -> Settings:
    return Settings(
        data_dir=root, library_dir=root / "library",
        host_data_dir=str(root), host_library_dir=str(root / "library"),
        admin_password="x", session_secret="x", session_max_age=1,
        steam_user="", steam_pass="",
        server_image="img", container_prefix="acevo", server_uid=os.getuid(),
    )


def _package(mods_dir: Path, name: str, cars: list[dict], extra: str = "") -> Path:
    """One installed package: a car definition plus an optional payload file."""
    path = mods_dir / name
    path.mkdir(parents=True)
    (path / f"{name}.json").write_text(json.dumps({"cars": cars}))
    if extra:
        (path / extra).write_bytes(b"payload")
    return path


# -- parsing ---------------------------------------------------------------- #


def test_reads_wrapped_and_bare_and_listed_shapes() -> None:
    root = Path(tempfile.mkdtemp())
    mods_dir = root / "mods"
    (mods_dir / "wrapped").mkdir(parents=True)
    (mods_dir / "wrapped" / "a.json").write_text(
        json.dumps({"cars": [{"name": "w1"}]}))
    (mods_dir / "bare").mkdir()
    (mods_dir / "bare" / "b.json").write_text(json.dumps({"name": "b1"}))
    (mods_dir / "listed").mkdir()
    (mods_dir / "listed" / "c.json").write_text(json.dumps([{"name": "c1"}]))

    found = {car["name"]
             for package in mods.iter_packages(mods_dir)
             for car in acevo.mod_cars(package.path)}
    assert found == {"w1", "b1", "c1"}, found
    shutil.rmtree(root)


def test_fills_defaults_the_car_table_needs() -> None:
    root = Path(tempfile.mkdtemp())
    _package(root / "mods", "p", [{"name": "only_a_name"}])
    car = acevo.mod_cars(root / "mods" / "p")[0]
    # edit.html formats performance_indicator with %.1f and shows display_name.
    assert car["performance_indicator"] == 0.0
    assert car["display_name"] == "only_a_name"
    assert car["is_mod"] is True and car["IsMod"] is True
    shutil.rmtree(root)


def test_unreadable_json_is_skipped_not_fatal() -> None:
    root = Path(tempfile.mkdtemp())
    path = _package(root / "mods", "p", [{"name": "good"}])
    (path / "broken.json").write_text("{not json")
    (path / "notacar.json").write_text(json.dumps({"description": "readme"}))
    assert [c["name"] for c in acevo.mod_cars(path)] == ["good"]
    shutil.rmtree(root)


# -- catalog ---------------------------------------------------------------- #


def test_catalog_appends_mods_without_shadowing_stock_cars() -> None:
    root = Path(tempfile.mkdtemp())
    game_dir = root / "game"
    game_dir.mkdir()
    (game_dir / "cars.json").write_text(json.dumps(
        {"cars": [{"name": "preset_stock", "display_name": "Stock",
                   "performance_indicator": 1.0}]}))
    _package(root / "mods", "pack", [{"name": "modcar"},
                                     {"name": "preset_stock"}])

    cars = acevo.catalog(game_dir, root / "mods")["cars"]
    names = [c["name"] for c in cars]
    assert names == ["preset_stock", "modcar"], names
    assert cars[0].get("is_mod") is not True, "a mod must not shadow a stock car"
    assert cars[1]["mod_package"] == "pack"
    shutil.rmtree(root)


def test_catalog_without_mods_dir_is_unchanged() -> None:
    root = Path(tempfile.mkdtemp())
    game_dir = root / "game"
    game_dir.mkdir()
    (game_dir / "cars.json").write_text(json.dumps({"cars": [{"name": "a"}]}))
    assert [c["name"] for c in acevo.catalog(game_dir)["cars"]] == ["a"]
    shutil.rmtree(root)


# -- selection -------------------------------------------------------------- #


def test_selecting_a_mod_car_appends_it_to_the_config() -> None:
    """The bug this whole feature turns on: the car table renders from the catalog
    but the grid lives in the config, which ships as a fixed 97-car seed."""
    cfg = {"Event": {"Cars": [{"name": "stock", "is_selected": False}]}}
    acevo.apply_form(cfg, {
        "cars_present": ["1"],
        "cars": ["stock", "modcar"],
        "mod.modcar": ["1"],
        "ballast.modcar": ["30"],
    })
    by_name = {c["name"]: c for c in cfg["Event"]["Cars"]}
    assert "modcar" in by_name, "a modded car selection was silently dropped"
    assert by_name["modcar"]["is_selected"] and by_name["modcar"]["IsSelected"]
    assert by_name["modcar"]["is_mod"] and by_name["modcar"]["IsMod"]
    assert by_name["modcar"]["ballast"] == 30.0
    assert by_name["stock"]["is_selected"] is True


def test_selected_mod_car_reaches_the_server_config() -> None:
    import acevo_args
    cfg = {"Server": {}, "Event": {"Cars": []}}
    acevo.apply_form(cfg, {"cars_present": ["1"], "cars": ["modcar"],
                             "mod.modcar": ["1"]})
    cfg["Server"] = {
        "TcpPort": 9700, "UdpPort": 9700, "HttpPort": 8080, "ServerName": "s",
        "MaxPlayers": 8, "IsCycleEnabled": False, "DriverPassword": "",
        "SpectatorPassword": "", "AdminPassword": "",
        "SelectedServerTypeValue": "MultiplayerServerListSessionType_RANKED",
        "SelectedTuningTypeValue": "TuningAllowed",
        "EntryListPath": "", "ResultsPath": "",
    }
    allowed = acevo_args.build_server_config(cfg)["allowed_cars_list_full"]
    assert [c["car_name"] for c in allowed] == ["modcar"], allowed


def test_validate_rejects_a_selected_mod_car_with_no_package() -> None:
    root = Path(tempfile.mkdtemp())
    (root / "mods").mkdir()
    cfg = {
        "Server": {"ServerName": "s", "TcpPort": 9700, "UdpPort": 9700,
                   "HttpPort": 8080},
        "Event": {"SelectedSessionTypeValue": "GameModeType_PRACTICE",
                  "SelectedTrackValue": "a|b|c|1",
                  "Cars": [{"name": "ghost", "is_selected": True, "is_mod": True}]},
        "Sessions": {},
    }
    errors = acevo.validate(cfg, None, root / "mods")
    assert any("ghost" in e and "mods folder" in e for e in errors), errors

    _package(root / "mods", "pack", [{"name": "ghost"}])
    errors = acevo.validate(cfg, None, root / "mods")
    assert not any("ghost" in e for e in errors), errors
    shutil.rmtree(root)


# -- materialisation -------------------------------------------------------- #


def _store_with_instance(root: Path) -> tuple[InstanceStore, object]:
    settings = _settings(root)
    settings.mods_dir.mkdir(parents=True, exist_ok=True)
    store = InstanceStore(settings)
    instance = store.create(name="srv", cfg={"Event": {"Cars": []}})
    return store, instance


def test_only_selected_packages_are_materialised() -> None:
    root = Path(tempfile.mkdtemp())
    store, instance = _store_with_instance(root)
    _package(store.settings.mods_dir, "wanted", [{"name": "want"}], "wanted.kspkg")
    _package(store.settings.mods_dir, "other", [{"name": "nope"}], "other.kspkg")

    cfg = {"Event": {"Cars": [{"name": "want", "is_selected": True},
                              {"name": "nope", "is_selected": False}]}}
    store.sync_mods(instance, cfg)

    live = sorted(p.name for p in store.mods_dir_for(instance.id).iterdir())
    assert live == ["wanted.json", "wanted.kspkg"], live

    # Hardlinked, not copied: the store and the instance share the inode.
    linked = store.mods_dir_for(instance.id) / "wanted.kspkg"
    assert linked.stat().st_nlink == 2, "expected a hardlink into the store"
    shutil.rmtree(root)


def test_deselecting_removes_the_content() -> None:
    root = Path(tempfile.mkdtemp())
    store, instance = _store_with_instance(root)
    _package(store.settings.mods_dir, "pack", [{"name": "car"}], "pack.kspkg")

    store.sync_mods(instance, {"Event": {"Cars": [
        {"name": "car", "is_selected": True}]}})
    assert list(store.mods_dir_for(instance.id).iterdir())

    store.sync_mods(instance, {"Event": {"Cars": [
        {"name": "car", "is_selected": False}]}})
    assert not list(store.mods_dir_for(instance.id).iterdir())
    shutil.rmtree(root)


def test_instances_do_not_see_each_others_mods() -> None:
    root = Path(tempfile.mkdtemp())
    store, first = _store_with_instance(root)
    second = store.create(name="other", cfg={"Event": {"Cars": []}})
    _package(store.settings.mods_dir, "pack", [{"name": "car"}])

    store.sync_mods(first, {"Event": {"Cars": [{"name": "car",
                                                "is_selected": True}]}})
    store.sync_mods(second, {"Event": {"Cars": [{"name": "car",
                                                 "is_selected": False}]}})
    assert list(store.mods_dir_for(first.id).iterdir())
    assert not list(store.mods_dir_for(second.id).iterdir())
    shutil.rmtree(root)


def test_flatten_collision_is_refused() -> None:
    """The runtime folder is flat because the launcher globs it non-recursively,
    so two packages shipping the same filename cannot both be used."""
    root = Path(tempfile.mkdtemp())
    store, instance = _store_with_instance(root)
    for name in ("one", "two"):
        path = store.settings.mods_dir / name
        path.mkdir(parents=True)
        (path / "car.json").write_text(json.dumps({"name": f"car_{name}"}))

    cfg = {"Event": {"Cars": [{"name": "car_one", "is_selected": True},
                              {"name": "car_two", "is_selected": True}]}}
    try:
        store.sync_mods(instance, cfg)
    except InstanceError as exc:
        assert "car.json" in str(exc), exc
    else:
        raise AssertionError("expected a collision to be refused")
    # The failed sync must not leave a half-built directory behind.
    assert not list(store.mods_dir_for(instance.id).iterdir())
    shutil.rmtree(root)


def test_a_refused_save_writes_nothing() -> None:
    """save_config syncs before it writes, so 'not saved' means exactly that."""
    root = Path(tempfile.mkdtemp())
    store, instance = _store_with_instance(root)
    for name in ("one", "two"):
        path = store.settings.mods_dir / name
        path.mkdir(parents=True)
        (path / "car.json").write_text(json.dumps({"name": f"car_{name}"}))

    before = store.load_config(instance)
    try:
        store.save_config(instance, {"Event": {"Cars": [
            {"name": "car_one", "is_selected": True},
            {"name": "car_two", "is_selected": True}]}})
    except InstanceError:
        pass
    else:
        raise AssertionError("expected the collision to refuse the save")
    assert store.load_config(instance) == before, "a refused save still wrote"
    shutil.rmtree(root)


# -- uploads ---------------------------------------------------------------- #


def _zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def test_upload_zip_installs_a_package() -> None:
    root = Path(tempfile.mkdtemp())
    archive = _zip(root / "Cool Car v2.zip",
                   {"coolcar/coolcar.json": json.dumps({"name": "coolcar"}).encode()})
    package = mods.install(root / "mods", "Cool Car v2.zip", archive)
    assert package.name == "Cool-Car-v2", package.name
    assert [c["name"] for c in acevo.mod_cars(package.path)] == ["coolcar"]
    shutil.rmtree(root)


def test_upload_rejects_traversal_and_symlinks() -> None:
    root = Path(tempfile.mkdtemp())
    evil = _zip(root / "evil.zip", {"../escape.json": b"{}"})
    for name, archive in (("evil.zip", evil),):
        try:
            mods.install(root / "mods", name, archive)
        except mods.ModError:
            pass
        else:
            raise AssertionError(f"{name} should have been rejected")
    assert not (root / "escape.json").exists()
    assert not (root / "mods" / "evil").exists(), "failed upload left a package"

    link = root / "link.zip"
    with zipfile.ZipFile(link, "w") as zf:
        info = zipfile.ZipInfo("bad")
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, "/etc/passwd")
    try:
        mods.install(root / "mods", "link.zip", link)
    except mods.ModError as exc:
        assert "symlink" in str(exc), exc
    else:
        raise AssertionError("a symlink entry should have been rejected")
    shutil.rmtree(root)


def test_upload_refuses_to_merge_into_an_existing_package() -> None:
    root = Path(tempfile.mkdtemp())
    archive = _zip(root / "pack.zip", {"a.json": json.dumps({"name": "a"}).encode()})
    mods.install(root / "mods", "pack.zip", archive)
    try:
        mods.install(root / "mods", "pack.zip", archive)
    except mods.ModError as exc:
        assert "already exists" in str(exc), exc
    else:
        raise AssertionError("a duplicate package name should have been refused")
    shutil.rmtree(root)


def test_bookkeeping_files_never_reach_the_server() -> None:
    """sync_mods links everything Package.files returns straight into the folder the
    game reads, so our own sidecar has to be invisible to it."""
    root = Path(tempfile.mkdtemp())
    store, instance = _store_with_instance(root)
    path = _package(store.settings.mods_dir, "pack", [{"name": "car"}], "pack.kspkg")
    Package("pack", path).write_provenance({"generated": True, "car_id": "car"})

    names = [p.name for p in Package("pack", path).files]
    assert mods.PROVENANCE not in names, names
    assert Package("pack", path).provenance["car_id"] == "car"

    store.sync_mods(instance, {"Event": {"Cars": [
        {"name": "car", "is_selected": True}]}})
    live = sorted(p.name for p in store.mods_dir_for(instance.id).iterdir())
    assert live == ["pack.json", "pack.kspkg"], live

    # A dot-prefixed *directory* is ours too and is not a package.
    (store.settings.mods_dir / ".scratch").mkdir()
    assert [p.name for p in mods.iter_packages(store.settings.mods_dir)] == ["pack"]
    shutil.rmtree(root)


def test_generated_json_is_selectable() -> None:
    """The whole point: a definition built from a packfile has to behave exactly
    like one the mod author shipped."""
    root = Path(tempfile.mkdtemp())
    doc = acevo.mod_json_for("my_mod_car", {
        "display_name": "My Mod Car", "property_1": 1, "property_2": 2,
        "property_3": 0})
    path = root / "mods" / "my_mod_car"
    path.mkdir(parents=True)
    (path / "my_mod_car.json").write_text(json.dumps(doc))

    cars = acevo.mod_cars(path)
    assert [c["name"] for c in cars] == ["my_mod_car"], cars
    assert cars[0]["display_name"] == "My Mod Car"
    assert cars[0]["property_2"] == 2
    assert cars[0]["is_mod"] is True
    # and it survives the round trip into a config and out to the server document
    cfg = {"Event": {"Cars": []}}
    acevo.apply_form(cfg, {"cars_present": ["1"], "cars": ["my_mod_car"],
                             "mod.my_mod_car": ["1"]})
    assert cfg["Event"]["Cars"][0]["name"] == "my_mod_car"
    shutil.rmtree(root)


def test_mod_json_for_falls_back_to_the_id() -> None:
    """A packfile with no readable car still gets a usable document."""
    doc = acevo.mod_json_for("fallback_car", None)["cars"][0]
    assert doc["name"] == doc["display_name"] == "fallback_car"
    assert doc["performance_indicator"] == 0.0
    assert doc["property_1"] == doc["property_2"] == doc["property_3"] == 0
    # Nothing was read, so nothing beyond the car-table shape is claimed.
    assert "brand" not in doc and "sub_categories" not in doc, doc


def test_mod_json_carries_everything_recovered() -> None:
    """The definition should describe the content, not just satisfy the car table."""
    doc = acevo.mod_json_for("preset_example_mech_1", {
        "display_name": "Example GT Coupe", "brand": "Examplecar", "year": 2026,
        "property_1": 1, "property_2": 0, "property_3": 0,
        "sub_categories": ["rwd", "front_engine", "estate", "turbo"],
        "sub_tags": [], "is_track_restricted": False, "is_ai_drivable": True,
    })["cars"][0]
    assert doc["brand"] == "Examplecar" and doc["year"] == 2026, doc
    assert doc["sub_categories"] == ["rwd", "front_engine", "estate", "turbo"], doc
    # False is an answer and must survive; an empty list was never read and must not
    # clutter the file.
    assert doc["is_track_restricted"] is False and doc["is_ai_drivable"] is True
    assert "sub_tags" not in doc, doc


def test_extra_fields_do_not_disturb_the_car_table() -> None:
    """The launcher ignores keys it does not know; so must the catalog."""
    root = Path(tempfile.mkdtemp())
    path = root / "mods" / "rich"
    path.mkdir(parents=True)
    (path / "rich.json").write_text(json.dumps(acevo.mod_json_for("rich_car", {
        "display_name": "Rich Car", "brand": "Marque", "year": 1999,
        "sub_categories": ["awd", "turbo"]})))
    car = acevo.mod_cars(path)[0]
    assert car["name"] == "rich_car" and car["is_mod"] is True
    assert car["performance_indicator"] == 0.0   # what edit.html formats
    assert car["sub_categories"] == ["awd", "turbo"], car
    shutil.rmtree(root)


def test_describe_packfile_without_a_packfile() -> None:
    root = Path(tempfile.mkdtemp())
    path = _package(root / "mods", "jsononly", [{"name": "car"}])
    assert acevo.describe_packfile(path) == {}
    shutil.rmtree(root)


def test_bare_json_upload_and_delete() -> None:
    root = Path(tempfile.mkdtemp())
    loose = root / "single.json"
    loose.write_text(json.dumps({"name": "single_car"}))
    package = mods.install(root / "mods", "single.json", loose)
    assert [c["name"] for c in acevo.mod_cars(package.path)] == ["single_car"]

    mods.delete(root / "mods", "single")
    assert mods.iter_packages(root / "mods") == []
    try:
        mods.delete(root / "mods", "single")
    except mods.ModError:
        pass
    else:
        raise AssertionError("deleting a missing package should have raised")
    shutil.rmtree(root)


def test_two_syncs_of_one_server_take_turns(monkeypatch) -> None:
    root = Path(tempfile.mkdtemp())
    store, instance = _store_with_instance(root)
    _package(store.settings.mods_dir, "pack", [{"name": "car"}], "pack.kspkg")
    cfg = {"Event": {"Cars": [{"name": "car", "is_selected": True}]}}

    inside, release = threading.Event(), threading.Event()
    link = instances.link_or_copy

    def slow_first_link(source, target) -> None:
        if not inside.is_set():
            inside.set()
            release.wait(5)
        link(source, target)

    monkeypatch.setattr(instances, "link_or_copy", slow_first_link)
    failures = []

    def sync() -> None:
        try:
            store.sync_mods(instance, cfg)
        except Exception as exc:  # noqa: BLE001 - reported by the test
            failures.append(exc)

    first, second = threading.Thread(target=sync), threading.Thread(target=sync)
    first.start()
    assert inside.wait(5)
    second.start()
    second.join(0.3)
    waited = second.is_alive()
    release.set()
    first.join(5)
    second.join(5)

    assert waited and not failures, failures
    live = sorted(p.name for p in store.mods_dir_for(instance.id).iterdir())
    assert live == ["pack.json", "pack.kspkg"]
    shutil.rmtree(root)
