"""The filter between an AC EVO server and its Docker log (shared/acevo_log_filter.py).

The lines are the shapes build 0.10.1 writes at messages Debug: a clock update per
client four times a second, car state per recipient, each player update once per
recipient as identical copies, and everyone already on sent to a driver who joins.
The real captures in fixtures/logs, and a busier made-up log, check that the
Players list reads the same from a filtered log as from a full one.
"""

from __future__ import annotations

import io
import select
import subprocess
import sys

import pytest

from acevo_log_filter import LogFilter, filter_log
from app.games.acevo_log import AcEvoRoster
from helpers import (
    AVA,
    CAR_A,
    CAR_B,
    CAR_C,
    FIXTURES,
    MID,
    SAM,
    car_line,
    join_line,
    launch_line,
)

CAR_D = "a4a4a4a4a4a4a4a4-b4b4b4b4b4b4b4b4"

SCRIPT = FIXTURES.parent.parent / "shared" / "acevo_log_filter.py"


def msg(level: str, text: str, stamp: str = "2026-12-12 10:00:05.000") -> bytes:
    return f"[{stamp}] [messages] [{level}] {text}\r\n".encode()


CLOCK = [msg("info", "clientTcp: submitted command ServerWorldTime"),
         msg("debug", 'clientTcp: submitted command payload {"time":90.25}')]
CAR_STATE = [msg("info", "tcpMessage: submitted command UpdateGameCarState"),
             msg("debug", 'tcpMessage: submitted command payload {"car_id":{"a":"1",'
                          '"b":"2"},"visual_setup":{"front_compound":0}}')]
COMMAND = msg("info", "clientTcp: submitted command PlatformNetPlayerUpdate")


def update(*cars: tuple[str, str, str], key: str = "added") -> bytes:
    return (car_line(*cars, key=key) + "\n").encode()


AVA_BMW = (CAR_A, AVA, "BMW M2 Coupe")
MID_GR86 = (CAR_B, MID, "Toyota GR86")


def server(text: str) -> bytes:
    return f"[2026-12-12 10:00:00.000] [server] [info] {text}\r\n".encode()


def leave(name: str, steam_id: str) -> bytes:
    return server("[C:1|G:0] [ServerVehicleSystem][a1-b1] Destroying Car(0) By "
                  f"ConnectionID ({name}\t{steam_id})")


@pytest.mark.parametrize("line", [
    *CLOCK, *CAR_STATE, COMMAND,
    msg("trace", "anything at all"),
    msg("debug", 'clientTcp: submitted command payload {"added":[],"updated":[],'
                 '"removed":[4]}'),       # a leave names no car: the server line does
])
def test_routine_messages_lines_are_dropped(line) -> None:
    assert not LogFilter().keeps(line)


@pytest.mark.parametrize("line", [
    update(AVA_BMW),
    msg("error", "ServerEngineChannel: doesn't implement message handler for message "
                 "WeatherNoiseData"),
    msg("warning", "something odd"),
    msg("critical", "something worse"),
    server("Car [a1-b1] #0 for driver Ava [1]"),
    b"[2026-12-12 10:00:00.000] [gameplay] [debug] [Leaderboard]: lines {\r\n",
    b"  car_id {\r\n",                       # a leaderboard's continuation lines
    b"\r\n",
    (launch_line() + "\n").encode(),
    b"wine: something without the log prefix\n",
    b"[garbled",
    # A player update it cannot read is kept, for the reader to make sense of.
    msg("debug", 'payload {"added":[{"net_id_string":"1","car_na'),
    msg("debug", 'payload {"added":[{"net_id_string":["1"],"car_name":"X",'
                 '"car_id":{"a":"1","b":"2"}}]}'),
])
def test_everything_else_is_kept(line) -> None:
    assert LogFilter().keeps(line)


def test_one_copy_of_each_player_update() -> None:
    log_filter = LogFilter()
    lines = [COMMAND, update(AVA_BMW), *CLOCK, COMMAND, update(AVA_BMW), COMMAND,
             update(AVA_BMW)]
    assert [line for line in lines if log_filter.keeps(line)] == [update(AVA_BMW)]


def test_an_update_that_changes_nothing_about_cars_is_dropped() -> None:
    log_filter = LogFilter()
    assert log_filter.keeps(update(AVA_BMW))
    assert not log_filter.keeps(update(AVA_BMW, key="updated"))  # e.g. an activity


def test_the_list_a_newcomer_is_sent_is_dropped_unless_it_is_news() -> None:
    log_filter = LogFilter()
    assert log_filter.keeps(update(AVA_BMW))
    assert log_filter.keeps(update(MID_GR86))
    assert not log_filter.keeps(update(AVA_BMW, MID_GR86))     # all known
    assert log_filter.keeps(update(AVA_BMW, (CAR_C, SAM, "Mazda RX-7")))


@pytest.mark.parametrize("between", [
    [leave("Ava Racer", AVA)],                               # a rejoin
    [server("Start Server Again")],                          # a new run
])
def test_a_driver_forgotten_by_the_players_list_is_news_again(between) -> None:
    log_filter = LogFilter()
    assert log_filter.keeps(update(AVA_BMW))
    assert all(log_filter.keeps(line) for line in between)
    assert log_filter.keeps(update(AVA_BMW))


def test_a_car_change_is_news() -> None:
    log_filter = LogFilter()
    assert log_filter.keeps(update(AVA_BMW))
    assert log_filter.keeps(update((CAR_B, AVA, "BMW M2 Coupe"), key="updated"))
    assert log_filter.keeps(update((CAR_B, AVA, "Toyota GR86"), key="updated"))


def test_another_drivers_leave_changes_nothing() -> None:
    log_filter = LogFilter()
    assert log_filter.keeps(update(AVA_BMW))
    assert log_filter.keeps(leave("mid night", MID))
    assert not log_filter.keeps(update(AVA_BMW))


def test_filter_log_copies_what_it_keeps() -> None:
    src = io.BytesIO(b"".join([*CLOCK, update(AVA_BMW), *CAR_STATE,
                               b"tail without newline"]))
    dst = io.BytesIO()
    filter_log(src, dst)
    assert dst.getvalue() == update(AVA_BMW) + b"tail without newline"


# -- the Players list reads the same from a filtered log -------------------------- #


def lines_of(name: str) -> list[bytes]:
    return [line + b"\n" for line in (FIXTURES / "logs" / name).read_bytes().split(b"\n")]


def busy_log() -> list[bytes]:
    """Three drivers at messages Debug, written the way the server writes them for
    every connected client: joins, the list each newcomer is sent, copies, a car
    change, a leave and a rejoin in the same car."""
    on: list[tuple[str, str, str]] = []
    lines = [(launch_line() + "\n").encode()]

    def broadcast(*cars, key="added"):
        for _ in on:
            lines.extend([COMMAND, update(*cars, key=key), *CLOCK, *CAR_STATE])

    def join(car, sid, name, model):
        lines.append((join_line(name, sid, car) + "\n").encode())
        if on:
            lines.extend([COMMAND, update(*on)])   # everyone already on
        on.append((car, sid, model))
        broadcast((car, sid, model))

    join(CAR_A, AVA, "Ava Racer", "BMW M2 Coupe")
    join(CAR_B, MID, "mid night", "Toyota GR86")
    join(CAR_C, SAM, "Sam Drift", "Mazda RX-7")
    on[1] = (CAR_D, MID, "Ford Mustang GT3")      # mid night changes car
    lines.append((join_line("mid night", MID, CAR_D) + "\n").encode())
    broadcast(on[1], key="updated")
    broadcast(on[0], key="updated")                # Ava's activity: no car news
    lines.append(leave("Ava Racer", AVA))
    del on[0]
    broadcast()                                    # an empty update after it
    join(CAR_A, AVA, "Ava Racer", "BMW M2 Coupe")  # back, in the same car
    return lines


@pytest.mark.parametrize("log", [
    "freeroam_cars.log", "freeroam_roster.log", "practice_laps.log",
    "practice_invalid_lap.log", "busy",
])
def test_the_players_list_is_the_same_either_way(log) -> None:
    lines = busy_log() if log == "busy" else lines_of(log)
    full, filtered, log_filter = AcEvoRoster(), AcEvoRoster(), LogFilter()
    for line in lines:
        text = line.decode("utf-8", "replace")
        full.feed(text)
        if log_filter.keeps(line):
            filtered.feed(text)
        assert filtered.drivers() == full.drivers()
        assert filtered.reports_cars() == full.reports_cars()
    if log == "busy":
        assert [(d.name, d.car) for d in full.drivers()] == [
            ("mid night", "Ford Mustang GT3"), ("Sam Drift", "Mazda RX-7"),
            ("Ava Racer", "BMW M2 Coupe")]
        # One player update per piece of car news: three joins, a car change, a
        # rejoin. Copies, newcomers' lists and the activity update are gone.
        log_filter = LogFilter()
        updates = [line for line in lines
                   if log_filter.keeps(line) and b'"net_id_string"' in line]
        assert len(updates) == 5


# -- as the entrypoint runs it ------------------------------------------------------ #


def test_the_script_passes_each_kept_line_on_at_once() -> None:
    # The log must stay live: a kept line goes out before the next one comes in.
    proc = subprocess.Popen([sys.executable, str(SCRIPT)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE)
    try:
        for line in [*CLOCK, update(AVA_BMW)]:
            proc.stdin.write(line)
        proc.stdin.flush()
        ready, _, _ = select.select([proc.stdout], [], [], 10)
        assert ready, "the kept line did not come out before end of input"
        assert proc.stdout.readline() == update(AVA_BMW)
        proc.stdin.write(b"[2026-12-12 10:00:09.000] [server] [info] bye\r\n")
        proc.stdin.close()
        assert proc.stdout.read() == b"[2026-12-12 10:00:09.000] [server] [info] bye\r\n"
        assert proc.wait(timeout=10) == 0
    finally:
        proc.kill()
