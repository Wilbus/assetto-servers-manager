"""The Assetto Corsa game module: the content it finds, the files it writes for
AssettoServer, and what it refuses.

The expected files are not guesses. Folders written this way were run with the real
AssettoServer 0.0.54, which read back the names, skins, links and sessions in them.
"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path

import pytest

from app.docker_ctl import DockerController
from app.games import ac, ac_content
from app.instances import InstanceError, InstanceStore
from app.mods import ModError
from fakes import StubDockerClient, StubGameServer
from helpers import (
    AC_CAR,
    AC_TRACK,
    AVA,
    FIXTURE_AC_GAME,
    SAM,
    ac_form,
    add_ac_mod,
)


def config(**sections) -> dict:
    """A valid config on stock content, with some of its settings changed."""
    cfg = ac.default_config()
    cfg["Server"].update(Name="A server", AdminPassword="longenough1")
    cfg["Cars"] = {"abarth500": {"Slots": 2}}
    for section, values in sections.items():
        if section in ("Cars", "Extra", "Plugins"):
            cfg[section] = values
        else:
            cfg[section].update(values)
    return cfg


def modded(**sections) -> dict:
    """The same on the uploaded car and track."""
    return config(**{"Event": {"Track": "my_track", "Layout": "gp"},
                     "Cars": {"my_car": {"Slots": 3}}, **sections})


@pytest.fixture
def store(settings) -> InstanceStore:
    return InstanceStore(settings)


@pytest.fixture
def mods(services) -> Path:
    add_ac_mod(services)
    return services.settings.ac_mods_dir


def available(mods: Path | None = None) -> ac_content.Content:
    return ac_content.available(FIXTURE_AC_GAME, mods)


def files(cfg: dict, mods: Path | None = None) -> dict[str, str]:
    return ac.config_files(cfg, available(mods))


def errors(cfg: dict, mods: Path | None = None) -> list[str]:
    return ac.validate(cfg, FIXTURE_AC_GAME, mods)


# -- content ----------------------------------------------------------------- #


def test_stock_content_is_named_from_its_ids() -> None:
    content = available()
    assert [(car.id, car.name) for car in content.cars] == [
        ("abarth500", "Abarth500"), ("ks_ferrari_488_gt3", "Ferrari 488 Gt3")]
    track = content.track("ks_nurburgring")
    assert track.name == "Nurburgring"
    assert [(one.id, one.name, one.pits) for one in track.layouts] == [
        ("layout_gp_a", "Layout Gp A", None), ("layout_sprint_a", "Layout Sprint A", None)]
    assert [one.id for one in content.track("magione").layouts] == [""]


def test_stock_cars_get_their_skins_from_the_bundled_list() -> None:
    assert "0_white_scorpion" in available().car("abarth500").skins


def test_a_mod_says_what_it_is(mods) -> None:
    content = available(mods)
    car, track = content.car("my_car"), content.track("my_track")
    assert (car.name, car.version, car.skins, car.package) == (
        "My Car GT", "1.2", ("01_red", "02_blue"), "pack")
    assert track.version == "3.0"
    assert [(one.id, one.name, one.pits, one.ai) for one in track.layouts] == [
        ("club", "My Track - Club", 6, False), ("gp", "My Track - GP", 24, True)]


def test_a_mod_never_replaces_stock_content(services) -> None:
    add_ac_mod(services, files={"abarth500/data.acd": b"faster"})
    car = available(services.settings.ac_mods_dir).car("abarth500")
    assert car.package is None
    assert car.data.read_bytes() == b"placeholder abarth500\n"


@pytest.mark.parametrize("raw, expected", [
    (b'\xef\xbb\xbf{"name": "With a BOM"}', {"name": "With a BOM"}),
    (b'{"name": "Broken\nover lines"}', {"name": "Broken over lines"}),
    ('{"name": "Nürburg"}'.encode("cp1252"), {"name": "Nürburg"}),
    (b'{"name": "Stray comma", "pitboxes": "18",}',
     {"name": "Stray comma", "pitboxes": "18"}),
    (b'{"pitboxes": 32}', {"pitboxes": "32"}),
    (b'{"name": ["not", "text"]}', {}),
    (b"[1, 2]", {}),
    (b"", {}),
])
def test_ui_files_are_read_leniently(raw: bytes, expected: dict) -> None:
    assert ac_content.parse_info(raw) == expected


# -- what is kept of a zip ---------------------------------------------------- #


def test_a_zip_is_reduced_to_what_a_server_reads() -> None:
    kept, folders = ac_content.plan_zip(list(AC_CAR | AC_TRACK))
    assert {str(path) for path in kept.values()} == {
        "content/cars/my_car/data.acd", "content/cars/my_car/ui/ui_car.json",
        "content/tracks/my_track/models_gp.ini",
        "content/tracks/my_track/models_club.ini",
        "content/tracks/my_track/gp/data/surfaces.ini",
        "content/tracks/my_track/gp/ai/fast_lane.ai",
        "content/tracks/my_track/club/data/surfaces.ini",
        "content/tracks/my_track/ui/gp/ui_track.json",
        "content/tracks/my_track/ui/club/ui_track.json"}
    assert {str(path) for path in folders} == {
        "content/cars/my_car", "content/cars/my_car/skins/01_red",
        "content/cars/my_car/skins/02_blue", "content/tracks/my_track"}


@pytest.mark.parametrize("name, where", [
    ("my_car/DATA.ACD", "content/cars/my_car/data.acd"),
    ("a\\b\\my_car\\data.acd", "content/cars/my_car/data.acd"),
    ("My_Car/UI/UI_Car.json", "content/cars/My_Car/ui/ui_car.json"),
    ("t/Models_GP.ini", "content/tracks/t/models_GP.ini"),
    ("t/ui/ui_track.json", "content/tracks/t/ui/ui_track.json"),
])
def test_known_files_are_found_at_any_depth_and_in_any_case(name, where) -> None:
    kept, _folders = ac_content.plan_zip([name])
    assert {str(path) for path in kept.values()} == {where}


def test_a_spare_copy_inside_a_car_is_not_another_car() -> None:
    kept, _folders = ac_content.plan_zip(["my_car/data.acd", "my_car/old/data.acd"])
    assert list(kept) == ["my_car/data.acd"]


@pytest.mark.parametrize("names, reason", [
    (["data.acd", "ui/ui_car.json"], "zip the folder itself"),
    (["content/cars/data.acd"], "zip the folder itself"),
    (["ui/ui_track.json"], "zip the folder itself"),
    (["a/my_car/data.acd", "b/My_Car/data.acd"], "twice"),
    (["bad;id/data.acd"], "cannot be used as an id"),
    (["readme.txt"], "No car or track was found"),
    (["mod/car.7z", "readme.txt"], "holds another archive (car.7z)"),
    ([], "No car or track was found"),
])
def test_an_unusable_zip_says_why(names: list[str], reason: str) -> None:
    with pytest.raises(ModError, match=reason.replace("(", r"\(").replace(")", r"\)")):
        ac_content.plan_zip(names)


# -- the files it writes ------------------------------------------------------ #


def test_server_cfg() -> None:
    cfg = config(
        Server={"Name": "Bob's \"srv\"; #1 [x]", "Password": "p=w"},
        Event={"Track": "ks_nurburgring", "Layout": "layout_gp_a", "StartTime": "14:30",
               "TimeMultiplier": 2.5},
        Sessions={"Race": {"Enabled": True, "Laps": 0, "Minutes": 20, "Wait": 30,
                           "OverTime": 90, "ResultScreen": 45, "Open": True}},
        Cars={"abarth500": {"Slots": 2, "Ballast": 40},
              "ks_ferrari_488_gt3": {"Slots": 1}})
    assert files(cfg)["server_cfg.ini"] == """\
[SERVER]
NAME=Bob's "srv"; #1 [x]
CARS=abarth500;ks_ferrari_488_gt3
TRACK=ks_nurburgring
CONFIG_TRACK=layout_gp_a
SUN_ANGLE=24
PASSWORD=p=w
ADMIN_PASSWORD=longenough1
UDP_PORT=9600
TCP_PORT=9600
HTTP_PORT=8081
MAX_CLIENTS=3
REGISTER_TO_LOBBY=0
CLIENT_SEND_INTERVAL_HZ=20
LOOP_MODE=1
TIME_OF_DAY_MULT=2.5
ABS_ALLOWED=1
TC_ALLOWED=1
STABILITY_ALLOWED=0
AUTOCLUTCH_ALLOWED=1
TYRE_BLANKETS_ALLOWED=1
FORCE_VIRTUAL_MIRROR=0
FUEL_RATE=100
TYRE_WEAR_RATE=100
DAMAGE_MULTIPLIER=100
ALLOWED_TYRES_OUT=2
START_RULE=0
RACE_OVER_TIME=90
RESULT_SCREEN_TIME=45
RACE_PIT_WINDOW_START=0
RACE_PIT_WINDOW_END=0
RACE_EXTRA_LAP=0
RACE_GAS_PENALTY_DISABLED=0
MAX_BALLAST_KG=40

[DYNAMIC_TRACK]
SESSION_START=98

[WEATHER_0]
GRAPHICS=3_clear
BASE_TEMPERATURE_AMBIENT=22
BASE_TEMPERATURE_ROAD=8
VARIATION_AMBIENT=0
VARIATION_ROAD=0
WIND_BASE_SPEED_MIN=0
WIND_BASE_SPEED_MAX=5
WIND_BASE_DIRECTION=0
WIND_VARIATION_DIRECTION=0

[PRACTICE]
NAME=Practice
TIME=60
INFINITE=0
IS_OPEN=1

[RACE]
NAME=Race
LAPS=0
TIME=20
WAIT_TIME=30
IS_OPEN=1
"""


def test_practice_of_zero_minutes_never_ends() -> None:
    text = files(config(Sessions={"Practice": {"Enabled": True, "Minutes": 0}}))
    assert "[PRACTICE]\nNAME=Practice\nTIME=60\nINFINITE=1\n" in text["server_cfg.ini"]


def test_a_race_with_laps_is_not_also_a_timed_one() -> None:
    race = {"Enabled": True, "Laps": 5, "Minutes": 20}
    assert "LAPS=5\nTIME=0\n" in files(config(Sessions={"Race": race}))["server_cfg.ini"]


@pytest.mark.parametrize("laps, extra", [(0, 1), (5, 0)])
def test_race_rules(laps: int, extra: int) -> None:
    race = {"Enabled": True, "Laps": laps, "Minutes": 20, "PitFrom": 2, "PitTo": 4,
            "ExtraLap": True}
    cfg = config(Sessions={"Race": race},
                 Realism={"NoCutPenalty": True, "Tyres": " SM, ST;H; "})
    assert errors(cfg) == []
    text = files(cfg)["server_cfg.ini"]
    # The extra lap is for a race by time: one by laps has its number.
    assert (f"RACE_PIT_WINDOW_START=2\nRACE_PIT_WINDOW_END=4\nRACE_EXTRA_LAP={extra}\n"
            "RACE_GAS_PENALTY_DISABLED=1\n") in text
    assert "\nLEGAL_TYRES=SM;ST;H\n" in text


def sections(text: str, name: str) -> list[str]:
    return [part for part in text.split("\n\n") if part.startswith(f"[{name}")]


def test_weather_varies_by_so_much_either_way() -> None:
    weather, = sections(files(config(Event={
        "AmbientVariation": 3, "RoadVariation": 2, "WindVariation": 45,
    }))["server_cfg.ini"], "WEATHER_")
    # The server takes the whole width.
    assert "VARIATION_AMBIENT=6\nVARIATION_ROAD=4\n" in weather
    assert "WIND_VARIATION_DIRECTION=90" in weather


def test_the_server_can_pick_from_several_weathers() -> None:
    event = {"MoreWeather": ["6_mid_clouds", "3_clear"], "MoreWeatherFx": ["7"]}
    cfg = config(Event=event)
    assert errors(cfg) == []

    def graphics() -> list[str]:
        found = sections(files(cfg)["server_cfg.ini"], "WEATHER_")
        assert [part.split("]")[0] for part in found] == [
            f"[WEATHER_{number}" for number in range(len(found))]
        return [part.split("\n")[1] for part in found]

    assert graphics() == ["GRAPHICS=3_clear", "GRAPHICS=6_mid_clouds"]
    cfg["Event"]["WeatherFx"] = True        # which has a list of its own
    assert graphics() == ["GRAPHICS=3_clear_type=15", "GRAPHICS=3_clear_type=7"]


def test_the_welcome_message_and_csp_options_are_files_of_their_own() -> None:
    cfg = config()
    assert set(files(cfg)) == {"server_cfg.ini", "entry_list.ini", "extra_cfg.yml"}
    assert "WELCOME_MESSAGE" not in files(cfg)["server_cfg.ini"]
    cfg["Server"]["WelcomeMessage"] = "Hello,\n\tdrive clean"
    cfg["Csp"]["ExtraOptions"] = "[PITS_SPEED_LIMITER]\nSPEED_KMH = 60"
    written = files(cfg)
    assert "\nWELCOME_MESSAGE=/config/welcome.txt\n" in written["server_cfg.ini"]
    assert written["welcome.txt"] == "Hello,\n drive clean"
    assert written["csp_extra_options.ini"] == "[PITS_SPEED_LIMITER]\nSPEED_KMH = 60\n"


@pytest.mark.parametrize("csp, track", [
    ({"Required": False, "MinVersion": 2651, "CarPhysics": True}, "magione"),
    ({"Required": True}, "csp/0/../magione"),
    ({"Required": True, "MinVersion": 1937}, "csp/1937/../magione"),
    ({"Required": True, "MinVersion": 2651, "CarPhysics": True},
     "csp/2651/../B/../magione"),
    ({"Required": True, "MinVersion": 2651, "CarPhysics": True, "TrackPhysics": True,
      "HidePitCrew": True}, "csp/2651/../H/../magione"),
])
def test_requiring_csp_goes_in_the_tracks_name(csp: dict, track: str) -> None:
    cfg = config(Csp=csp)
    assert errors(cfg) == []
    assert f"\nTRACK={track}\n" in files(cfg)["server_cfg.ini"]


def test_weather_fx_goes_in_the_graphics_name() -> None:
    cfg = config(Event={"WeatherFx": True, "WeatherFxType": "7"})
    written = files(cfg)
    assert "GRAPHICS=3_clear_type=7\n" in written["server_cfg.ini"]
    assert json.loads(written["extra_cfg.yml"])["EnableWeatherFx"] is True


def test_entry_list_has_a_numbered_slot_each_and_deals_out_the_skins(mods) -> None:
    cfg = modded(Cars={"my_car": {"Slots": 3, "Ballast": 20, "Restrictor": 5},
                       "abarth500": {"Slots": 0}, "ks_ferrari_488_gt3": {"Slots": 1}})
    text = files(cfg, mods)["entry_list.ini"]
    assert text.startswith(
        "[CAR_0]\nMODEL=my_car\nSKIN=01_red\nBALLAST=20\nRESTRICTOR=5\n\n"
        "[CAR_1]\nMODEL=my_car\nSKIN=02_blue\nBALLAST=20\nRESTRICTOR=5\n\n"
        "[CAR_2]\nMODEL=my_car\nSKIN=01_red\nBALLAST=20\nRESTRICTOR=5\n\n"
        "[CAR_3]\nMODEL=ks_ferrari_488_gt3\nSKIN=")
    assert "abarth500" not in text and "CAR_4" not in text


def test_reserved_slots_come_first() -> None:
    cfg = config(Cars={"abarth500": {"Slots": 3, "Reserved": [AVA, SAM]},
                       "ks_ferrari_488_gt3": {"Slots": 1, "Reserved": [AVA]}})
    assert errors(cfg) == []
    text = files(cfg)["entry_list.ini"]
    assert [next((line for line in part.split("\n") if line.startswith("GUID=")), "")
            for part in sections(text, "CAR_")] == [
        f"GUID={AVA}", f"GUID={SAM}", "", f"GUID={AVA}"]


def test_traffic_marks_the_slots_it_may_drive(mods) -> None:
    cfg = modded(Options={"Ai": True, "AiMaxPlayers": 2},
                 Cars={"my_car": {"Slots": 1, "Ai": "auto"},
                       "abarth500": {"Slots": 1, "Ai": "fixed"}})
    assert errors(cfg, mods) == []
    written = files(cfg, mods)
    assert "AI=auto\n" in written["entry_list.ini"]
    assert "AI=fixed\n" in written["entry_list.ini"]
    extra = json.loads(written["extra_cfg.yml"])
    assert extra["EnableAi"] is True
    # AssettoServer 0.0.54's own defaults, by its own names.
    assert extra["AiParams"] == {
        "MaxPlayerCount": 2, "AiPerPlayerTargetCount": 10, "MaxAiTargetCount": 300,
        "MaxSpeedKph": 80, "MinAiSafetyDistanceMeters": 20,
        "MaxAiSafetyDistanceMeters": 70, "TwoWayTraffic": False,
        "AiBehaviorUpdateIntervalHz": 2, "MinSpawnDistancePoints": 100,
        "MaxSpawnDistancePoints": 400, "SpawnSafetyDistanceToPlayerMeters": 150,
        "PlayerRadiusMeters": 200, "PlayerPositionOffsetMeters": 100,
        "MaxPlayerDistanceToAiSplineMeters": 7, "MaxSpeedVariationPercent": 0.15,
        "RightLaneOffsetKph": 10, "LaneWidthMeters": 3, "SplineHeightOffsetMeters": 0}
    cfg["Options"]["Ai"] = False
    assert "AI=" not in files(cfg, mods)["entry_list.ini"]


def test_a_line_break_cannot_add_settings_of_its_own() -> None:
    cfg = config(Server={"Name": "x\nADMIN_PASSWORD=mine\r\n[RACE]"})
    text = files(cfg)["server_cfg.ini"]
    assert "NAME=x ADMIN_PASSWORD=mine  [RACE]\n" in text
    assert "\n[RACE]" not in text


def test_settings_added_by_hand_are_kept_but_do_not_win_over_the_form() -> None:
    cfg = config(
        Server={"Description": 'Two lines\nand a "quote"'},
        Extra={"MaxPing": 300, "EnableAi": True,
               "AiParams": {"MaxSpeedKph": 90, "HideAiCars": True},
               "IgnoreConfigurationErrors": {"UnsafeAdminWhitelist": True}},
        Plugins={"RandomWeatherConfiguration": {"MinWeatherDurationMinutes": 5}})
    first, _, plugin = files(cfg)["extra_cfg.yml"].partition("---\n")
    assert json.loads(first) == {
        "MaxPing": 300, "EnableAi": False, "UseSteamAuth": False,
        "EnableServerDetails": True, "EnableWeatherFx": False,
        "ServerDescription": 'Two lines\nand a "quote"',
        "AiParams": {**ac.DEFAULTS["Extra"]["AiParams"], "MaxSpeedKph": 90,
                     "HideAiCars": True, "MaxPlayerCount": 0},
        "IgnoreConfigurationErrors": {
            "UnsafeAdminWhitelist": True, "MissingCarChecksums": False,
            "MissingTrackParams": True}}
    assert plugin.startswith("!RandomWeatherConfiguration\n{")
    # The config itself is left alone.
    assert cfg["Extra"]["AiParams"] == {"MaxSpeedKph": 90, "HideAiCars": True}


def test_traffic_settings_added_by_hand_are_the_ones_on_the_page() -> None:
    """The page's fields have AssettoServer's own names and place in the config, so
    saving it keeps what was there, and what it does not know."""
    cfg = config(Extra={"AiParams": {"MaxSpeedKph": 90, "HideAiCars": True}})
    assert ac.value(cfg, "Extra.AiParams.MaxSpeedKph") == 90
    assert ac.value(cfg, "Extra.AiParams.LaneWidthMeters") == 3
    form = {name: [str(raw)] for name, raw in ac_form(
        **{"Extra.AiParams.MaxSpeedKph": 90,
           "Extra.AiParams.MaxSpeedVariationPercent": 0.16}).items()}
    params = ac.apply_form(cfg, form)["Extra"]["AiParams"]
    assert params == {**ac.DEFAULTS["Extra"]["AiParams"], "MaxSpeedKph": 90,
                      "MaxSpeedVariationPercent": 0.16, "HideAiCars": True}
    # One that is not even an object is reported, and saving the page repairs it.
    broken = ac.apply_form(config(Extra={"AiParams": 5}), form)
    assert broken["Extra"]["AiParams"]["MaxSpeedKph"] == 90


def test_presets_set_all_of_the_density_and_nothing_else() -> None:
    density = {field.path.split(".")[-1] for field in ac.FIELDS
               if field.section == "TrafficDensity"}
    for key, _label, values in ac.TRAFFIC_PRESETS:
        assert set(values) == density, key
        cfg = config(Extra={"AiParams": {**values, "LaneWidthMeters": 5.61}})
        assert ac.traffic_preset(cfg) == key
        assert errors(cfg) == []
    assert ac.traffic_preset(config()) == ac.traffic_preset(config(Extra={})) == "default"
    assert ac.traffic_preset(
        config(Extra={"AiParams": {**values, "MaxAiSafetyDistanceMeters": 29}})) == "custom"


CAR_LINK = {"Url": "https://example.com/car.zip", "Version": "1.2"}
TRACK_LINK = {"Url": "https://example.com/track.zip", "Version": ""}


def test_download_links_are_what_content_manager_reads(mods) -> None:
    cfg = modded(Downloads={"Cars": {"my_car": CAR_LINK},
                            "Tracks": {"my_track": TRACK_LINK}})
    assert json.loads(files(cfg, mods)["cm_content/content.json"]) == {
        "track": {"url": "https://example.com/track.zip"},
        "cars": {"my_car": {"url": "https://example.com/car.zip", "version": "1.2"}}}


def test_only_links_of_content_in_use_are_written(mods) -> None:
    cfg = modded(Downloads={"Cars": {"another_car": CAR_LINK, "my_car": {"Url": ""}},
                            "Tracks": {"another_track": TRACK_LINK}})
    assert "cm_content/content.json" not in files(cfg, mods)
    cfg["Cars"]["another_car"] = {"Slots": 1}
    assert list(json.loads(files(cfg, mods)["cm_content/content.json"])) == ["cars"]


def placed(directory: Path) -> set[str]:
    root = directory / "generated"
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


CONFIG_FILES = {"cfg/server_cfg.ini", "cfg/entry_list.ini", "cfg/extra_cfg.yml"}


def test_the_server_is_given_copies_of_just_what_it_uses(store, services, mods) -> None:
    instance = store.create("AC", game="ac")
    directory = store.dir_for(instance.id)
    (directory / "server" / "admins.txt").write_text("the server's own")
    store.save_config(instance, modded())
    track = "content/tracks/my_track"
    expected = CONFIG_FILES | {
        "system/data/surfaces.ini", "content/cars/my_car/data.acd",
        f"{track}/models_gp.ini", f"{track}/gp/data/surfaces.ini"}
    assert placed(directory) == expected

    # Copies: a hard link would hand the store's own file to the server.
    car = directory / "generated/content/cars/my_car/data.acd"
    assert car.read_bytes() == b"my car's physics" and os.stat(car).st_nlink == 1
    # Without a byte order mark the server reads the file as ASCII.
    assert (directory / "generated/cfg/server_cfg.ini").read_bytes()[:3] == b"\xef\xbb\xbf"
    assert (directory / "generated/cfg/extra_cfg.yml").read_bytes()[:1] == b"{"

    # With traffic, the layout's line goes where the server looks for one.
    store.save_config(instance, modded(Options={"Ai": True}))
    assert placed(directory) == expected | {f"{track}/ai/fast_lane.ai"}

    # Another car and track leave nothing behind, and the server's files alone.
    store.save_config(instance, config())
    assert placed(directory) == CONFIG_FILES | {
        "system/data/surfaces.ini", "content/cars/abarth500/data.acd",
        "content/tracks/magione/data/surfaces.ini"}
    assert (directory / "server" / "admins.txt").read_text() == "the server's own"


def test_requiring_csp_moves_what_the_server_reads(store, mods) -> None:
    instance = store.create("AC", game="ac")
    directory = store.dir_for(instance.id)
    cfg = modded(Csp={"Required": True}, Options={"Ai": True},
                 Cars={"my_car": {"Slots": 3, "Ai": "auto"}})
    store.save_config(instance, cfg)
    track = "content/tracks/csp/my_track"
    assert placed(directory) == CONFIG_FILES | {
        "system/data/surfaces.ini", "content/cars/my_car/data.acd",
        f"{track}/gp/data/surfaces.ini", f"{track}/ai/fast_lane.ai"}
    # Content Manager renames this section in the copy that is compared.
    source = mods / "pack/content/tracks/my_track/gp/data/surfaces.ini"
    assert b"[SURFACE_0]" in source.read_bytes()
    assert (directory / f"generated/{track}/gp/data/surfaces.ini").read_bytes() == \
        source.read_bytes().replace(b"[SURFACE_0]", b"[CSPFACE_0]")


# -- what it refuses ---------------------------------------------------------- #


def test_a_new_server_is_ready_to_start() -> None:
    cfg = ac.default_config()
    assert errors(cfg) == []
    # Its own admin password, not one that every server shares.
    assert cfg["Server"]["AdminPassword"] != ac.default_config()["Server"]["AdminPassword"]


@pytest.mark.parametrize("sections, reason", [
    ({"Server": {"Name": " "}}, "Server name must not be empty"),
    ({"Server": {"Name": "Fast x:abc"}}, "must not end in 'x:abc'"),
    ({"Server": {"Name": "two\nlines"}}, "Server name must be plain text on one line"),
    ({"Server": {"Password": "a\nb"}}, "Password must be plain text on one line"),
    ({"Server": {"AdminPassword": "short"}}, "at least 8 characters"),
    ({"Server": {"HttpPort": 9600}}, "HTTP port and TCP port must be different"),
    ({"Server": {"TcpPort": 80}}, "TCP port must be between 1024 and 65535"),
    ({"Server": {"UdpPort": "x"}}, "UDP port must be a number"),
    ({"Event": {"TimeMultiplier": float("nan")}}, "Time multiplier must be a number"),
    ({"Event": {"Track": ""}}, "A track must be selected"),
    ({"Event": {"Track": "gone"}}, "Track 'gone' was not found"),
    ({"Event": {"Layout": "gone"}}, "Track 'magione' has no layout 'gone'"),
    ({"Event": {"StartTime": "25:00"}}, "not a 24-hour HH:MM time"),
    ({"Event": {"Weather": "9_sun"}}, "Weather has an unknown value"),
    ({"Event": {"WindMin": 9, "WindMax": 3}}, "Wind from must not be more"),
    ({"Event": {"Ambient": 5, "RoadOffset": -10}}, "The road must not be below 0"),
    ({"Sessions": {"Practice": {"Enabled": False}}}, "At least one session must be on"),
    ({"Sessions": {"Race": {"Enabled": True, "Laps": 0, "Minutes": 0}}},
     "A race needs a number of laps or minutes"),
    ({"Sessions": {"Practice": {"Enabled": True, "Minutes": 0},
                   "Race": {"Enabled": True, "Laps": 5}}}, "never reaches the next"),
    ({"Cars": {}}, "At least one car needs a slot"),
    ({"Cars": {"abarth500": {"Slots": 0}}}, "At least one car needs a slot"),
    ({"Cars": {"gone": {"Slots": 1}}}, "Car 'gone' was not found"),
    ({"Cars": {"abarth500": {"Slots": 200}, "ks_ferrari_488_gt3": {"Slots": 55}}},
     "255 slots is more than a server can have"),
    ({"Cars": {"abarth500": {"Slots": 1, "Restrictor": 101}}},
     "Restrictor of abarth500 must be between 0 and 100"),
    ({"Cars": {"abarth500": {"Slots": 1, "Ai": "robot"}}}, "unknown AI mode 'robot'"),
    ({"Options": {"Ai": True}}, "This track has no AI line"),
    ({"Options": {"Ai": True}}, "no car is marked for it"),
    ({"Options": {"Ai": True}, "Cars": {"abarth500": {"Slots": 1, "Ai": "fixed"}}},
     "nobody could join"),
    ({"Event": {"MoreWeather": ["9_sun"]}}, "MoreWeather has an unknown value"),
    ({"Event": {"MoreWeatherFx": "7"}}, "MoreWeatherFx has an unknown value"),
    ({"Realism": {"Tyres": "SM;" * 90}}, "Allowed tyres must be at most 255"),
    ({"Realism": {"Tyres": "SM\nST"}}, "Allowed tyres must be plain text on one line"),
    ({"Sessions": {"Race": {"Enabled": True, "Laps": 9, "PitFrom": 5, "PitTo": 3}}},
     "The pit window must not close before it opens"),
    ({"Sessions": {"Race": {"Enabled": True, "Laps": 9, "PitFrom": 9, "PitTo": 9}}},
     "The pit window must open before the race ends"),
    ({"Csp": {"Required": True, "TrackPhysics": True}}, "2000 or newer"),
    ({"Csp": {"Required": True, "MinVersion": 1999, "HidePitCrew": True}},
     "2000 or newer"),
    ({"Server": {"WelcomeMessage": "x" * 1700}}, "would crash the game of players"),
    # Only a required version says what players have.
    ({"Server": {"WelcomeMessage": "x" * 1700}, "Csp": {"MinVersion": 1937}},
     "would crash the game of players"),
    ({"Server": {"WelcomeMessage": "x" * 16_000},
      "Csp": {"Required": True, "MinVersion": 1937}}, "are too long together"),
    ({"Cars": {"abarth500": {"Slots": 1, "Reserved": ["7656119"]}}},
     "'7656119', a reserved slot of 'abarth500', is not a Steam ID"),
    ({"Cars": {"abarth500": {"Slots": 1, "Reserved": [AVA, SAM]}}},
     "has 1 slots, fewer than the 2 players"),
    ({"Options": {"Ai": True},
      "Cars": {"abarth500": {"Slots": 1, "Reserved": [AVA], "Ai": "fixed"}}},
     "are for traffic only"),
    ({"Extra": {"AiParams": 5}}, "Extra.AiParams in assetto_corsa.json"),
    # Without traffic too: the server checks these all the same.
    ({"Extra": {"AiParams": {"MinAiSafetyDistanceMeters": 71}}},
     "The smallest gap between traffic cars must not be more than the largest"),
    ({"Extra": {"AiParams": {"MaxSpawnDistancePoints": 99}}},
     "New traffic cars appear from must not be more than up to"),
    ({"Extra": {"AiParams": {"AiBehaviorUpdateIntervalHz": 0}}},
     "Add cars (times a second) must be between 1 and 100"),
    ({"Extra": {"AiParams": {"LaneWidthMeters": 2}}},
     "Lane width (m) must be between 2.1 and 20"),
    ({"Extra": {"AiParams": {"MaxAiTargetCount": 10.5}}},
     "Traffic cars in total must be a whole number"),
    ({"Extra": {"AiParams": {"MaxSpeedKph": 50, "RightLaneOffsetKph": -50}}},
     "Traffic in right lanes would have no speed left"),
    ({"Cars": {"abarth500": 3}}, "'abarth500' under Cars"),
])
def test_what_would_not_run_is_refused(sections: dict, reason: str) -> None:
    assert any(reason in error for error in errors(config(**sections))), \
        errors(config(**sections))


def test_a_long_welcome_message_needs_players_whose_game_can_take_it() -> None:
    cfg = config(Server={"WelcomeMessage": "x" * 1700},
                 Csp={"Required": True, "MinVersion": 1937})
    assert errors(cfg) == []
    assert errors(config(Server={"WelcomeMessage": "x" * 1500})) == []


def test_a_pit_window_of_a_race_that_is_off_does_not_matter() -> None:
    assert errors(config(Sessions={"Race": {"Enabled": False, "PitFrom": 5}})) == []


def test_slots_are_held_to_the_pits_a_track_says_it_has(mods) -> None:
    assert errors(modded(Cars={"my_car": {"Slots": 24}}), mods) == []
    assert errors(modded(Cars={"my_car": {"Slots": 25}}), mods) == [
        "25 slots is more than this track's 24 pits"]


def test_a_car_that_cannot_be_checked_has_to_be_allowed(services) -> None:
    add_ac_mod(services, files={"open_car/ui/ui_car.json": b"{}"})
    mods = services.settings.ac_mods_dir
    cfg = config(Cars={"open_car": {"Slots": 1}})
    assert ["no data.acd" in error for error in errors(cfg, mods)] == [True]
    cfg["Options"]["MissingCarChecksums"] = True
    assert errors(cfg, mods) == []


@pytest.mark.parametrize("url, ok", [
    ("https://example.com/a.zip", True),
    ("http://10.0.0.5:8000/a.zip?x=1#y", True),
    ("ftp://example.com/a.zip", False),
    ("javascript:alert(1)", False),
    ("example.com/a.zip", False),
    ("https://", False),
    ("https://exa mple.com/a.zip", False),
    ("https://[broken", False),
])
def test_download_links_must_be_web_addresses(mods, url: str, ok: bool) -> None:
    link = {"Url": url, "Version": ""}
    found = errors(modded(Downloads={"Cars": {"my_car": link}}), mods)
    assert found == ([] if ok else [
        "The download link for 'my_car' must start with http:// or https://"])
    # One that is only being kept does not get in the way.
    assert errors(modded(Downloads={"Cars": {"other": link}}), mods) == []


def test_modded_content_works_without_the_steam_app(mods, tmp_path) -> None:
    nowhere = tmp_path / "not-installed"
    assert ac.validate(modded(), nowhere, mods) == []
    assert "Steam page" in " ".join(ac.validate(config(), nowhere, mods))


# -- the form ----------------------------------------------------------------- #


def submitted(**overrides) -> dict[str, list[str]]:
    return {name: [value] for name, value in ac_form(**overrides).items()}


def test_a_form_that_changes_nothing_changes_nothing() -> None:
    cfg = config(Cars={"abarth500": {"Slots": 4, "Ballast": 0, "Restrictor": 0,
                                     "Ai": "none"}})
    assert ac.apply_form(deepcopy(cfg), submitted()) == cfg


def test_the_form_sets_the_grid_the_track_and_the_links() -> None:
    cfg = config(Cars={"abarth500": {"Slots": 4}, "not_on_the_page": {"Slots": 1}},
                 Downloads={"Cars": {"my_car": CAR_LINK, "not_on_the_page": CAR_LINK}})
    ac.apply_form(cfg, submitted(**{
        "track": "ks_nurburgring|layout_gp_a",
        "slots.abarth500": "0",
        "slots.my_car": "3", "ballast.my_car": "10", "restrictor.my_car": "",
        "ai.my_car": "auto",
        "download.Cars.my_car": "", "version.Cars.my_car": "1.2",
        "download.Tracks.my_track": " https://example.com/t.zip ",
        "version.Tracks.my_track": "3.0"}))
    assert (cfg["Event"]["Track"], cfg["Event"]["Layout"]) == (
        "ks_nurburgring", "layout_gp_a")
    assert cfg["Cars"] == {
        "not_on_the_page": {"Slots": 1},
        "my_car": {"Slots": 3, "Ballast": 10, "Restrictor": 0, "Ai": "auto"}}
    assert cfg["Downloads"] == {
        "Cars": {"not_on_the_page": CAR_LINK},
        "Tracks": {"my_track": {"Url": "https://example.com/t.zip", "Version": "3.0"}}}


def test_the_form_sets_reserved_slots_and_more_weathers() -> None:
    cfg = config(Event={"MoreWeatherFx": ["7"]})
    form = submitted(**{"reserved.abarth500": f" {AVA}, {SAM}\t{AVA};"})
    ac.apply_form(cfg, form | {"MoreWeather": ["6_mid_clouds", "7_heavy_clouds"]})
    assert cfg["Cars"]["abarth500"]["Reserved"] == [AVA, SAM]
    assert cfg["Event"]["MoreWeather"] == ["6_mid_clouds", "7_heavy_clouds"]
    assert cfg["Event"]["MoreWeatherFx"] == []      # none ticked
    ac.apply_form(cfg, submitted(**{"reserved.abarth500": " "}))
    assert "Reserved" not in cfg["Cars"]["abarth500"]


def test_a_form_from_elsewhere_does_not_untick_everything() -> None:
    cfg = config()
    assert ac.apply_form(deepcopy(cfg), {"display_name": ["x"]}) == cfg


@pytest.mark.parametrize("name, value, reason", [
    ("Server.TcpPort", "abc", "TCP port must be a number"),
    ("slots.abarth500", "2.5", "Slots of abarth500 must be a whole number"),
])
def test_a_number_that_is_not_one_is_named(name, value, reason) -> None:
    with pytest.raises(ValueError, match=reason):
        ac.apply_form(config(), submitted(**{name: value}))


# -- running ------------------------------------------------------------------ #


@pytest.mark.parametrize("cars, options, expected", [
    ({"a": {"Slots": 3}, "b": {"Slots": 2}}, {}, 5),
    ({"a": {"Slots": 3, "Ai": "fixed"}, "b": {"Slots": 2}}, {"Ai": True}, 2),
    ({"a": {"Slots": 9, "Ai": "auto"}}, {"Ai": True, "AiMaxPlayers": 4}, 4),
    ({"a": {"Slots": 9, "Ai": "auto"}}, {"Ai": False, "AiMaxPlayers": 4}, 9),
    ({}, {}, None),
])
def test_max_players_leaves_out_slots_for_traffic(cars, options, expected) -> None:
    assert ac.max_players(config(Cars=cars, Options=options)) == expected


def test_player_count_comes_from_info() -> None:
    server = StubGameServer(clients=7, path="/INFO")
    try:
        cfg = config(Server={"HttpPort": server.port})
        assert ac.query_players("127.0.0.1", cfg) == 7
        for body in (b"nonsense", b"[]", b'{"clients": "7"}', b'{"clients": true}'):
            server.body = body
            assert ac.query_players("127.0.0.1", cfg) is None
    finally:
        server.close()
    assert ac.query_players("127.0.0.1", cfg, timeout=0.2) is None


def test_the_container_sees_only_its_own_files(settings, store) -> None:
    instance = store.create("AC", game="ac")
    controller = DockerController(settings, store)
    controller._client = client = StubDockerClient()
    controller.create(instance)
    base = f"{settings.host_data_dir}/instances/ac"
    assert client.created["volumes"] == {
        f"{base}/server": {"bind": "/data", "mode": "rw"},
        f"{base}/generated/cfg": {"bind": "/config", "mode": "ro"},
        f"{base}/generated/content": {"bind": "/data/content", "mode": "ro"},
        f"{base}/generated/system": {"bind": "/data/system", "mode": "ro"}}
    assert client.created["image"] == "ac-server:latest"
    # Not root, nor root's group.
    assert client.created["user"] == f"{settings.server_uid}:{settings.server_uid}"
    assert client.created["network"] == "acevo-servers"
    assert client.created["ports"] == {"9600/tcp": 9600, "9600/udp": 9600,
                                       "8081/tcp": 8081}
    # Docker would make a missing folder itself, as root.
    assert all(Path(source).is_dir() for source in client.created["volumes"])


def test_only_the_top_of_the_servers_folder_changes_hands(tmp_path) -> None:
    # Anything below it could be a link the server made, which a chown follows.
    assert list(ac.server_paths(tmp_path)) == [tmp_path / "server"]


def test_a_broken_config_names_the_part(store) -> None:
    instance = store.create("AC", game="ac")
    path = store.dir_for(instance.id) / ac.CONFIG_FILENAME
    path.write_text('{"Cars": []}')
    with pytest.raises(InstanceError, match="Cars is not an object"):
        store.load_config(instance)


def test_preview_shows_every_file(mods) -> None:
    text = ac.preview(modded(Downloads={"Cars": {"my_car": CAR_LINK}}),
                      FIXTURE_AC_GAME, mods)
    for name in ("server_cfg.ini", "entry_list.ini", "extra_cfg.yml",
                 "cm_content/content.json"):
        assert f"=== {name} ===" in text
