#!/usr/bin/env python3
"""Regression test for the launch-argument encoder.

`known_good_cmdline.txt` holds the -serverconfig/-seasondefinition blobs that the
stock ServerLauncher.exe produced for `server_launcher_practice.json`. It is the
only ground truth we have for the wire format, so any change to acevo_args.py has
to keep reproducing it byte for byte.

Run:  scripts/test.sh tests/test_acevo_args.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import acevo_args

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"


def test_matches_launcher_output() -> None:
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    docs = acevo_args.build_documents(launcher)
    rc = acevo_args.verify(FIXTURES / "known_good_cmdline.txt", docs)
    assert rc == 0, "generated blobs no longer match the launcher-produced ones"


def test_roundtrip() -> None:
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    for doc in acevo_args.build_documents(launcher).values():
        blob = acevo_args.encode_blob(doc)
        assert acevo_args.decode_blob(blob) == acevo_args.to_json_bytes(doc)


def test_argv_shape() -> None:
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    argv = acevo_args.build_launch_args(launcher)
    assert argv[0] == "-serverconfig" and argv[2] == "-seasondefinition"
    # The two documents, then the default log levels.
    assert argv[4:] == ["-log_debug=gameplay,messages"]
    # The entrypoint splits on newlines, so a blob must never contain one.
    assert not any("\n" in a for a in argv)


def test_debug_is_off_unless_asked_for() -> None:
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    assert "-veh_crashdumps" not in acevo_args.build_launch_args(launcher)
    assert acevo_args.wine_debug(launcher) == "-all"


def test_gameplay_and_messages_logs_default_to_debug() -> None:
    # Lap verdicts and car names need them, and configs written before the settings
    # existed have no value, so absent means Debug. Every other channel is untouched.
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    assert acevo_args.build_launch_args(launcher)[4:] == [
        "-log_debug=gameplay,messages"]


def test_debug_settings_reach_the_launch() -> None:
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    documents = acevo_args.build_launch_args(launcher)[:4]

    launcher["Debug"] = {"CrashDumps": True, "WineDebug": "exceptions",
                         "GameplayLog": "trace", "NetworkLog": "debug",
                         "ServerLog": "debug", "OthersLog": "warning",
                         "TrafficLog": "off", "PlatformCoreLog": "default"}
    # One flag per level, channels comma-separated in LOG_CHANNELS order: the
    # server keeps only the last of a repeated flag, so they cannot be split.
    assert acevo_args.build_launch_args(launcher) == [
        *documents, "-veh_crashdumps", "-log_trace=gameplay",
        "-log_debug=server,network,messages", "-log_warning=others",
        "-log_off=traffic"]
    assert "+seh" in acevo_args.wine_debug(launcher)

    launcher["Debug"] = {"GameplayLog": "default", "MessagesLog": "default",
                         "LogLevelsVersion": 2}
    assert acevo_args.build_launch_args(launcher) == documents
    launcher["Debug"] = {"GameplayLog": "info", "MessagesLog": "warning"}
    assert acevo_args.build_launch_args(launcher)[4:] == ["-log_info=gameplay",
                                                          "-log_warning=messages"]


def test_every_channel_and_level_has_its_flag() -> None:
    for level in acevo_args.LOG_LEVELS[1:]:
        debug = {acevo_args.log_level_key(c): level for c in acevo_args.LOG_CHANNELS}
        assert acevo_args.log_flags({"Debug": debug}) == [
            f"-log_{level}=" + ",".join(acevo_args.LOG_CHANNELS)]
    assert acevo_args.log_level_key("platformCore") == "PlatformCoreLog"


def test_wine_debug_is_never_copied_from_the_file() -> None:
    launcher = {"Debug": {"WineDebug": "+relay"}}
    assert acevo_args.wine_debug(launcher) == "-all"


def test_log_levels_are_never_copied_from_the_file() -> None:
    launcher = {"Debug": {"GameplayLog": "-log_trace=all -admin",
                          "ServerLog": "trace,network", "EvilLog": "trace",
                          "NetworkLog": ["debug"]}}
    assert acevo_args.log_flags(launcher) == ["-log_debug=gameplay,messages"]


def test_the_form_offers_exactly_the_known_wine_debug_choices() -> None:
    from app.games.acevo import WINE_DEBUG_OPTIONS
    assert [key for key, _ in WINE_DEBUG_OPTIONS] == list(acevo_args.WINE_DEBUG)


def test_the_form_has_a_level_for_every_channel() -> None:
    from app.games.acevo import FIELDS, LOG_LEVEL_OPTIONS
    fields = [f for f in FIELDS if f.section == "Logging"]
    assert [f.path for f in fields] == [
        f"Debug.{acevo_args.log_level_key(c)}" for c in acevo_args.LOG_CHANNELS]
    assert [key for key, _ in LOG_LEVEL_OPTIONS] == acevo_args.LOG_LEVELS
    # An unsaved select shows the field's default, which must match the launch.
    for field, channel in zip(fields, acevo_args.LOG_CHANNELS):
        assert field.default == acevo_args.log_levels({})[channel]


def test_practice_emits_only_practice_session() -> None:
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    season = acevo_args.build_season_definition(launcher)
    prefixes = {k.split("_")[0] for k in season["game_config"]}
    assert prefixes == {"practice"}, prefixes


def test_fixtures_carry_no_real_credentials() -> None:
    """The fixtures are committed, so they must not contain a usable password.

    The blob is still genuine launcher output for every other field -- only
    admin_password was substituted, byte-for-byte, inside the decoded payload.
    """
    placeholder = "REDACTED-TEST-PASSWORD"
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    server = launcher["Server"]
    assert server["AdminPassword"] == placeholder, server["AdminPassword"]
    assert not server["DriverPassword"] and not server["SpectatorPassword"]

    import json as _json
    import re as _re
    text = (FIXTURES / "known_good_cmdline.txt").read_text()
    for blob in _re.findall(r"-\w+\s+(\S+)", text):
        doc = _json.loads(acevo_args.decode_blob(blob))
        assert doc.get("admin_password", placeholder) == placeholder


def _race_weekend() -> dict:
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    launcher["Event"]["SelectedSessionTypeValue"] = "GameModeType_RACE_WEEKEND"
    return launcher


def test_qualify_prefix_not_qualifying() -> None:
    """The launcher block is QualifyingSession but the protobuf field is qualify_*.

    Emitting qualifying_* makes the server reject the season definition with
    "Cannot find field" and then crash, so this is not cosmetic.
    """
    season = acevo_args.build_season_definition(_race_weekend())
    keys = season["game_config"]
    assert "qualify_max_wait_to_box" in keys
    assert not any(k.startswith("qualifying") for k in keys), \
        [k for k in keys if k.startswith("qualifying")]


def test_race_weekend_field_names_exist_in_schema() -> None:
    """Every emitted field must be one the server actually declares."""
    allowed_prefixes = ("practice_", "qualify_", "warmup_", "race_")
    known = {
        "practice_duration", "practice_time_of_day", "practice_max_wait_to_box",
        "practice_overtime_waiting_next_session",
        "qualify_duration", "qualify_time_of_day", "qualify_max_wait_to_box",
        "qualify_overtime_waiting_next_session",
        "warmup_duration", "warmup_time_of_day", "warmup_max_wait_to_box",
        "warmup_overtime_waiting_next_session",
        "race_duration", "race_duration_type", "race_time_of_day",
        "race_max_wait_to_box", "race_overtime_waiting_next_session",
    }
    season = acevo_args.build_season_definition(_race_weekend())
    for key in season["game_config"]:
        assert key.startswith(allowed_prefixes), key
        assert key in known, f"{key} is not a field AssettoCorsaEVOServer.exe declares"


def test_lap_limited_race_uses_duration_type() -> None:
    """There is no race_laps field; laps ride on race_duration + race_duration_type."""
    launcher = _race_weekend()
    launcher["Sessions"]["RaceSession"]["forceTimeDuration"] = False
    launcher["Sessions"]["RaceSession"]["Duration"] = 12
    cfg = acevo_args.build_season_definition(launcher)["game_config"]
    assert "race_laps" not in cfg
    assert cfg["race_duration"] == 12
    assert cfg["race_duration_type"] == acevo_args.DURATION_LAPS

    launcher["Sessions"]["RaceSession"]["forceTimeDuration"] = True
    cfg = acevo_args.build_season_definition(launcher)["game_config"]
    assert cfg["race_duration_type"] == acevo_args.DURATION_TIME


TRACK = "Eifel|Freeroam|Freeroam|0"


def _freeroam(spawn: str = "Touristenfahrten") -> dict:
    launcher = acevo_args.load_launcher(
        ROOT / "manager/app/games/default_server_launcher.json")
    launcher["Event"]["SelectedSessionTypeValue"] = "GameModeType_FREEROAM"
    launcher["Event"]["SelectedTrackValue"] = TRACK
    launcher["Sessions"]["FreeroamSession"]["SelectedSpawnValue"] = spawn
    return launcher


def _spawn_park(launcher: dict, game_dir=None) -> int:
    season = acevo_args.build_season_definition(launcher, game_dir)
    return season["game_config"]["freeroam_spawn_park"]


def test_freeroam_emits_exactly_its_own_fields() -> None:
    cfg = acevo_args.build_season_definition(_freeroam())["game_config"]
    assert list(cfg) == [
        "freeroam_time_of_day", "freeroam_traffic_mode",
        "freeroam_traffic_quantity", "freeroam_enable_traffic_collisions",
        "freeroam_spawn_park"], list(cfg)
    assert cfg["freeroam_traffic_quantity"] == "FreeRoamTrafficQuantity_Medium"
    assert cfg["freeroam_enable_traffic_collisions"] is True


def test_freeroam_spawn_is_an_index() -> None:
    import json
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        def event(track, spawns):
            return {"track": track, "layout": "Freeroam",
                    "event_name": "Freeroam", "track_length": 0,
                    "spawns": [{"name": s} for s in spawns]}
        (Path(tmp) / "events_freeroam.json").write_text(json.dumps({"events": [
            event("Elsewhere", ["Müllenbach"]),
            event("Eifel", ["Touristenfahrten", "Adenau", "Müllenbach"])]}))
        assert _spawn_park(_freeroam("Touristenfahrten"), tmp) == 0
        assert _spawn_park(_freeroam("Müllenbach"), tmp) == 2
        assert _spawn_park(_freeroam("Atlantis"), tmp) == 0
    # Missing file and missing directory both fall back rather than fail.
    assert _spawn_park(_freeroam("Adenau"), "/nonexistent") == 0
    assert _spawn_park(_freeroam("Adenau")) == 0


def test_a_debug_block_that_is_not_one_means_the_defaults() -> None:
    for debug in (None, "on", ["debug"], 5):
        launcher = {"Debug": debug}
        assert acevo_args.log_flags(launcher) == ["-log_debug=gameplay,messages"]
        assert acevo_args.wine_debug(launcher) == "-all"
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    launcher["Debug"] = None
    assert acevo_args.build_launch_args(launcher)[4:] == [
        "-log_debug=gameplay,messages"]


def test_a_default_saved_before_messages_defaulted_to_debug_is_not_a_choice() -> None:
    # Version 1 forms saved every channel, so messages "default" there only meant
    # it was never changed. Gameplay's default did not change: its "default" was
    # picked on purpose.
    old = {"MessagesLog": "default", "GameplayLog": "default", "ServerLog": "default"}
    assert acevo_args.log_flags({"Debug": old}) == ["-log_debug=messages"]
    # Saved under version 2, "default" is what was picked.
    assert acevo_args.log_flags({"Debug": {**old, "LogLevelsVersion": 2}}) == []
    # Any other level was a choice under either version.
    assert acevo_args.log_flags({"Debug": {"MessagesLog": "info"}}) == [
        "-log_debug=gameplay", "-log_info=messages"]


@pytest.mark.parametrize("debug, upgraded", [
    ({"MessagesLog": "default", "ServerLog": "default", "WineDebug": "off"},
     {"ServerLog": "default", "WineDebug": "off", "LogLevelsVersion": 2}),
    ({"MessagesLog": "info"}, {"MessagesLog": "info", "LogLevelsVersion": 2}),
    ({"MessagesLog": "default", "LogLevelsVersion": 2},
     {"MessagesLog": "default", "LogLevelsVersion": 2}),
    ({"MessagesLog": "default", "LogLevelsVersion": True},  # not a version
     {"LogLevelsVersion": 2}),
    (None, {"LogLevelsVersion": 2}),
])
def test_upgrading_saved_levels_keeps_what_runs(debug, upgraded) -> None:
    launcher = {"Debug": debug}
    before = acevo_args.log_flags(launcher)
    acevo_args.upgrade_log_levels(launcher)
    assert launcher["Debug"] == upgraded
    assert acevo_args.log_flags(launcher) == before
    acevo_args.upgrade_log_levels(launcher)  # and again: nothing more changes
    assert launcher["Debug"] == upgraded


def test_the_entrypoint_can_ask_for_the_http_port(tmp_path, monkeypatch, capsys) -> None:
    config = tmp_path / "server_launcher.json"
    config.write_text('{"Server": {"HttpPort": "8750"}}')
    monkeypatch.setattr("sys.argv", ["acevo_args.py", "-c", str(config), "--http-port"])
    assert acevo_args.main() == 0
    assert capsys.readouterr().out == "8750\n"


def test_the_messages_log_is_filtered_unless_kept() -> None:
    assert acevo_args.filters_messages({})
    assert acevo_args.filters_messages({"Debug": None})
    assert acevo_args.filters_messages({"Debug": {"KeepAllMessages": False}})
    assert not acevo_args.filters_messages({"Debug": {"KeepAllMessages": True}})


@pytest.mark.parametrize("keep, printed", [(False, "yes"), (True, "no")])
def test_the_entrypoint_can_ask_whether_to_filter(tmp_path, keep, printed) -> None:
    launcher = acevo_args.load_launcher(FIXTURES / "server_launcher_practice.json")
    launcher["Debug"] = {"KeepAllMessages": keep}
    config = tmp_path / "server_launcher.json"
    config.write_text(json.dumps(launcher))
    out = subprocess.run([sys.executable, acevo_args.__file__, "-c", str(config),
                          "--filters-messages"], capture_output=True, text=True,
                         check=True)
    assert out.stdout == printed + "\n"
