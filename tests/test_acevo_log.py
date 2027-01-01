"""The AC EVO log parser behind the Players list.

Both fixtures are real server logs (build 0.10.1) with names, Steam IDs and car
ids replaced. They keep the server's own \\r\\n endings, the TAB inside the leave
line and the multi-line [Leaderboard] blocks.

* `freeroam_roster.log`: joins, leaves and a respawn across two server runs.
* `practice_laps.log`: a practice server at gameplay Debug. One driver joins,
  fails an out-lap ("Couldn't create lap from opensplits"), completes a clean
  lap, disconnects; the empty server then restarts its season.
* `practice_invalid_lap.log`: the same, but the completed lap was cut. It still
  gets a "New lap" line; only the [Leaderboard] block says it is invalid.
* `freeroam_cars.log`: a freeroam server at messages Debug, cut down to the lines
  around one driver joining in an MX-5, changing to an M2 and leaving.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.games.acevo_log import AcEvoRoster
from helpers import (
    AVA,
    CAR_A,
    CAR_B,
    FIXTURES,
    MID,
    SAM,
    car_line,
    join_line,
    lap_line,
    launch_line,
    leaderboard_lines,
)


def read_log(name: str) -> list[str]:
    return (FIXTURES / "logs" / name).read_text().split("\n")


def fixture_lines() -> list[str]:
    return read_log("freeroam_roster.log")


def feed_until(roster: AcEvoRoster, lines: list[str], stamp: str) -> None:
    """Feed every line logged before `stamp` (HH:MM:SS)."""
    for line in lines:
        if line.startswith("[2026-12-12 ") and line[12:20] >= stamp:
            break
        roster.feed(line)


def names(roster: AcEvoRoster) -> list[str]:
    return [d.name for d in roster.drivers()]


def at(hms: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-12 {hms}").replace(tzinfo=timezone.utc)


def test_join_then_leave() -> None:
    roster = AcEvoRoster()
    lines = fixture_lines()
    feed_until(roster, lines, "03:22:30")
    assert names(roster) == ["Ava Racer", "mid night"]
    feed_until(roster, lines, "03:23:00")  # "mid night" disconnects at 03:22:53
    assert names(roster) == ["Ava Racer"]


def test_names_with_spaces_and_ids() -> None:
    roster = AcEvoRoster()
    feed_until(roster, fixture_lines(), "03:22:30")
    mid = roster.drivers()[1]
    assert (mid.steam_id, mid.name) == (MID, "mid night")
    assert mid.joined == at("03:22:19.256")


def test_a_respawn_is_not_a_leave() -> None:
    # At 03:30:27 Ava's car is destroyed "By ID" and she gets a new one at once.
    roster = AcEvoRoster()
    feed_until(roster, fixture_lines(), "03:31:00")
    drivers = {d.steam_id: d for d in roster.drivers()}
    assert set(drivers) == {AVA, SAM}
    # Still connected since her first join, not since the respawn.
    assert drivers[AVA].joined == at("03:19:04.773")


def test_a_reconnect_restarts_the_connected_time() -> None:
    roster = AcEvoRoster()
    feed_until(roster, fixture_lines(), "03:38:30")  # left 03:35, back 03:37
    ava = next(d for d in roster.drivers() if d.steam_id == AVA)
    assert ava.joined == at("03:37:04.058")
    # Join order: Sam stayed, Ava came back after him.
    assert names(roster) == ["Sam Drift", "Ava Racer"]


def test_a_new_run_in_the_same_log_starts_over() -> None:
    # The fixture holds two runs; the server crashed and restarted at 03:39.
    roster = AcEvoRoster()
    for line in fixture_lines():
        roster.feed(line)
    drivers = roster.drivers()
    assert [(d.name, d.joined) for d in drivers] == [
        ("Ava Racer", at("03:40:24.926")), ("Sam Drift", at("03:41:36.226"))]


def test_noise_is_ignored() -> None:
    roster = AcEvoRoster()
    for line in ["", "[entrypoint] starting", "976995.579:0120:trace:seh:raise (22)",
                 "  car_id {", "[2026-12-12 03:00:00.000] [server] [info] Car [x] #0"]:
        roster.feed(line)
    assert roster.drivers() == []


# -- laps: a real practice capture ------------------------------------------------ #


def practice_lines() -> list[str]:
    return read_log("practice_laps.log")


def test_a_failed_out_lap_is_not_a_lap() -> None:
    roster = AcEvoRoster()
    feed_until(roster, practice_lines(), "08:46:30")  # out-lap failed at 08:46:20
    ava = roster.drivers()[0]
    assert (ava.name, ava.joined) == ("Ava Racer", at("08:43:36.247"))
    assert (ava.laps, ava.last_ms, ava.best_ms) == (0, None, None)


def test_a_clean_lap_is_counted() -> None:
    roster = AcEvoRoster()
    feed_until(roster, practice_lines(), "08:49:00")  # "02:27.654" at 08:48:48
    ava = roster.drivers()[0]
    assert (ava.laps, ava.last_ms, ava.last_valid, ava.best_ms) == (
        1, 147_654, True, 147_654)


def invalid_lap_lines() -> list[str]:
    return read_log("practice_invalid_lap.log")


def test_a_cut_lap_is_marked_and_is_not_best() -> None:
    roster = AcEvoRoster()
    feed_until(roster, invalid_lap_lines(), "09:00:40")  # "02:43.419" at 09:00:31
    ava = roster.drivers()[0]
    assert (ava.laps, ava.last_ms, ava.last_valid, ava.best_ms) == (
        1, 163_419, False, None)


def test_at_info_level_a_cut_lap_cannot_be_told_apart() -> None:
    # Without -log_debug=gameplay there are no [Leaderboard] blocks: the lap is
    # unjudged, and counts.
    info_only = [line for line in invalid_lap_lines()
                 if line.startswith("[") and "[debug]" not in line]
    roster = AcEvoRoster()
    feed_until(roster, info_only, "09:00:40")
    ava = roster.drivers()[0]
    assert (ava.laps, ava.last_ms, ava.last_valid, ava.best_ms) == (
        1, 163_419, None, 163_419)


def test_laps_outlive_the_disconnect_until_the_season_restarts() -> None:
    lines = practice_lines()
    rejoin = join_line("Ava Racer", AVA, CAR_A, stamp="2026-12-12 08:51:00.000")

    roster = AcEvoRoster()
    feed_until(roster, lines, "08:50:05")  # disconnected at 08:50:01
    assert roster.drivers() == []
    roster.feed(rejoin)
    assert roster.drivers()[0].best_ms == 147_654

    roster = AcEvoRoster()
    for line in lines:  # through "Restart Season" and the new session
        roster.feed(line)
    assert roster.drivers() == []
    roster.feed(rejoin)
    assert roster.drivers()[0].best_ms is None


# -- laps: edge cases, in the format the capture shows ------------------------------ #


def join(roster: AcEvoRoster, car: str, name: str, steam_id: str) -> None:
    roster.feed(join_line(name, steam_id, car))


def lap(roster: AcEvoRoster, car: str, lap_time: str) -> None:
    roster.feed(lap_line(car, lap_time))


def test_laps_count_last_and_best() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    for lap_time in ("2:01.500", "1:58.250", "1:59.000"):
        lap(roster, CAR_A, lap_time)
    ava = roster.drivers()[0]
    assert (ava.laps, ava.last_ms, ava.best_ms) == (3, 119_000, 118_250)


def test_lap_car_ids_match_with_or_without_the_hyphen() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_A.replace("-", "").upper(), "1:58.250")
    assert roster.drivers()[0].laps == 1


def test_laps_follow_the_driver_across_a_new_car() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_A, "1:58.250")
    join(roster, CAR_B, "Ava Racer", AVA)  # respawn into another car
    lap(roster, CAR_B, "1:57.000")
    ava = roster.drivers()[0]
    assert (ava.laps, ava.best_ms) == (2, 117_000)


def test_laps_survive_a_reconnect_but_not_a_new_session() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_A, "1:58.250")
    roster.feed("[2026-12-12 10:06:00.000] [server] [info] [C:1|G:0] "
                f"[ServerVehicleSystem][{CAR_A}] Destroying Car(0) By ConnectionID "
                f"(Ava Racer\t{AVA})\r")
    assert roster.drivers() == []
    join(roster, CAR_A, "Ava Racer", AVA)
    assert roster.drivers()[0].best_ms == 118_250

    roster.feed("[2026-12-12 10:30:00.000] [gameplay] [info] TimeAttackRemote "
                "Practice created\r")
    ava = roster.drivers()[0]
    assert (ava.laps, ava.best_ms) == (0, None)


def feed_all(roster: AcEvoRoster, lines: list[str]) -> None:
    for line in lines:
        roster.feed(line)


def test_a_cut_lap_faster_than_the_best_does_not_replace_it() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_A, "02:27.654")
    feed_all(roster, leaderboard_lines((CAR_A, 147_654, 2)))
    lap(roster, CAR_A, "02:10.000")  # a big cut
    feed_all(roster, leaderboard_lines((CAR_A, 130_000, 1)))
    feed_all(roster, leaderboard_lines((CAR_A, 130_000, 1)))  # repeated every split
    ava = roster.drivers()[0]
    assert (ava.laps, ava.last_ms, ava.last_valid, ava.best_ms) == (
        2, 130_000, False, 147_654)


def test_one_block_judges_every_car() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    join(roster, CAR_B, "Sam Drift", SAM)
    lap(roster, CAR_A, "02:27.654")
    lap(roster, CAR_B, "02:20.000")
    feed_all(roster, leaderboard_lines((CAR_A, 147_654, 2), (CAR_B, 140_000, 1)))
    got = {d.name: (d.last_valid, d.best_ms) for d in roster.drivers()}
    assert got == {"Ava Racer": (True, 147_654), "Sam Drift": (False, None)}


def test_a_block_cut_short_by_the_next_line_still_counts() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_A, "02:10.000")
    block = leaderboard_lines((CAR_A, 130_000, 1))[:-1]  # no closing blank line
    feed_all(roster, [*block, "[2026-12-12 10:05:01.000] [server] [info] tick\r"])
    assert roster.drivers()[0].last_valid is False


@pytest.mark.parametrize("line", [
    "[manager] Scheduled restart in 5 minutes.",
    '[proxy] 192.0.2.1 "GET /car_state { last_lap { flags: 2 } } HTTP/1.1" 404',
])
def test_a_line_that_is_not_the_servers_is_not_part_of_a_block(line: str) -> None:
    """A scheduled restart's warning and the HTTP proxy's lines are written into the
    same log, and can land in the middle of a leaderboard block."""
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_A, "02:10.000")
    block = leaderboard_lines((CAR_A, 130_000, 1))
    feed_all(roster, [*block[:-1], line, block[-1]])
    assert roster.drivers()[0].last_valid is False


def test_an_unknown_flags_value_leaves_the_lap_unjudged() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_A, "02:10.000")
    feed_all(roster, leaderboard_lines((CAR_A, 130_000, 6)))
    ava = roster.drivers()[0]
    assert (ava.last_valid, ava.best_ms) == (None, 130_000)


def test_a_verdict_for_an_older_lap_is_ignored() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_A, "02:27.654")
    lap(roster, CAR_A, "02:30.000")  # its verdict has not arrived yet
    feed_all(roster, leaderboard_lines((CAR_A, 147_654, 1)))
    ava = roster.drivers()[0]
    assert (ava.last_valid, ava.best_ms) == (None, 147_654)


def test_a_lap_for_an_unknown_car_is_ignored() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_B, "1:58.250")
    assert roster.drivers()[0].laps == 0


@pytest.mark.parametrize("text, ms", [
    ("02:27.654", 147_654),  # as the server writes it
    ("1:58.250", 118_250),
    ("0:59.5", 59_500),
    ("12:03.007", 723_007),
    ("1:02:03.456", 3_723_456),
])
def test_lap_time_parsing(text: str, ms: int) -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    lap(roster, CAR_A, text)
    assert roster.drivers()[0].best_ms == ms


# -- cars -------------------------------------------------------------------------- #


def cars(roster: AcEvoRoster) -> list[str | None]:
    return [d.car for d in roster.drivers()]


@pytest.mark.parametrize("until, expected", [
    ("18:08:21", [None]),                 # joined, car not named yet
    ("18:12:26", ["Mazda MX-5 ND Cup"]),
    ("18:12:29", [None]),                 # new car: never shown as the old one
    ("18:14:51", ["BMW M2 Coupe"]),
    ("18:15:00", []),                     # left
])
def test_the_captured_car_change(until, expected) -> None:
    roster = AcEvoRoster()
    feed_until(roster, read_log("freeroam_cars.log"), until)
    assert cars(roster) == expected


def test_a_car_named_before_the_join_line_still_counts() -> None:
    roster = AcEvoRoster()
    roster.feed(car_line((CAR_A, AVA, "BMW M2 Coupe")))
    join(roster, CAR_A, "Ava Racer", AVA)
    assert cars(roster) == ["BMW M2 Coupe"]


def test_each_driver_gets_their_own_car() -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    join(roster, CAR_B, "mid night", MID)
    roster.feed(car_line((CAR_B, MID, "Toyota GR86"), (CAR_A, AVA, "BMW M2 Coupe"),
                         key="updated"))
    assert cars(roster) == ["BMW M2 Coupe", "Toyota GR86"]


def test_a_new_server_run_forgets_cars() -> None:
    roster = AcEvoRoster()
    roster.feed(car_line((CAR_A, AVA, "BMW M2 Coupe")))
    roster.feed("[2026-12-12 11:00:00.000] [server] [info] Start Server Again\r")
    join(roster, CAR_A, "Ava Racer", AVA)
    assert cars(roster) == [None]


@pytest.mark.parametrize("payload", [
    '{"added":[{"net_id_string":"1","car_na',          # cut short
    '["net_id_string"]',
    '{"added":5,"net_id_string":"1"}',
    '{"added":[5,"x",{"net_id_string":"1"}]}',
    '{"added":[{"net_id_string":"1","car_name":"X","car_id":{"a":"x","b":"1"}}]}',
    '{"added":[{"net_id_string":"","car_name":"X","car_id":{"a":"1","b":"1"}}]}',
    'no json "net_id_string"',
])
def test_a_malformed_car_payload_is_ignored(payload) -> None:
    roster = AcEvoRoster()
    join(roster, CAR_A, "Ava Racer", AVA)
    roster.feed("[2026-12-12 10:00:05.000] [messages] [debug] clientTcp: submitted "
                f"command payload {payload}\r")
    assert cars(roster) == [None]


def test_cars_are_forgotten_with_their_driver() -> None:
    roster = AcEvoRoster()
    for n in range(50):  # car changes replace the name rather than add one
        car = f"{n:016x}-{n:016x}"
        join(roster, car, "Ava Racer", AVA)
        roster.feed(car_line((car, AVA, f"Car {n}"), key="updated"))
    assert cars(roster) == ["Car 49"] and len(roster._models) == 1
    roster.feed("[2026-12-12 10:30:00.000] [server] [info] [C:1|G:0] "
                "[ServerVehicleSystem][x] Destroying Car(0) By ConnectionID "
                f"(Ava Racer\t{AVA})\r")
    assert roster.drivers() == [] and roster._models == {}


def test_car_ids_match_however_their_hex_is_padded() -> None:
    # Joined as hex in the log, as decimal halves in the payload and leaderboard.
    short = "1a1a1a1a1a1a1a1-b1b1b1b1b1b1b1b1"  # 15 digits: no leading zero
    roster = AcEvoRoster()
    join(roster, short, "Ava Racer", AVA)
    roster.feed(car_line(("01a1a1a1a1a1a1a1-b1b1b1b1b1b1b1b1", AVA, "BMW M2 Coupe")))
    lap(roster, short, "2:43.419")
    for line in leaderboard_lines(("01a1a1a1a1a1a1a1-b1b1b1b1b1b1b1b1", 163_419, 1)):
        roster.feed(line)
    ava = roster.drivers()[0]
    assert (ava.car, ava.last_valid) == ("BMW M2 Coupe", False)


@pytest.mark.parametrize("args, reports", [
    ("-log_debug=gameplay,messages", True),
    ("-log_trace=messages -log_debug=gameplay", True),
    ("-log_debug=gameplay", False),
    ("-log_debug=messages,gameplay -log_info=messages", False),  # last one wins
    ("-log_debug=gameplay -log_off=messages", False),
    ("", False),
])
def test_the_launch_flags_say_whether_cars_are_reported(args, reports) -> None:
    roster = AcEvoRoster()
    assert roster.reports_cars() is None
    roster.feed(launch_line(args) + "\n")
    roster.feed("[2026-12-12 10:00:00.000] [server] [info] Start Server Test\r")
    assert roster.reports_cars() is reports


def test_without_the_launch_line_a_debug_message_says_so() -> None:
    roster = AcEvoRoster()
    feed_until(roster, read_log("freeroam_cars.log"), "18:08:01")
    assert roster.reports_cars() is None  # nothing at messages Debug yet
    feed_until(roster, read_log("freeroam_cars.log"), "18:09:00")
    assert roster.reports_cars() is True


def test_a_debug_message_does_not_overrule_the_launch_line() -> None:
    roster = AcEvoRoster()
    roster.feed(launch_line("-log_debug=gameplay"))
    roster.feed(car_line((CAR_A, AVA, "BMW M2 Coupe")))
    assert roster.reports_cars() is False
