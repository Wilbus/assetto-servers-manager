"""Every field on the edit page, changed at least twice through the browser.

Each round changes the values, saves without reloading (so the second round runs
on the swapped-in page), and checks what landed on disk. A final reload checks the
page shows it back. Every test also asserts that the fields it edits are exactly
the fields the form has, so adding a field fails here until it is covered.

Each round's values differ from the last, and from field to field, so a value
saved under the wrong name shows up.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

import acevo_args
from app.games.acevo import LOG_FIELDS
from app.util.dotpath import get_path

MODE = "Event.SelectedSessionTypeValue"
TRACK = "Event.SelectedTrackValue"
FREE = "Sessions.FreeroamSession."
SPAWN = FREE + "SelectedSpawnValue"

PRACTICE = "GameModeType_PRACTICE"
WEEKEND = "GameModeType_RACE_WEEKEND"
FREEROAM = "GameModeType_FREEROAM"

SESSIONS = ["PracticeSession", "QualifyingSession", "WarmupSession", "RaceSession"]
CARS = ["preset_695b_mech_1", "preset_gtam_mech_1", "preset_75t_mech_1",
        "preset_m4gt3_mech_1", "preset_gt3rs_mech_1", "preset_stevo2_mech_1"]

COTA_RACE = "Circuit Of The Americas|GP|GP Race|5515"
BRANDS_RACE = "Brands Hatch|GP|GP Race|3916"
EIFEL = "Eifel|Freeroam|Freeroam|0"
ISLAND = "Test Island|Coast|Freeroam|0"

LISTING = "MultiplayerServerListSessionType_"
WEATHER = "GameModeSelectionWeatherType_"
BEHAVIOUR = "GameModeSelectionWeatherBehaviour_"

# Every level but "default", gameplay's first being Trace (it starts at Debug).
LEVELS = [level for level in acevo_args.LOG_LEVELS if level != "default"]

# name -> (first edit, second edit). Passwords carry quotes and markup on
# purpose: they are echoed back into value="..." attributes.
COMMON = {
    "display_name": ("First Name", "Bob's <second> name"),
    "log_max_mb": (500, 1000),
    "Server.ServerName": ("Server One", 'Server "Two" & co'),
    "Server.MaxPlayers": (20, 24),
    "Server.SelectedServerTypeValue": (LISTING + "UNRANKED", LISTING + "BOTH"),
    "Server.SelectedTuningTypeValue": ("TuningDenied", "TuningAllowed"),
    "Server.TcpPort": (9801, 9802),
    "Server.UdpPort": (9811, 9812),
    "Server.HttpPort": (9821, 9822),
    "Server.IsCycleEnabled": (False, True),
    "Server.AdminPassword": ("admin-one", 'ad"min <two>'),
    "Server.DriverPassword": ("driver-one", "driver's two"),
    "Server.SpectatorPassword": ("spectator-one", "späctator & two"),
    "Event.SelectedWeatherTypeValue": (WEATHER + "OVERCAST", WEATHER + "RAIN"),
    "Event.SelectedWeatherBehaviorValue": (BEHAVIOUR + "DYNAMIC", BEHAVIOUR + "STATIC"),
    "Event.SelectedInitialGripValue": ("InitialGrip_FAST", "InitialGrip_OPTIMUM"),
    "Debug.CrashDumps": (True, False),
    "Debug.WineDebug": ("errors", "exceptions"),
    "Debug.KeepAllMessages": (True, False),
    # The schedule is the manager's own, not the game's, so it is here too. Times
    # are typed already normalised and sorted, which is what comes back.
    "restart_enabled": (True, False),
    "restart_times": ("04:00", "05:30, 06:15"),
    "restart_zone": ("Europe/Amsterdam", "UTC"),
    "restart_warn_minutes": (10, 30),
    "restart_message": ("Back in a moment", "Back in {minutes} minutes"),
    **{f"restart_days.{day}": (True, False) for day in range(7)},
    # One level per log channel. Unsaved, gameplay and messages show Debug and every
    # other channel "default"; neighbouring channels get different levels each round.
    **{f"Debug.{acevo_args.log_level_key(channel)}": (
        LEVELS[i % len(LEVELS)], LEVELS[(i + 3) % len(LEVELS)])
       for i, channel in enumerate(acevo_args.LOG_CHANNELS)},
}


def session_values(round_: int) -> dict:
    values = {}
    for i, key in enumerate(SESSIONS):
        step = i * 2 + round_
        prefix = f"Sessions.{key}."
        values.update({
            prefix + "Length": 1000 + step,
            prefix + "Duration": 10 + step,
            prefix + "Hour": 1 + step,
            prefix + "Minute": 11 + step,
            prefix + "TimeMultiplier": 21 + step,
            prefix + "MaxWaitToBox": 31 + step,
            prefix + "OvertimeWaitingNextSession": 41 + step,
            # Round one flips each box from its default: ticked for all
            # sessions but the race.
            prefix + "forceTimeDuration": (key == "RaceSession") != bool(round_),
        })
    return values


def car_amounts(round_: int) -> dict:
    values = {}
    for i, car in enumerate(CARS):
        values[f"ballast.{car}"] = (10, 40)[round_] + i
        values[f"restrictor.{car}"] = round((0.11, 0.31)[round_] + i / 100, 2)
    return values


def ticks(cars: list[str], on: bool) -> dict:
    return {f"car:{car}": on for car in cars}


def control(page, name: str):
    """The input behind a field name. Car ticks all share name="cars", so they are
    addressed as car:<id>."""
    if name.startswith("car:"):
        return page.locator(f'input[name="cars"][value="{name[4:]}"]')
    return page.locator(f'#edit-form [name="{name}"]')


def read(page, name: str):
    locator = control(page, name)
    if locator.get_attribute("type") == "checkbox":
        return locator.is_checked()
    return locator.input_value()


def edit(signed_in, name: str, value) -> None:
    """Change one field, insisting that it really is a change."""
    page = signed_in.page
    locator = control(page, name)
    expect(locator).to_be_enabled()
    before = read(page, name)
    wanted = value if isinstance(value, bool) else str(value)
    assert before != wanted, f"{name} already holds {value!r}, so this is not an edit"
    if isinstance(value, bool):
        locator.set_checked(value)
    elif locator.evaluate("el => el.tagName") == "SELECT":
        locator.select_option(str(value))
        if name in (MODE, TRACK):
            signed_in.settled()  # the region below is being re-rendered
    else:
        locator.fill(str(value))


def save(signed_in) -> None:
    page = signed_in.page
    expect(page.get_by_test_id("dirty")).to_be_visible()
    with page.expect_response(lambda r: r.request.method == "POST"
                              and r.url.endswith("/edit")):
        page.get_by_test_id("save").click()
    signed_in.settled()
    expect(page.get_by_test_id("errors")).to_have_count(0)
    expect(page.get_by_test_id("dirty")).to_be_hidden()


def stored(services, instance, name: str):
    cfg = services.store.load_config(instance)
    if name == "display_name":
        return services.store.get(instance.id).name
    if name == "log_max_mb":
        return services.store.get(instance.id).log_max_mb
    if name.startswith("restart_"):
        schedule = services.store.get(instance.id).restart_schedule
        if name == "restart_enabled":
            return schedule.enabled
        if name == "restart_times":
            return ", ".join(schedule.times)
        if name == "restart_warn_minutes":
            return schedule.warn_minutes
        if name.startswith("restart_days."):
            return int(name.rpartition(".")[2]) in schedule.days
        return getattr(schedule, name.removeprefix("restart_"))
    if name in LOG_FIELDS:  # a level left at its default is not stored
        return acevo_args.log_levels(cfg)[LOG_FIELDS[name]]
    if name.startswith(("car:", "ballast.", "restrictor.")):
        kind, car_id = name.split(":" if name.startswith("car:") else ".", 1)
        car = next(c for c in cfg["Event"]["Cars"] if c["name"] == car_id)
        snake, pascal = {"car": ("is_selected", "IsSelected"),
                         "ballast": ("ballast", "Ballast"),
                         "restrictor": ("restrictor", "Restrictor")}[kind]
        assert car[pascal] == car[snake], f"{name}: the launcher's alias drifted"
        return car[snake]
    return get_path(cfg, name)


def apply_round(signed_in, services, instance, values: dict) -> None:
    # Mode and track first: they re-render the region the other fields live in.
    for name in sorted(values, key=lambda n: (n != MODE, n != TRACK)):
        edit(signed_in, name, values[name])
    save(signed_in)
    wrong = {name: (stored(services, instance, name), value)
             for name, value in values.items()
             if stored(services, instance, name) != value}
    assert not wrong, f"saved (got, expected): {wrong}"


def assert_page_shows(page, values: dict) -> None:
    wrong = {}
    for name, value in values.items():
        wanted = value if isinstance(value, bool) else str(value)
        if read(page, name) != wanted:
            wrong[name] = (read(page, name), wanted)
    assert not wrong, f"page shows (got, expected): {wrong}"


def assert_covers_the_form(page, names) -> None:
    on_page = set(page.eval_on_selector_all(
        "#edit-form [name]:not([type=hidden])",
        "els => els.map(e => e.name === 'cars' ? 'car:' + e.value : e.name)"))
    assert on_page == set(names), (
        f"not edited by this test: {sorted(on_page - set(names))}; "
        f"not on the page: {sorted(set(names) - on_page)}")


def open_edit(signed_in, instance):
    page = signed_in.goto(f"/instances/{instance.id}/edit")
    expect(page.get_by_test_id("car-count")).not_to_be_empty()  # Alpine is up
    return page


@pytest.fixture
def instance(new_instance):
    return new_instance("Fields")


def test_every_field_of_a_race_weekend(signed_in, services, instance) -> None:
    page = open_edit(signed_in, instance)
    edit(signed_in, MODE, WEEKEND)

    rounds = [
        {**{n: v[0] for n, v in COMMON.items()}, TRACK: COTA_RACE,
         **session_values(0), **car_amounts(0), **ticks(CARS[0::2], False)},
        {**{n: v[1] for n, v in COMMON.items()}, TRACK: BRANDS_RACE,
         **session_values(1), **car_amounts(1),
         **ticks(CARS[0::2], True), **ticks(CARS[1::2], False)},
    ]
    apply_round(signed_in, services, instance, rounds[0])
    expect(page.get_by_test_id("car-count")).to_have_text("3 of 6 selected")
    apply_round(signed_in, services, instance, rounds[1])
    # A third save, so the boxes left off in round two are changed twice as well.
    apply_round(signed_in, services, instance, ticks(CARS[1::2], True))
    expect(page.get_by_test_id("car-count")).to_have_text("6 of 6 selected")

    final = {**rounds[1], **ticks(CARS, True)}
    page.reload()
    assert_covers_the_form(page, [*final, MODE])
    assert_page_shows(page, {**final, MODE: WEEKEND})


def test_every_freeroam_field(signed_in, services, instance) -> None:
    page = open_edit(signed_in, instance)
    edit(signed_in, MODE, FREEROAM)

    rounds = [
        {TRACK: ISLAND, SPAWN: "Lighthouse",
         FREE + "Hour": 5, FREE + "Minute": 15, FREE + "TimeMultiplier": 3,
         FREE + "SelectedTrafficQuantityValue": "FreeRoamTrafficQuantity_High",
         FREE + "SelectedTrafficModeValue": "FreeRoamTrafficMode_Realistic",
         FREE + "EnableTrafficCollisions": False},
        {TRACK: EIFEL, SPAWN: "Adenau",
         FREE + "Hour": 18, FREE + "Minute": 45, FREE + "TimeMultiplier": 6,
         FREE + "SelectedTrafficQuantityValue": "FreeRoamTrafficQuantity_Low",
         FREE + "SelectedTrafficModeValue": "FreeRoamTrafficMode_Standard",
         FREE + "EnableTrafficCollisions": True},
    ]
    for values in rounds:
        apply_round(signed_in, services, instance, values)

    page.reload()
    everything = [*COMMON, MODE, *ticks(CARS, True), *car_amounts(0), *rounds[1]]
    assert_covers_the_form(page, everything)
    assert_page_shows(page, {**rounds[1], MODE: FREEROAM})


def test_changing_mode_keeps_the_other_modes_settings(signed_in, services,
                                                      instance) -> None:
    """The mode is changed many times; no round may disturb the settings of the
    sessions it does not show."""
    page = open_edit(signed_in, instance)
    edit(signed_in, MODE, WEEKEND)
    # Distinctive numbers in all four sessions, and the race set to Timed.
    sessions = {n: v for n, v in session_values(0).items()
                if not n.endswith("forceTimeDuration")}
    apply_round(signed_in, services, instance,
                {**sessions, TRACK: COTA_RACE,
                 "Sessions.RaceSession.forceTimeDuration": True})
    saved = services.store.load_config(instance)["Sessions"]

    for mode, shown in ((PRACTICE, "PracticeSession"), (FREEROAM, None),
                        (WEEKEND, None)):
        edit(signed_in, MODE, mode)
        save(signed_in)
        now = services.store.load_config(instance)["Sessions"]
        for key in SESSIONS:
            if key == shown:
                continue
            for field in ("Length", "Hour", "OvertimeWaitingNextSession",
                          "forceTimeDuration"):
                assert now[key][field] == saved[key][field], (mode, key, field)

    for key in SESSIONS:
        expect(control(page, f"Sessions.{key}.forceTimeDuration")).to_be_checked()


def test_switching_mode_before_saving_leaves_timed_alone(signed_in, instance) -> None:
    page = open_edit(signed_in, instance)
    for mode in (WEEKEND, PRACTICE, WEEKEND):
        edit(signed_in, MODE, mode)
    for key in SESSIONS:
        expect(control(page, f"Sessions.{key}.forceTimeDuration")).to_be_checked(
            checked=key != "RaceSession")
