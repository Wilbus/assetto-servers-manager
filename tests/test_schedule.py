"""Scheduled restarts: when a server's time comes, what the manager does about
it, and the line it writes into the log first.

The clock is injected everywhere it matters, so nothing here waits for a real
minute, and no server is ever started: FakeDocker says what a container is doing.
The times and the daylight saving cases are the real 2026 ones for
Europe/Amsterdam, computed rather than assumed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.instances import (
    DEFAULT_RESTART_MESSAGE,
    RESTART_MESSAGE_MAX,
    RestartSchedule,
    one_line,
    parse_restart_schedule,
    parse_times,
    ticked_days,
)
from app.services.schedule import (
    GRACE,
    MANAGER_PREFIX,
    RestartScheduler,
    announcement,
    countdown,
    last_instant,
    next_instant,
    view,
    zone_for,
    zone_hint,
)
from app.util import zones
from fakes import FAKE_EPOCH

AMS = zones.load("Europe/Amsterdam")


def at(text: str) -> datetime:
    """An instant, written in UTC."""
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def schedule(**kwargs) -> RestartSchedule:
    return RestartSchedule(enabled=True, **kwargs)


# -- what may be typed -------------------------------------------------------- #

@pytest.mark.parametrize("raw, expected", [
    ("04:00", ["04:00"]),
    ("4:00", ["04:00"]),                      # a time people actually type
    ("16:30, 4:05", ["04:05", "16:30"]),      # and sorted, so the first is first
    ("04:00 04:00", ["04:00"]),               # and not repeated
    ("04:00;05:00", ["04:00", "05:00"]),
    (["04:00", "05:00"], ["04:00", "05:00"]),
    ("", []),
])
def test_times_are_normalised_deduped_and_sorted(raw, expected) -> None:
    assert parse_times(raw) == expected


@pytest.mark.parametrize("raw", ["24:00", "4:60", "0400", "now", "-1:00", "4::00"])
def test_a_time_that_is_not_a_time_is_refused(raw) -> None:
    with pytest.raises(ValueError, match="not a 24-hour HH:MM time"):
        parse_times(raw)


def test_a_message_is_one_line_and_not_too_long() -> None:
    assert one_line("  restart\nin\tfive minutes  ") == "restart in five minutes"
    assert "\n" not in one_line("a\nb\rc")
    assert len(one_line("x" * 500)) == RESTART_MESSAGE_MAX


def form(**overrides) -> dict[str, list[str]]:
    """An edit form's schedule section as `_multi` would hand it over: a field
    that was not submitted is absent, not empty."""
    fields = {"restart_times": ["04:00"], "restart_zone": ["Europe/Amsterdam"],
              "restart_warn_minutes": ["5"], "restart_message": ["Back in a moment"]}
    fields.update(overrides)
    return {name: value for name, value in fields.items() if value}


def test_a_form_becomes_a_schedule() -> None:
    parsed = parse_restart_schedule(form(restart_enabled=["on"],
                                         **{"restart_days.5": ["on"],
                                            "restart_days.1": ["on"]}))
    assert parsed == RestartSchedule(enabled=True, times=["04:00"], days=[1, 5],
                                     zone="Europe/Amsterdam", warn_minutes=5,
                                     message="Back in a moment")


@pytest.mark.parametrize("overrides, reason", [
    ({"restart_times": [], "restart_enabled": ["on"]},
     "at least one restart time"),
    ({"restart_times": ["25:00"]}, "not a 24-hour HH:MM time"),
    ({"restart_zone": ["Europe/Amsterdan"]}, "Unknown time zone"),
    ({"restart_warn_minutes": ["soon"]}, "whole number of minutes"),
    ({"restart_warn_minutes": ["9999"]}, "between 0 and"),
])
def test_a_form_that_cannot_be_used_says_why(overrides, reason) -> None:
    with pytest.raises(ValueError, match=reason):
        parse_restart_schedule(form(**overrides))


def test_a_day_name_that_is_not_a_day_is_ignored() -> None:
    """The form cannot produce these. Trusting them would raise on one and save a
    schedule that never fires on another."""
    assert ticked_days({"restart_days.x": ["on"], "restart_days.9": ["on"],
                        "restart_days.-1": ["on"], "restart_days.²": ["on"],
                        "restart_days.2": ["on"]}) == [2]
    assert ticked_days({"restart_days": ["on"]}) == []


def test_a_stored_schedule_survives_anything() -> None:
    """instance.json is edited by hand; a wrong field must not break the list."""
    for raw in (None, "nonsense", [], {"times": "rubbish"}, {"warn_minutes": "x"},
                {"days": [9, "two", 3]}, {"message": ""}):
        parsed = RestartSchedule.from_meta(raw)
        assert parsed.enabled is False or isinstance(parsed.enabled, bool)
    assert RestartSchedule.from_meta({"times": "04:00"}).times == ["04:00"]
    assert RestartSchedule.from_meta({"days": [3, "two", 9]}).days == [3]
    assert RestartSchedule.from_meta({"message": "a\nb"}).message == "a b"
    # True is 1, which would quietly become Tuesday.
    assert RestartSchedule.from_meta({"days": [True, 3]}).days == [3]
    assert RestartSchedule.from_meta({}).message == DEFAULT_RESTART_MESSAGE


# -- zones -------------------------------------------------------------------- #

def test_an_unknown_zone_is_not_a_zone() -> None:
    assert zones.known("Europe/Amsterdam")
    assert not zones.known("Europe/Amsterdan")
    assert not zones.known("")
    assert zones.fallback("Europe/Amsterdan") is zones.UTC


def test_a_zone_is_described_by_its_offset_and_next_change() -> None:
    winter = at("2026-01-15T12:00").astimezone(AMS)
    assert zones.describe(AMS, winter) == "UTC+01:00; changes Sun 29 Mar 2026"
    summer = at("2026-07-15T12:00").astimezone(AMS)
    assert zones.describe(AMS, summer) == ("UTC+02:00, daylight saving; "
                                           "changes Sun 25 Oct 2026")


@pytest.mark.parametrize("text, expected", [
    # Both ends of both 2026 switches, either side of the hour they happen.
    ("2026-03-29T00:30", "Sun 29 Mar 2026"),   # before the spring one
    ("2026-03-29T12:00", "Sun 25 Oct 2026"),   # after it: not still "today"
    ("2026-10-25T00:30", "Sun 25 Oct 2026"),   # before the autumn one
    ("2026-10-25T12:00", "Sun 28 Mar 2027"),   # after it
])
def test_a_change_that_already_happened_is_not_the_next_one(text, expected) -> None:
    """On the day of a switch, midnight still has the old offset. Walking from
    there reports the change that happened this morning as if it were coming."""
    when = at(text).astimezone(AMS)
    assert zones.describe(AMS, when).endswith(f"changes {expected}")


def test_a_zone_that_never_changes_says_nothing() -> None:
    assert zones.next_change(zones.UTC, at("2026-01-15T12:00")) is None
    assert zones.describe(zones.UTC, at("2026-01-15T12:00")) == "UTC+00:00"


@pytest.mark.parametrize("name, bad", [("", False), ("UTC", False),
                                       ("Europe/Amsterdan", True)])
def test_the_hint_says_what_a_typed_zone_means(name, bad) -> None:
    text, warned = zone_hint(name, zones.UTC, at("2026-01-15T12:00"))
    assert warned is bad
    if bad:
        assert "not a time zone" in text
    elif name:
        assert text.startswith("UTC")
    else:
        assert "UTC" in text


# -- when --------------------------------------------------------------------- #

def test_a_time_is_read_in_the_zone_it_was_typed_in() -> None:
    nightly = schedule(times=["04:00"], zone="Europe/Amsterdam")
    # 04:00 in Amsterdam is 03:00 UTC in winter and 02:00 UTC in summer.
    assert last_instant(nightly, AMS, at("2026-01-15T04:30")) == at("2026-01-15T03:00")
    assert last_instant(nightly, AMS, at("2026-07-15T04:30")) == at("2026-07-15T02:00")


def test_two_servers_at_the_same_hour_restart_an_hour_apart() -> None:
    here = schedule(times=["04:00"])                    # no zone: the manager's
    there = schedule(times=["04:00"], zone="Europe/Amsterdam")
    now = at("2026-01-15T00:00")
    london, amsterdam = next_instant(here, zones.UTC, now), \
        next_instant(there, AMS, now)
    assert london == at("2026-01-15T04:00")
    assert amsterdam == at("2026-01-15T03:00")
    assert london - amsterdam == timedelta(hours=1)


def test_after_midnight_yesterday_still_counts() -> None:
    nightly = schedule(times=["23:00"], zone="Europe/Amsterdam")
    # 00:30 on the 16th, local: the last restart was 23:00 on the 15th.
    assert last_instant(nightly, AMS, at("2026-01-15T23:30")) == at("2026-01-15T22:00")


def test_only_the_ticked_days_have_an_instant() -> None:
    # 15 January 2026 is a Thursday.
    thursday = schedule(times=["04:00"], days=[3])
    friday = schedule(times=["04:00"], days=[4])
    now = at("2026-01-15T04:30")
    assert last_instant(thursday, zones.UTC, now) == at("2026-01-15T04:00")
    assert next_instant(thursday, zones.UTC, now) == at("2026-01-22T04:00")
    assert last_instant(friday, zones.UTC, now) is None
    assert next_instant(friday, zones.UTC, now) == at("2026-01-16T04:00")


def test_a_time_in_the_spring_forward_gap_fires_an_hour_late() -> None:
    """29 March 2026: 02:30 does not exist in Amsterdam. It resolves to a real
    instant rather than being dropped, which lands it at 03:30 local."""
    gap = schedule(times=["02:30"], zone="Europe/Amsterdam")
    instant = last_instant(gap, AMS, at("2026-03-29T02:00"))
    assert instant == at("2026-03-29T01:30")
    assert instant.astimezone(AMS).strftime("%H:%M %Z") == "03:30 CEST"


def test_a_time_in_the_fall_back_hour_happens_on_the_first_of_the_two() -> None:
    """25 October 2026: 02:30 occurs twice. The first is taken, which is the
    earlier of the two rather than a crash or a skipped day."""
    twice = schedule(times=["02:30"], zone="Europe/Amsterdam")
    instant = last_instant(twice, AMS, at("2026-10-25T01:00"))
    assert instant == at("2026-10-25T00:30")
    assert instant.astimezone(AMS).strftime("%H:%M %Z") == "02:30 CEST"


@pytest.mark.parametrize("seconds, expected", [
    (0, "0 s"), (45, "45 s"), (300, "5 min"), (3600 + 12 * 60, "1 h 12 min"),
    (-5, "0 s"),
])
def test_a_countdown_reads_like_a_countdown(seconds, expected) -> None:
    assert countdown(seconds) == expected


def test_the_warning_fills_in_the_minutes_it_has_left() -> None:
    noted = schedule(message="Back in {minutes} minutes.", warn_minutes=10)
    assert announcement(noted, 10) == MANAGER_PREFIX + "Back in 10 minutes."
    assert announcement(schedule(), 5) == MANAGER_PREFIX + DEFAULT_RESTART_MESSAGE \
        .replace("{minutes}", "5")


def test_a_card_says_when_and_where() -> None:
    nightly = schedule(times=["04:00"], zone="Europe/Amsterdam")
    now = at("2026-01-15T00:00")
    shown = view(nightly, zones.UTC, now)
    assert shown.label == "04:00 Europe/Amsterdam"
    assert shown.countdown == "3 h 00 min"
    assert view(RestartSchedule(), zones.UTC, now) is None


# -- the scheduler ------------------------------------------------------------ #

@pytest.fixture
def scheduler(services) -> RestartScheduler:
    return RestartScheduler(services.instances, services.docker)


def plan(services, instance, **kwargs) -> RestartSchedule:
    """Put a schedule on disk, which is where the scheduler reads it from."""
    instance.restart_schedule = RestartSchedule(**kwargs)
    services.store.save_meta(instance)
    return instance.restart_schedule


def run(docker, instance, started_at: datetime | None = None):
    """FakeDocker says the container is running, from `started_at`."""
    container = docker.set_state(instance, "running")
    if started_at is not None:
        container.starts = int((started_at - FAKE_EPOCH).total_seconds())
    return container


NIGHTLY = dict(enabled=True, times=["04:00"], warn_minutes=5)


def test_a_server_is_restarted_when_its_time_comes(services, scheduler, docker,
                                                   new_instance) -> None:
    instance = new_instance()
    plan(services, instance, **NIGHTLY)
    run(docker, instance, started_at=at("2026-01-01T00:00"))

    assert scheduler.tick(at("2026-03-02T03:59")) == []      # not yet
    assert scheduler.tick(at("2026-03-02T04:00")) == [instance.id]
    assert ("restart", instance.id) in docker.calls


def test_a_server_that_is_stopped_is_left_stopped(services, scheduler, docker,
                                                  new_instance) -> None:
    instance = new_instance()
    plan(services, instance, **NIGHTLY)
    docker.set_state(instance, "exited")

    assert scheduler.tick(at("2026-03-02T04:00")) == []
    assert ("restart", instance.id) not in docker.calls


def test_a_server_already_restarted_since_is_not_restarted_again(
        services, scheduler, docker, new_instance) -> None:
    """What keeps a manager restart from restarting a server twice: the container
    knows when it started, so nothing has to be remembered here."""
    instance = new_instance()
    plan(services, instance, **NIGHTLY)
    at_time = at("2026-03-02T04:00")
    run(docker, instance, started_at=at_time + timedelta(seconds=1))

    assert scheduler.tick(at_time + timedelta(seconds=30)) == []


def test_a_restart_missed_by_more_than_the_grace_is_skipped(
        services, scheduler, docker, new_instance) -> None:
    instance = new_instance()
    plan(services, instance, **NIGHTLY)
    run(docker, instance, started_at=at("2026-01-01T00:00"))
    late = at("2026-03-02T04:00") + timedelta(seconds=GRACE + 1)

    assert scheduler.tick(late) == []


def test_a_restart_inside_the_grace_still_happens(services, scheduler, docker,
                                                  new_instance) -> None:
    instance = new_instance()
    plan(services, instance, **NIGHTLY)
    run(docker, instance, started_at=at("2026-01-01T00:00"))
    late = at("2026-03-02T04:00") + timedelta(seconds=GRACE - 1)

    assert scheduler.tick(late) == [instance.id]


def test_the_warning_goes_in_the_log_beforehand_and_only_once(
        services, scheduler, docker, new_instance) -> None:
    instance = new_instance()
    plan(services, instance, **NIGHTLY)
    run(docker, instance, started_at=at("2026-01-01T00:00"))

    # Two minutes before: the warning, saying two minutes because that is what is
    # left. Two ticks later: not twice.
    assert scheduler.tick(at("2026-03-02T03:58")) == []
    assert docker.announced == [(instance.id, "[manager] Scheduled restart in "
                                              "2 minutes.")]
    scheduler.tick(at("2026-03-02T03:59"))
    assert len(docker.announced) == 1

    # And the restart itself, an hour of ticks later.
    assert scheduler.tick(at("2026-03-02T04:00")) == [instance.id]
    assert len(docker.announced) == 1


def test_the_warning_says_what_is_left_not_what_was_asked_for(
        services, scheduler, docker, new_instance) -> None:
    """A manager that starts inside the lead window must not overstate it."""
    instance = new_instance()
    plan(services, instance, enabled=True, times=["04:00"], warn_minutes=30)
    run(docker, instance, started_at=at("2026-01-01T00:00"))

    # The window opened at 03:30; this is the first tick inside it.
    scheduler.tick(at("2026-03-02T03:31"))
    assert docker.announced == [(instance.id, "[manager] Scheduled restart in "
                                              "29 minutes.")]


def test_no_warning_when_the_lead_is_zero(services, scheduler, docker,
                                          new_instance) -> None:
    instance = new_instance()
    plan(services, instance, enabled=True, times=["04:00"], warn_minutes=0)
    run(docker, instance, started_at=at("2026-01-01T00:00"))

    scheduler.tick(at("2026-03-02T03:58"))
    assert docker.announced == []
    assert scheduler.tick(at("2026-03-02T04:00")) == [instance.id]


def test_no_warning_for_a_server_that_is_not_going_to_restart(
        services, scheduler, docker, new_instance) -> None:
    instance = new_instance()
    plan(services, instance, **NIGHTLY)
    docker.set_state(instance, "exited")

    scheduler.tick(at("2026-03-02T03:58"))
    assert docker.announced == []


@pytest.mark.parametrize("kwargs", [
    {},                                        # nothing saved
    dict(enabled=False, times=["04:00"]),       # switched off
    dict(enabled=True, times=[]),               # no times
    dict(enabled=True, times=["04:00"], days=[1]),   # and not a Monday
])
def test_nothing_is_due_when_there_is_nothing_scheduled(services, scheduler, docker,
                                                        new_instance, kwargs) -> None:
    instance = new_instance()
    plan(services, instance, **kwargs)
    run(docker, instance, started_at=at("2026-01-01T00:00"))

    # Every minute of a whole day, which is when any of these would fire.
    for minute in range(0, 24 * 60, 7):
        now = at("2026-03-02T00:00") + timedelta(minutes=minute)
        assert scheduler.tick(now) == []
    assert docker.calls == []


def test_a_server_whose_daemon_is_down_is_told_about_every_night(
        services, scheduler, docker, new_instance, caplog) -> None:
    """The instant has to be worked out before Docker is asked. Ask first and the
    failure carries no instant, so a daemon that is down -- the commonest failure
    there is -- is said once and never again, however many nights it stays down."""
    instance = new_instance()
    plan(services, instance, enabled=True, times=["04:00"], warn_minutes=0)
    run(docker, instance, started_at=at("2026-01-01T00:00"))
    docker.fail_every["status"] = "Cannot connect to the Docker daemon"

    with caplog.at_level("WARNING"):
        for day in ("01", "02"):           # down at restart time, both nights
            for second in range(0, 120, 15):   # and down through the whole window
                scheduler.tick(at(f"2026-03-{day}T04:00")
                               + timedelta(seconds=second))

    said = [r.getMessage() for r in caplog.records
            if "could not carry out" in r.getMessage()]
    assert len(said) == 2, said


def test_one_servers_daemon_trouble_does_not_stop_the_others(
        services, scheduler, docker, new_instance) -> None:
    first = new_instance("One", port=9700)
    second = new_instance("Two", port=9701)
    plan(services, first, **NIGHTLY)
    plan(services, second, **NIGHTLY)
    run(docker, first, started_at=at("2026-01-01T00:00"))
    run(docker, second, started_at=at("2026-01-01T00:00"))
    docker.fail_next["status"] = "Cannot reach the Docker daemon (fake)"

    assert scheduler.tick(at("2026-03-02T04:00")) == [second.id]


def test_a_warning_that_keeps_failing_is_said_once_per_restart(
        services, scheduler, docker, new_instance, caplog) -> None:
    """Two things at once. A long lead means many ticks inside the window, so a
    failure must not be said every tick; and a server that goes on failing must
    be said again when its restart comes round, not only the first time."""
    instance = new_instance()
    plan(services, instance, enabled=True, times=["04:00"], warn_minutes=60)
    run(docker, instance, started_at=at("2026-01-01T00:00"))
    docker.fail_every["announce"] = "the pipe is busy"

    with caplog.at_level("WARNING"):
        for day in ("01", "02"):  # two nights, each with its own window
            for minute in range(60):
                scheduler.tick(at(f"2026-03-{day}T03:00")
                               + timedelta(minutes=minute))

    said = [r.getMessage() for r in caplog.records
            if "could not carry out" in r.getMessage()]
    assert len(said) == 2, said
    assert all("the pipe is busy" in line for line in said)


def test_a_server_that_recovers_is_told_about_again_if_it_fails(
        services, scheduler, docker, new_instance, caplog) -> None:
    """The same restart failing, recovering, and failing again.

    The second failure is for the instant the first one was about, so it is the
    same key: only clearing it after the success makes it worth saying twice.
    """
    instance = new_instance()
    plan(services, instance, enabled=True, times=["04:00"], warn_minutes=5)
    run(docker, instance, started_at=at("2026-01-01T00:00"))
    before = at("2026-03-02T03:58")

    docker.fail_every["status"] = "Cannot reach the Docker daemon (fake)"
    with caplog.at_level("WARNING"):
        scheduler.tick(before)                    # the warning cannot be checked
        docker.fail_every.clear()
        scheduler.tick(before)                    # and then it can
        docker.fail_every["status"] = "Cannot reach the Docker daemon (fake)"
        scheduler.tick(at("2026-03-02T04:00"))    # the restart cannot be checked

    said = [r.getMessage() for r in caplog.records
            if "could not carry out" in r.getMessage()]
    assert len(said) == 2, said


def test_a_schedule_is_read_back_from_its_directory(services, new_instance) -> None:
    """What a manager restart sees: the file, not this process."""
    instance = new_instance()
    plan(services, instance, **NIGHTLY, zone="Europe/Amsterdam", days=[2, 4])

    stored = services.store.get(instance.id)
    assert stored.restart_schedule == RestartSchedule(
        enabled=True, times=["04:00"], days=[2, 4], zone="Europe/Amsterdam",
        warn_minutes=5, message=DEFAULT_RESTART_MESSAGE)


def test_zone_for_falls_back_rather_than_failing() -> None:
    assert zone_for("", zones.UTC) is zones.UTC
    assert zone_for("Europe/Amsterdan", zones.UTC) is zones.UTC
    assert zone_for("Europe/Amsterdam", zones.UTC) is AMS
