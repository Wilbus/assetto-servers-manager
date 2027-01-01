"""Assetto Corsa servers and mods, through the routes."""

from __future__ import annotations

import json
import re

import pytest

from app.games import ac
from fakes import png
from helpers import AC_CAR, AC_TRACK, ac_form, add_ac_mod, unescaped, zipped

HX = {"HX-Request": "true"}


@pytest.fixture
def server(services):
    return services.instances.create("AC One", None, ac.KEY)


def saved(services, server) -> dict:
    return services.store.load_config(server)


def upload(client, name: str, files: dict[str, bytes] | bytes, **headers):
    data = files if isinstance(files, bytes) else zipped(files)
    return client.post("/mods/upload", data={"game": "ac"},
                       files={"archive": (name, data)}, headers=headers)


# -- creating and editing ----------------------------------------------------- #


def test_the_game_is_picked_when_creating(client, services) -> None:
    page = client.get("/instances/new").text
    assert "Assetto Corsa EVO" in page and 'value="ac"' in page
    response = client.post("/instances/new", data={"name": "Practice", "game": "ac"})
    assert response.headers["location"] == "/instances/practice/edit"
    instance = services.store.get("practice")
    assert instance.game == "ac"
    assert json.loads((services.store.dir_for("practice") / "instance.json")
                      .read_text())["game"] == "ac"


def test_an_unknown_game_is_refused(client, services) -> None:
    response = client.post("/instances/new", data={"name": "X", "game": "rally"})
    assert "Unknown game 'rally'" in unescaped(response)
    assert services.store.list() == []


def test_each_game_has_its_own_settings_page(client, services, server, new_instance) -> None:
    evo = new_instance("Evo")
    ac_page = client.get(f"/instances/{server.id}/edit").text
    evo_page = client.get(f"/instances/{evo.id}/edit").text
    for mine, other in ((ac_page, evo_page), (evo_page, ac_page)):
        for shared in ('name="display_name"', 'name="restart_times"', "log_max_mb"):
            assert shared in mine
        assert mine != other
    assert 'name="slots.abarth500"' in ac_page and 'name="slots.' not in evo_page
    assert "Mod downloads" in ac_page and "Mod downloads" not in evo_page
    assert "Log levels" in evo_page and "Log levels" not in ac_page


def test_saving_writes_the_servers_files(client, services, server) -> None:
    response = client.post(f"/instances/{server.id}/edit", headers=HX, data=ac_form(**{
        "display_name": "Renamed", "Server.Name": "On the list",
        "track": "ks_nurburgring|layout_gp_a", "slots.abarth500": "6"}))
    assert "Saved" in response.headers["hx-trigger"]
    cfg = saved(services, server)
    assert cfg["Event"]["Layout"] == "layout_gp_a"
    assert cfg["Cars"]["abarth500"]["Slots"] == 6
    assert services.store.get(server.id).name == "Renamed"
    written = services.store.dir_for(server.id) / "generated/cfg/server_cfg.ini"
    assert "NAME=On the list\n" in written.read_text(encoding="utf-8-sig")


def test_a_refused_form_keeps_what_was_typed(client, services, server) -> None:
    before = saved(services, server)
    response = client.post(f"/instances/{server.id}/edit", data=ac_form(**{
        "Server.AdminPassword": "short", "slots.abarth500": "7",
        "Server.Description": "<b>Hi</b>"}))
    page = unescaped(response)
    assert "Admin password must be at least 8 characters" in page
    assert 'name="slots.abarth500" value="7"' in page
    assert "&lt;b&gt;Hi&lt;/b&gt;" in response.text
    assert saved(services, server) == before


def test_content_that_is_gone_can_still_be_deselected(client, services, server) -> None:
    add_ac_mod(services)
    form = ac_form(**{"track": "my_track|gp", "slots.my_car": "2"})
    assert "Saved" in client.post(f"/instances/{server.id}/edit", headers=HX,
                                  data=form).headers["hx-trigger"]
    services.ac_mods.delete("pack")
    page = unescaped(client.get(f"/instances/{server.id}/edit"))
    assert "Car 'my_car' was not found" in page and "Track 'my_track' was not found" in page
    assert 'name="slots.my_car" value="2"' in page
    assert "my_track / gp (not found)" in page


def test_download_links_are_offered_for_mods_only(client, services, server) -> None:
    add_ac_mod(services)
    page = client.get(f"/instances/{server.id}/edit").text
    assert 'name="download.Cars.my_car"' in page
    assert 'name="download.Tracks.my_track"' in page
    assert 'name="version.Tracks.my_track" value="3.0"' in page     # the mod's own
    assert "download.Cars.abarth500" not in page

    link = "https://example.com/car.zip"
    client.post(f"/instances/{server.id}/edit", data=ac_form(**{
        "track": "my_track|gp", "slots.my_car": "2",
        "download.Cars.my_car": link, "version.Cars.my_car": "1.2"}))
    content = (services.store.dir_for(server.id)
               / "generated/cfg/cm_content/content.json")
    assert json.loads(content.read_text()) == {
        "cars": {"my_car": {"url": link, "version": "1.2"}}}


def test_an_ac_server_has_no_evo_mode_fragment(client, server) -> None:
    assert client.get(f"/instances/{server.id}/edit/mode-fragment").status_code == 404


def test_the_page_says_when_the_stock_content_is_missing(client, services, server) -> None:
    assert "stock cars and" not in client.get(f"/instances/{server.id}/edit").text
    ac.game_dir_in(services.settings.library_dir).unlink()
    page = unescaped(client.get(f"/instances/{server.id}/edit"))
    assert 'data-testid="no-stock"' in page
    assert "acServer.exe was not found" not in page


# -- running ------------------------------------------------------------------ #


def test_starting_and_a_refused_start(client, services, server, docker) -> None:
    assert "Started" in client.post(f"/instances/{server.id}/start",
                                    headers=HX).headers["hx-trigger"]
    assert ("start", server.id) in docker.calls
    cfg = saved(services, server)
    cfg["Cars"] = {}
    services.store.save_config(server, cfg)
    response = client.post(f"/instances/{server.id}/restart", headers=HX)
    assert response.headers["hx-redirect"] == f"/instances/{server.id}/edit"


def test_the_list_shows_the_game_and_only_history(client, server, new_instance) -> None:
    evo = new_instance("Evo")
    page = client.get("/").text
    assert f'hx-get="/instances/{server.id}/history"' in page
    assert f'hx-get="/instances/{evo.id}/players"' in page
    assert "magione" in page and "1 (10 slots)" in page

    # Its Players page is the history too, with no tab that leads nowhere.
    for path in ("players", "history"):
        body = client.get(f"/instances/{server.id}/{path}", headers=HX).text
        assert 'data-testid="history"' in body and "tab-players" not in body
    assert "tab-players" in client.get(f"/instances/{evo.id}/history", headers=HX).text


def test_ports_are_checked_across_games(client, services, server, new_instance) -> None:
    new_instance("Evo", port=9600)
    response = client.post(f"/instances/{server.id}/edit", data=ac_form())
    assert "Port 9600/tcp is already used by 'Evo'" in unescaped(response)


# -- mods --------------------------------------------------------------------- #


def test_uploading_a_mod(client, services, server) -> None:
    response = upload(client, "pack.zip", AC_CAR | AC_TRACK)
    page = unescaped(response)
    assert "Uploaded 'pack': 1 car and 1 track." in page
    for text in ("My Car GT", "my_car", "2 skins", "My Track - GP: 24 pits, AI line",
                 "My Track - Club: 6 pits"):
        assert text in page
    kept = {path.name for path in services.settings.ac_mods_dir.rglob("*")
            if path.is_file()}
    assert "my_car.kn5" not in kept and "livery.dds" not in kept
    # The other game's store, and tab, have nothing of it.
    assert list(services.settings.mods_dir.iterdir()) == []
    assert 'data-package="pack"' not in client.get("/mods").text
    assert 'data-package="pack"' in client.get("/mods?game=ac").text


def test_a_mod_shows_who_uses_it_and_can_be_deleted(client, services, server) -> None:
    add_ac_mod(services)
    client.post(f"/instances/{server.id}/edit",
                data=ac_form(**{"display_name": "Racer", "slots.my_car": "1"}))
    assert "still used by Racer" in client.get("/mods?game=ac").text
    page = unescaped(client.post("/mods/delete", data={"game": "ac", "name": "pack"}))
    assert "Deleted 'pack'" in page and 'data-testid="no-mods"' in page
    assert list(services.settings.ac_mods_dir.iterdir()) == []


def mod_sections(client) -> dict[str, str]:
    """The Mods page's sections, by kind."""
    page = unescaped(client.get("/mods?game=ac"))
    parts = re.split(r'data-testid="mods-(cars|tracks|other)"', page)
    return dict(zip(parts[1::2], parts[2::2]))


def test_cars_and_tracks_have_their_own_sections(client, services) -> None:
    add_ac_mod(services, "a-car", AC_CAR)
    sections = mod_sections(client)
    assert 'data-package="a-car"' in sections["cars"]
    assert "No tracks installed." in sections["tracks"]

    add_ac_mod(services, "a-track", AC_TRACK)
    sections = mod_sections(client)
    assert list(sections) == ["cars", "tracks"]
    assert 'data-package="a-track"' not in sections["cars"]
    assert 'data-package="a-car"' not in sections["tracks"]
    assert 'data-package="a-track"' in sections["tracks"]
    assert "Delete removes them all" not in sections["cars"] + sections["tracks"]


def test_a_mod_says_what_its_author_wrote(client, services) -> None:
    about = {"name": "My Car GT", "brand": "Mine", "year": 2021, "tags": ["#rwd", 7, None],
             "description": "Fast.<br>Very &quot;fast&quot;<script>alert(1)</script>",
             "url": "javascript:alert(1)",
             "specs": {"bhp": "500 bhp", "acceleration": "--s 0-100", "weight": None}}
    add_ac_mod(services, files={"my_car/data.acd": b"x",
                                "my_car/ui/ui_car.json": json.dumps(about).encode()})
    page = client.get("/mods?game=ac").text
    for text in ("<dd>Mine</dd>", "<dd>2021</dd>", "<dd>500 bhp</dd>", ">rwd</span>",
                 "Fast.\nVery &#34;fast&#34;alert(1)"):
        assert text in page, text
    for text in ("--s", "<script>alert", "javascript:", "None"):
        assert text not in page, text


PICTURES = {"My Mod v2/content/cars/my_car/skins/01_red/Preview.PNG": png(),
            "My Mod v2/content/cars/my_car/skins/02_blue/preview.png": png(8),
            "my_track/ui/gp/preview.png": png(6)}


def picture_urls(client) -> list[str]:
    return list(dict.fromkeys(
        re.findall(r'src="(/mods/picture[^"]+)"', unescaped(client.get("/mods?game=ac")))))


def test_a_mods_own_picture_is_kept_and_shown(client, services) -> None:
    add_ac_mod(services, files=AC_CAR | AC_TRACK | PICTURES)
    car, track = picture_urls(client)       # the first skin's only, and one layout's
    for url, size in ((car, 4), (track, 6)):
        response = client.get(url)
        assert response.content == png(size)
        assert response.headers["content-type"] == "image/png"
        assert "immutable" in response.headers["cache-control"]


@pytest.mark.parametrize("query", [
    {"package": "nope"}, {"id": "nope"}, {"kind": "nope"}, {"kind": "tracks"},
    {"id": "../cars/my_car"}, {"package": "../mods-ac/pack"}])
def test_only_a_stored_picture_is_served(client, services, query) -> None:
    add_ac_mod(services, files=AC_CAR | PICTURES)
    good = {"package": "pack", "kind": "cars", "id": "my_car"}
    assert client.get("/mods/picture", params=good).status_code == 200
    assert client.get("/mods/picture", params=good | query).status_code == 404


def test_something_else_called_a_picture_is_not_served(client, services) -> None:
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    add_ac_mod(services, files=AC_CAR | {
        "My Mod v2/content/cars/my_car/skins/01_red/preview.png": svg})
    assert picture_urls(client) == []
    assert client.get("/mods/picture", params={
        "package": "pack", "kind": "cars", "id": "my_car"}).status_code == 404


def test_pictures_need_a_login(anon) -> None:
    response = anon.get("/mods/picture?package=pack&kind=cars&id=my_car",
                        follow_redirects=False)
    assert response.status_code == 307 and response.headers["location"] == "/login"


def test_the_same_zip_again_only_adds_the_pictures(client, services) -> None:
    add_ac_mod(services)        # as one uploaded before pictures were kept
    store = services.settings.ac_mods_dir
    before = {path: path.read_bytes() for path in store.rglob("*") if path.is_file()}
    everything = AC_CAR | AC_TRACK | PICTURES
    assert "Added its pictures." in unescaped(upload(client, "pack.zip", everything))
    assert len(picture_urls(client)) == 2
    assert {path: path.read_bytes() for path in before} == before

    # Nothing to add, or not the same mod: refused as ever, and nothing is changed.
    now = sorted(store.rglob("*"))
    for files in (everything, {**everything,
                               "My Mod v2/content/cars/my_car/data.acd": b"other"}):
        assert "A mod package called 'pack' already exists" in unescaped(
            upload(client, "pack.zip", files))
        assert sorted(store.rglob("*")) == now


def test_a_mods_warnings_are_in_the_section_they_are_about(client, services) -> None:
    add_ac_mod(services, files=AC_TRACK | {"abarth500/data.acd": b"x"})
    sections = mod_sections(client)
    assert "abarth500 comes with the game" in sections["cars"]
    assert "comes with the game" not in sections["tracks"]


def test_a_package_left_with_nothing_in_it_can_still_be_deleted(client,
                                                                services) -> None:
    (services.settings.ac_mods_dir / "leftover").mkdir(parents=True)
    sections = mod_sections(client)
    assert 'data-package="leftover"' in sections["other"]
    assert 'data-testid="delete-package"' in sections["other"]


@pytest.mark.parametrize("name, data, reason", [
    ("car.7z", b"7z", "'car.7z' is not a .zip"),
    ("car.rar", b"Rar!", "'car.rar' is not a .zip"),
    ("car.zip", b"not a zip", "Not a readable zip archive"),
    ("car.zip", {"data.acd": b"x"}, "zip the folder itself"),
    ("car.zip", {"my_car/data.acd": b"x", "../../etc/passwd": b"x"}, "unsafe path"),
    ("car.zip", {"inner.rar": b"x"}, "holds another archive"),
])
def test_a_refused_upload_leaves_nothing_behind(client, services, name, data,
                                                reason) -> None:
    assert reason in unescaped(upload(client, name, data))
    assert list(services.settings.ac_mods_dir.iterdir()) == []


def test_the_same_content_cannot_be_uploaded_twice(client, services) -> None:
    add_ac_mod(services)
    assert "A mod package called 'pack' already exists" in unescaped(
        upload(client, "pack.zip", AC_CAR))
    assert "'my_car' is already in the package 'pack'" in unescaped(
        upload(client, "other.zip", AC_CAR))
    assert [path.name for path in services.settings.ac_mods_dir.iterdir()] == ["pack"]


def test_a_copy_of_stock_content_is_pointed_out(client) -> None:
    assert "abarth500 comes with the game" in unescaped(
        upload(client, "fast.zip", {"abarth500/data.acd": b"x"}))


def test_the_size_limits_are_on_what_is_kept(client, monkeypatch) -> None:
    from app import mods
    monkeypatch.setattr(mods, "MAX_TOTAL_BYTES", 200)
    models = {f"my_car/part{n}.kn5": b"x" * 100 for n in range(9)}
    assert "Uploaded 'big'" in unescaped(
        upload(client, "big.zip", {"my_car/data.acd": b"x" * 150, **models}))
    assert "expands to more than" in unescaped(
        upload(client, "bigger.zip", {"other/data.acd": b"x" * 300}))


# -- steam -------------------------------------------------------------------- #


def test_steam_has_a_card_for_each_game(client) -> None:
    page = client.get("/steam").text
    assert 'data-testid="install"' in page and 'data-testid="install-ac"' in page
    assert "302550" in page and "4564210" in page
