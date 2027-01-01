"""An Assetto Corsa server's settings page and mods, as a user works with them."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from app.games import ac
from app.util.dotpath import get_path
from fakes import png
from helpers import AC_CAR, AC_TRACK, add_ac_mod, zipped

# name -> (first edit, second edit), as in test_every_field_ui.
EDITS = {
    "display_name": ("First Name", "Bob's <second> name"),
    "Server.Name": ("Server One", 'Server "Two" & co'),
    "Server.Password": ("one", 'pass"two <2>'),
    "Server.AdminPassword": ("admin-one", 'ad"min <two>'),
    "Server.TcpPort": (9801, 9802),
    "Server.UdpPort": (9811, 9812),
    "Server.HttpPort": (9821, 9822),
    "Server.RegisterToLobby": (True, False),
    "Server.Description": ("First\nsecond line", "</textarea><b>bold</b>"),
    "Server.WelcomeMessage": ("Hello\nthere", "</textarea><i>hi</i>"),
    "Event.StartTime": ("09:15", "16:45"),
    "Event.TimeMultiplier": (2.5, 0),
    "Event.WeatherFx": (False, True),
    "Event.Weather": ("6_mid_clouds", None),
    "Event.WeatherFxType": (None, "7"),
    "Event.Ambient": (18, 31),
    "Event.RoadOffset": (-3, 12),
    "Event.WindMin": (1, 2),
    "Event.WindMax": (11, 12),
    "Event.WindDirection": (90, 270),
    "Event.AmbientVariation": (3, 4),
    "Event.RoadVariation": (5, 6),
    "Event.WindVariation": (45, 180),
    "Event.Grip": (91, 92),
    "Sessions.Practice.Enabled": (True, False),
    "Sessions.Practice.Minutes": (21, 22),
    "Sessions.Qualify.Enabled": (True, False),
    "Sessions.Qualify.Minutes": (31, 32),
    "Sessions.Race.Enabled": (False, True),
    "Sessions.Race.Laps": (7, 0),
    "Sessions.Race.Minutes": (41, 42),
    "Sessions.Race.Wait": (51, 52),
    "Sessions.Race.OverTime": (101, 102),
    "Sessions.Race.ResultScreen": (61, 62),
    "Sessions.Race.PitFrom": (2, 3),
    "Sessions.Race.PitTo": (4, 5),
    "Sessions.Race.ExtraLap": (True, False),
    "Sessions.Race.Open": (True, False),
    "Realism.Abs": ("0", "2"),
    "Realism.TractionControl": ("2", "0"),
    "Realism.Fuel": (81, 82),
    "Realism.TyreWear": (71, 72),
    "Realism.Damage": (51, 52),
    "Realism.TyresOut": (-1, 4),
    "Realism.JumpStart": ("1", "2"),
    "Realism.Tyres": ("SM;M", 'S"T, <H>'),
    "Realism.NoCutPenalty": (True, False),
    "Realism.Stability": (True, False),
    "Realism.AutoClutch": (False, True),
    "Realism.TyreBlankets": (False, True),
    "Realism.VirtualMirror": (True, False),
    "Csp.Required": (True, True),       # the next four are only there with it
    "Csp.MinVersion": (2100, 2651),
    "Csp.CarPhysics": (True, False),
    "Csp.TrackPhysics": (False, True),
    "Csp.HidePitCrew": (True, False),
    "Csp.ExtraOptions": ("[A]\nB = 1", "[C]\nD = </textarea>"),
    "Options.SteamAuth": (True, False),
    "Options.MissingCarChecksums": (True, False),
    "Options.MissingTrackParams": (False, True),
    "Options.Ai": (True, True),         # the rest is only there with it
    "Options.AiMaxPlayers": (3, 5),
    "Extra.AiParams.AiPerPlayerTargetCount": (104, 26),
    "Extra.AiParams.MaxAiTargetCount": (208, 52),
    "Extra.AiParams.MaxSpeedKph": (117, 95.5),
    "Extra.AiParams.MinAiSafetyDistanceMeters": (22, 14),
    "Extra.AiParams.MaxAiSafetyDistanceMeters": (47, 28),
    "Extra.AiParams.TwoWayTraffic": (True, False),
    "Extra.AiParams.AiBehaviorUpdateIntervalHz": (6, 4),
    "Extra.AiParams.MinSpawnDistancePoints": (185, 90),
    "Extra.AiParams.MaxSpawnDistancePoints": (475, 390),
    "Extra.AiParams.SpawnSafetyDistanceToPlayerMeters": (260, 120.5),
    "Extra.AiParams.PlayerRadiusMeters": (490, 250),
    "Extra.AiParams.PlayerPositionOffsetMeters": (160, 0),
    "Extra.AiParams.MaxPlayerDistanceToAiSplineMeters": (15, 8.5),
    "Extra.AiParams.MaxSpeedVariationPercent": (0.16, 0),
    "Extra.AiParams.RightLaneOffsetKph": (0, -5),
    "Extra.AiParams.LaneWidthMeters": (5.61, 2.1),
    "Extra.AiParams.SplineHeightOffsetMeters": (0.5, -0.25),
}


@pytest.fixture
def server(services):
    """A server on the uploaded car and track."""
    add_ac_mod(services)
    instance = services.instances.create("AC One", None, ac.KEY)
    cfg = services.store.load_config(instance)
    cfg["Event"].update(Track="my_track", Layout="gp")
    cfg["Cars"] = {"my_car": {"Slots": 3, "Ai": "auto"}}
    services.store.save_config(instance, cfg)
    return instance


@pytest.fixture
def edit(signed_in, server):
    return signed_in.goto(f"/instances/{server.id}/edit")


def field(page, name: str):
    return page.locator(f'#edit-form [name="{name}"]')


def save(signed_in) -> None:
    signed_in.page.get_by_test_id("save").click()
    signed_in.toast("Saved. Restart the server to apply.")
    signed_in.settled()
    expect(signed_in.page.get_by_test_id("dirty")).to_be_hidden()


def test_create_one_from_the_list(signed_in) -> None:
    page = signed_in.page
    page.get_by_test_id("new-server").click()
    page.get_by_test_id("game").select_option(label="Assetto Corsa")
    page.fill("#name", "Magione practice")
    page.get_by_role("button", name="Create").click()
    signed_in.toast("Created Magione practice")
    expect(page.get_by_test_id("errors")).to_have_count(0)      # ready as it is
    expect(page.get_by_test_id("slot-count")).to_have_text("1 car, 10 slots")
    signed_in.goto("/")
    card = page.get_by_test_id("instance-card")
    expect(card.get_by_test_id("game")).to_have_text("Assetto Corsa")
    card.get_by_test_id("start").click()
    signed_in.toast("Started Magione practice")
    expect(card.get_by_test_id("state")).to_have_text("running")
    card.get_by_test_id("players-btn").click()
    dialog = page.get_by_test_id("players-dialog")
    expect(dialog.get_by_test_id("history")).to_be_visible()
    expect(dialog.get_by_test_id("tab-players")).to_have_count(0)


def test_every_field_is_saved_and_shown_back(signed_in, edit, services, server) -> None:
    named = edit.eval_on_selector_all(
        "#ac-settings [name]", "nodes => nodes.map(node => node.name)")
    known = {name for name in named if name.partition(".")[0] not in
             ("slots", "ballast", "restrictor", "reserved", "ai", "download",
              "version")}
    assert known == (set(EDITS) - {"display_name"}) | {
        "track", "ac_present", "MoreWeather", "MoreWeatherFx"}

    signed_in.mark_page()
    field(edit, "Options.Ai").check()
    for part in ("traffic-density", "traffic-more"):
        edit.get_by_test_id(part).locator("summary").click()
    for turn in (0, 1):
        # WeatherFX decides which of the two weather lists is there to use.
        for name, values in EDITS.items():
            new = values[turn]
            if new is None:
                continue
            control = field(edit, name)
            if isinstance(new, bool):
                control.set_checked(new)
            elif control.evaluate("node => node.tagName") == "SELECT":
                control.select_option(new)
            else:
                control.fill(str(new))
        save(signed_in)
        cfg = services.store.load_config(server)
        assert services.store.get(server.id).name == EDITS["display_name"][turn]
        for name, values in EDITS.items():
            if name != "display_name" and values[turn] is not None:
                assert get_path(cfg, name) == values[turn], name
    signed_in.assert_not_reloaded()

    edit.reload()
    for name, values in EDITS.items():
        if isinstance(values[1], bool):
            expect(field(edit, name)).to_be_checked(checked=values[1])
        elif values[1] is not None:
            expect(field(edit, name)).to_have_value(str(values[1]))


def test_slots_count_against_the_tracks_pits(signed_in, edit) -> None:
    count = edit.get_by_test_id("slot-count")
    expect(count).to_have_text("1 car, 3 of 24 pits")
    field(edit, "slots.abarth500").fill("5")
    expect(count).to_have_text("2 cars, 8 of 24 pits")
    expect(edit.get_by_test_id("dirty")).to_be_visible()

    edit.get_by_test_id("track").select_option("my_track|club")
    expect(count).to_have_text("2 cars, 8 of 6 pits")
    expect(count).to_have_class(re.compile("slots-over"))
    edit.get_by_test_id("save").click()
    expect(edit.get_by_test_id("errors")).to_contain_text(
        "8 slots is more than this track's 6 pits")

    # What was typed is still there, and stock tracks do not say how many they have.
    expect(field(edit, "slots.abarth500")).to_have_value("5")
    edit.get_by_test_id("track").select_option("magione|")
    expect(edit.get_by_test_id("slot-count")).to_have_text("2 cars, 8 slots")
    save(signed_in)


def test_cars_can_be_filtered(edit) -> None:
    rows = edit.locator('[data-testid="cars"] tbody tr')
    expect(rows).to_have_count(3)
    edit.get_by_test_id("car-filter").fill("ferrari")
    expect(rows.locator("visible=true")).to_have_count(1)
    edit.get_by_test_id("car-filter").fill("")
    edit.get_by_test_id("used-only").check()
    expect(rows.locator("visible=true")).to_have_count(1)
    expect(rows.locator("visible=true")).to_contain_text("My Car GT")
    expect(edit.get_by_test_id("dirty")).to_be_hidden()     # looking is not editing


def test_download_links_follow_the_track_and_the_grid(signed_in, edit, services,
                                                      server) -> None:
    card = edit.get_by_test_id("downloads")
    car, track = (field(edit, f"download.{key}") for key in
                  ("Cars.my_car", "Tracks.my_track"))
    expect(car).to_be_visible()
    expect(track).to_be_visible()
    expect(field(edit, "version.Cars.my_car")).to_have_value("1.2")
    car.fill("https://example.com/car.zip")
    track.fill("example.com/track.zip")
    edit.get_by_test_id("save").click()
    expect(edit.get_by_test_id("errors")).to_contain_text(
        "The download link for 'my_track' must start with http:// or https://")

    expect(car).to_have_value("https://example.com/car.zip")
    track.fill("https://example.com/track.zip")
    save(signed_in)

    # With only stock content there is nothing to download, but the links are kept.
    edit.get_by_test_id("track").select_option("magione|")
    expect(track).to_be_hidden()
    expect(car).to_be_visible()
    field(edit, "slots.my_car").fill("0")
    field(edit, "slots.abarth500").fill("4")
    expect(card.get_by_test_id("no-downloads")).to_be_visible()
    save(signed_in)
    links = services.store.load_config(server)["Downloads"]
    assert links == {
        "Cars": {"my_car": {"Url": "https://example.com/car.zip", "Version": "1.2"}},
        "Tracks": {"my_track": {"Url": "https://example.com/track.zip",
                                "Version": "3.0"}}}
    field(edit, "slots.my_car").fill("1")
    expect(car).to_have_value("https://example.com/car.zip")
    expect(car).to_be_visible()


def test_choices_that_depend_on_a_switch(edit) -> None:
    stock, fx = field(edit, "Event.Weather"), field(edit, "Event.WeatherFxType")
    expect(stock).to_be_visible()
    expect(fx).to_be_hidden()
    field(edit, "Event.WeatherFx").check()
    expect(stock).to_be_hidden()
    expect(fx).to_be_visible()

    driver = field(edit, "ai.my_car")
    expect(driver).to_be_hidden()
    field(edit, "Options.Ai").check()
    expect(driver).to_be_visible()
    expect(edit.get_by_test_id("no-ai-line")).to_be_hidden()
    edit.get_by_test_id("track").select_option("my_track|club")
    expect(edit.get_by_test_id("no-ai-line")).to_be_visible()


def test_traffic_is_tuned_on_the_page(signed_in, edit, services, server) -> None:
    speed = field(edit, "Extra.AiParams.MaxSpeedKph")
    width = field(edit, "Extra.AiParams.LaneWidthMeters")
    expect(speed).to_be_hidden()
    field(edit, "Options.Ai").check()
    expect(speed).to_be_visible()
    expect(width).to_be_hidden()
    more = edit.get_by_test_id("traffic-more")
    more.locator("summary").click()
    expect(more).to_contain_text("LaneWidthMeters")     # as in a track's own file
    width.fill("5.61")
    save(signed_in)
    expect(width).to_be_visible()       # open, as something in it is set
    params = services.store.load_config(server)["Extra"]["AiParams"]
    assert (params["LaneWidthMeters"], params["PlayerRadiusMeters"]) == (5.61, 200)


def test_a_preset_sets_the_density(signed_in, edit, services, server) -> None:
    preset = edit.get_by_test_id("traffic-preset")
    gap = field(edit, "Extra.AiParams.MaxAiSafetyDistanceMeters")
    few = edit.get_by_test_id("few-traffic-slots")
    expect(preset).to_be_hidden()
    field(edit, "Options.Ai").check()
    expect(preset).to_have_value("default")
    expect(gap).to_be_hidden()
    preset.select_option(label="Heavy")
    expect(gap).to_have_value("28")
    expect(preset).to_have_value("heavy")
    # my_car's three slots are all that traffic has.
    expect(few).to_contain_text("asks for 104 cars around each player, but traffic has 3")
    field(edit, "slots.abarth500").fill("104")
    field(edit, "ai.abarth500").select_option("fixed")
    expect(few).to_be_hidden()
    field(edit, "slots.abarth500").fill("4")
    save(signed_in)
    params = services.store.load_config(server)["Extra"]["AiParams"]
    assert params == {**ac.DEFAULTS["Extra"]["AiParams"], **ac.TRAFFIC_PRESETS[-1][2]}

    expect(preset).to_have_value("heavy")
    expect(gap).to_be_hidden()
    preset.select_option(label="Custom")                # shows what there is to set
    gap.fill("40")
    expect(preset).to_have_value("custom")
    gap.fill("28")
    expect(preset).to_have_value("heavy")
    gap.fill("")
    expect(preset).to_have_value("custom")
    preset.select_option(label="Light")
    expect(gap).to_have_value("66")
    save(signed_in)
    edit.reload()
    expect(preset).to_have_value("light")


def test_a_number_out_of_range_is_never_refused_in_silence(edit) -> None:
    """The browser stops the save, and has nowhere to say why when the field is out
    of sight."""
    field(edit, "Options.Ai").check()
    more = edit.get_by_test_id("traffic-more")
    width = field(edit, "Extra.AiParams.LaneWidthMeters")
    more.locator("summary").click()
    width.fill("1")
    more.locator("summary").click()
    expect(width).to_be_hidden()
    edit.get_by_test_id("save").click()
    expect(width).to_be_focused()                       # opened to show it
    field(edit, "Options.Ai").uncheck()
    expect(width).to_be_hidden()
    edit.get_by_test_id("save").click()
    expect(edit.get_by_test_id("toast")).to_contain_text("Lane width (m): Value must")


def test_csp_options_show_when_it_is_required(signed_in, edit, services, server) -> None:
    required, version = field(edit, "Csp.Required"), field(edit, "Csp.MinVersion")
    physics = field(edit, "Csp.CarPhysics")
    expect(version).to_be_hidden()
    expect(field(edit, "Csp.ExtraOptions")).to_be_visible()
    required.check()
    physics.check()
    edit.get_by_test_id("save").click()
    expect(edit.get_by_test_id("errors")).to_contain_text("to be 2000 or newer")
    version.fill("2651")
    save(signed_in)
    required.uncheck()
    expect(version).to_be_hidden()
    save(signed_in)
    # Out of sight, not lost.
    csp = services.store.load_config(server)["Csp"]
    assert (csp["Required"], csp["MinVersion"], csp["CarPhysics"]) == (False, 2651, True)


def test_more_weathers_and_reserved_slots(signed_in, edit, services, server) -> None:
    more, fx = edit.get_by_test_id("MoreWeather"), edit.get_by_test_id("MoreWeatherFx")
    expect(fx).to_be_hidden()
    more.locator("summary").click()
    more.get_by_label("Mid clouds").check()
    field(edit, "reserved.my_car").fill("76561198000000001 76561198000000002")
    save(signed_in)
    cfg = services.store.load_config(server)
    assert cfg["Event"]["MoreWeather"] == ["6_mid_clouds"]
    assert cfg["Cars"]["my_car"]["Reserved"] == [
        "76561198000000001", "76561198000000002"]

    edit.reload()
    expect(more.get_by_label("Mid clouds")).to_be_checked()     # open, as one is ticked
    expect(field(edit, "reserved.my_car")).to_have_value(
        "76561198000000001, 76561198000000002")
    field(edit, "Event.WeatherFx").check()
    expect(more).to_be_hidden()
    expect(fx).to_be_visible()


def test_mods_have_a_tab_for_each_game(signed_in) -> None:
    page = signed_in.goto("/mods")
    page.get_by_test_id("mods-tab-ac").click()
    expect(page.get_by_test_id("mods-tab-ac")).to_have_attribute("aria-current", "page")
    signed_in.mark_page()

    def upload(name: str, data: bytes) -> None:
        page.get_by_test_id("upload-file").set_input_files(
            {"name": name, "mimeType": "application/zip", "buffer": data})
        page.get_by_test_id("upload").click()

    upload("pack.rar", b"Rar!")
    signed_in.toast("'pack.rar' is not a .zip")
    upload("pack.zip", zipped(AC_CAR | AC_TRACK))
    signed_in.toast("Uploaded 'pack': 1 car and 1 track.")
    # It has both, so it is in both sections, each with only its own kind.
    cars = page.get_by_test_id("mods-cars").locator('[data-package="pack"]')
    tracks = page.get_by_test_id("mods-tracks").locator('[data-package="pack"]')
    expect(cars).to_contain_text("My Car GT")
    expect(cars).not_to_contain_text("My Track")
    expect(tracks).to_contain_text("My Track - GP: 24 pits, AI line")
    expect(tracks).not_to_contain_text("My Car GT")
    signed_in.settled()
    expect(tracks.get_by_test_id("delete-package")).to_be_hidden()
    tracks.locator("summary").click()
    tracks.get_by_test_id("delete-package").click()
    expect(page.get_by_test_id("confirm-dialog")).to_contain_text(
        "This deletes 1 car and 1 track.")
    page.locator("[data-confirm-ok]").click()
    signed_in.toast("Deleted 'pack'")
    expect(page.get_by_test_id("no-mods")).to_be_visible()
    signed_in.assert_not_reloaded()


def test_mods_open_and_sections_collapse(signed_in, services) -> None:
    add_ac_mod(services, "a-car", AC_CAR | {
        "My Mod v2/content/cars/my_car/skins/01_red/preview.png": png(8)})
    add_ac_mod(services, "a-track", AC_TRACK)
    page = signed_in.goto("/mods?game=ac")
    car = page.locator('[data-package="a-car"]')
    picture = car.get_by_test_id("mod-picture")
    expect(picture).to_be_visible()
    page.wait_for_function("i => i.complete && i.naturalWidth === 8",
                           arg=picture.element_handle())

    # A row opens to tell more.
    expect(car.get_by_text("2 skins")).to_be_hidden()
    car.locator("summary").click()
    expect(car.get_by_text("2 skins")).to_be_visible()

    # A section closes on its own, and both are remembered.
    page.get_by_test_id("mods-tracks").locator("> summary").click()
    track = page.locator('[data-package="a-track"]')
    for _ in range(2):
        expect(track).to_be_hidden()
        expect(car.get_by_text("2 skins")).to_be_visible()
        page.reload()

    # An upload swaps the list, which must not undo that either.
    page.get_by_test_id("upload-file").set_input_files(
        {"name": "b.zip", "mimeType": "application/zip",
         "buffer": zipped({"other_car/data.acd": b"x"})})
    page.get_by_test_id("upload").click()
    signed_in.toast("Uploaded 'b'")
    expect(page.locator('[data-package="b"]')).to_be_visible()
    expect(track).to_be_hidden()
    expect(car.get_by_text("2 skins")).to_be_visible()
