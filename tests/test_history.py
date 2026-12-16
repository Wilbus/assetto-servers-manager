"""Player-count history: how it is stored, rolled up and forgotten, and the
recorder that samples running servers whether or not a page is open."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from app.services import history as hist
from app.services.history import (
    DAY,
    HOUR,
    MINUTE,
    HistoryRecorder,
    PlayerHistory,
    bucket_label,
    window,
)
from helpers import free_port, wait_for

T0 = 1_800_000_000  # on an hour boundary


@pytest.fixture
def store(tmp_path):
    h = PlayerHistory(tmp_path / hist.FILENAME)
    yield h
    h.close()


def raw_rows(path) -> int:
    with sqlite3.connect(path) as db:
        return db.execute("SELECT count(*) FROM samples").fetchone()[0]


def test_each_step_is_its_peak_and_a_step_without_samples_is_a_gap(store) -> None:
    for offset, players in [(0, 1), (60, 3), (120, 2), (900, 4), (960, 0)]:
        store.record(T0 + offset, {"cota": players})
    # Five-minute steps: 3 is the first step's peak; the two steps after it have
    # no sample at all, so they are left out rather than reported as 0.
    assert store.series("cota", T0, T0 + 3600, 300) == [(T0, 3), (T0 + 900, 4)]


def test_a_window_is_half_open(store) -> None:
    store.record(T0, {"cota": 1})
    store.record(T0 + 300, {"cota": 2})
    assert store.series("cota", T0, T0 + 300, 300) == [(T0, 1)]


def test_servers_are_kept_apart(store) -> None:
    store.record(T0, {"cota": 5, "spa": 1})
    assert store.series("spa", T0, T0 + 60, 60) == [(T0, 1)]


def test_reopening_the_file_keeps_everything(tmp_path) -> None:
    """What a manager restart does."""
    path = tmp_path / hist.FILENAME
    first = PlayerHistory(path)
    first.record(T0, {"cota": 6})
    first.close()
    again = PlayerHistory(path)
    try:
        assert again.series("cota", T0, T0 + 60, 60) == [(T0, 6)]
        assert again.first_sample("cota") == T0
    finally:
        again.close()


def test_forget_removes_one_server_only(store) -> None:
    store.record(T0, {"cota": 5, "spa": 1})
    store.compact(T0 + 100 * DAY)  # some of it in each table
    store.record(T0 + 100 * DAY, {"cota": 2, "spa": 3})
    store.forget("cota")
    assert store.first_sample("cota") is None
    assert store.series("cota", T0, T0 + 101 * DAY, HOUR) == []
    assert store.series("spa", T0, T0 + 101 * DAY, HOUR) == [(T0, 1),
                                                             (T0 + 100 * DAY, 3)]


def test_a_sample_it_may_not_keep_is_dropped(store) -> None:
    """A sample racing a delete: the server's directory has already gone."""
    store.record(T0, {"cota": 5, "gone": 2}, keep=lambda instance_id: instance_id != "gone")
    assert store.first_sample("gone") is None
    assert store.first_sample("cota") == T0


def test_old_samples_become_hourly_peaks_kept_for_good(store) -> None:
    now = T0 + 200 * DAY
    old_hour = now - 100 * DAY - (now - 100 * DAY) % HOUR
    store.record(old_hour + 0, {"cota": 2})
    store.record(old_hour + 600, {"cota": 7})
    store.record(old_hour + 3000, {"cota": 1})
    store.record(old_hour + HOUR, {"cota": 3})
    recent = now - DAY
    store.record(recent, {"cota": 4})
    store.record(recent + 60, {"cota": 5})

    store.compact(now)
    assert raw_rows(store.path) == 2  # only the recent minutes stay raw
    # Each old hour is now one sample: its peak, at the hour's start.
    assert store.series("cota", old_hour, old_hour + 2 * HOUR, 5 * MINUTE) == [
        (old_hour, 7), (old_hour + HOUR, 3)]
    assert store.series("cota", recent, recent + 120, 60) == [(recent, 4), (recent + 60, 5)]
    # One query reads straight across the two tables.
    assert store.series("cota", old_hour, now, HOUR) == [
        (old_hour, 7), (old_hour + HOUR, 3), (recent, 5)]

    store.compact(now)
    store.compact(now + 10 * 365 * DAY)  # years on, still there as peaks
    assert store.series("cota", old_hour, old_hour + 2 * HOUR, HOUR) == [
        (old_hour, 7), (old_hour + HOUR, 3)]
    assert store.series("cota", recent, recent + 120, HOUR) == [(recent, 5)]


def test_a_late_sample_for_a_rolled_up_hour_never_lowers_its_peak(store) -> None:
    now = T0 + 200 * DAY
    old_hour = T0
    store.record(old_hour, {"cota": 7})
    store.compact(now)
    store.record(old_hour + 60, {"cota": 2})  # e.g. a clock set back
    store.compact(now)
    assert store.series("cota", old_hour, old_hour + HOUR, HOUR) == [(old_hour, 7)]
    store.record(old_hour + 120, {"cota": 9})
    store.compact(now)
    assert store.series("cota", old_hour, old_hour + HOUR, HOUR) == [(old_hour, 9)]


def test_an_unusable_file_is_a_history_error(tmp_path) -> None:
    (tmp_path / "a-directory").mkdir()
    broken = PlayerHistory(tmp_path / "a-directory")
    with pytest.raises(hist.HistoryError, match="a-directory"):
        broken.series("cota", T0, T0 + 60, 60)


# -- ranges ------------------------------------------------------------------- #


@pytest.mark.parametrize("key, span, bucket", [
    ("24h", DAY, 5 * MINUTE), ("7d", 7 * DAY, 30 * MINUTE),
    ("30d", 30 * DAY, 2 * HOUR), ("90d", 90 * DAY, 6 * HOUR),
])
def test_fixed_ranges(key, span, bucket) -> None:
    now = T0 + 1234
    w = window(key, now, None)
    assert (w.range, w.end, w.bucket) == (key, now, bucket)
    assert w.start % bucket == 0 and now - span - bucket < w.start <= now - span


def test_an_unknown_range_is_the_default() -> None:
    assert window("1y", T0, None).range == hist.DEFAULT_RANGE


@pytest.mark.parametrize("age, bucket", [
    (3 * HOUR, 5 * MINUTE), (20 * DAY, 2 * HOUR), (400 * DAY, 2 * DAY),
    (40 * 365 * DAY, 30 * DAY),
])
def test_all_runs_from_the_first_sample_in_at_most_360_steps(age, bucket) -> None:
    w = window("all", T0, T0 - age)
    assert w.bucket == bucket
    assert w.start <= T0 - age < w.start + bucket
    if bucket != hist.ALL_BUCKETS[-1]:
        assert (w.end - w.start) / w.bucket <= hist.MAX_BUCKETS + 1


def test_all_past_raw_days_never_splits_an_hour() -> None:
    w = window("all", T0, T0 - hist.RAW_DAYS * DAY - HOUR)
    assert w.bucket % HOUR == 0


def test_all_without_samples_is_a_day() -> None:
    w = window("all", T0, None)
    assert w.end - w.start >= DAY


@pytest.mark.parametrize("seconds, words", [
    (300, "5 minutes"), (1800, "30 minutes"), (HOUR, "hour"), (2 * HOUR, "2 hours"),
    (DAY, "day"), (7 * DAY, "7 days"),
])
def test_bucket_label(seconds, words) -> None:
    assert bucket_label(seconds) == words


# -- the recorder ------------------------------------------------------------- #


def test_records_every_running_server_that_answers(services, docker, game_server,
                                                  new_instance) -> None:
    answering = new_instance("COTA", http_port=game_server.port)
    silent = new_instance("Spa", port=9710, http_port=free_port())
    stopped = new_instance("Monza", port=9720)
    for instance in (answering, silent):
        docker.set_state(instance, "running")
    docker.set_state(stopped, "exited")
    game_server.clients = 3

    assert services.recorder.sample(now=T0) == {answering.id: 3}
    assert services.history.series(answering.id, T0, T0 + 60, 60) == [(T0, 3)]
    # Not answering and not running are gaps, not zeros.
    assert services.history.first_sample(silent.id) is None
    assert services.history.first_sample(stopped.id) is None


def test_records_nothing_while_docker_is_unreachable(services, docker, game_server,
                                                    new_instance) -> None:
    instance = new_instance(http_port=game_server.port)
    docker.set_state(instance, "running")
    docker.down = True
    assert services.recorder.sample(now=T0) == {}
    assert services.history.first_sample(instance.id) is None


def test_the_recorder_samples_on_its_own(services, docker, game_server,
                                         new_instance) -> None:
    instance = new_instance(http_port=game_server.port)
    docker.set_state(instance, "running")
    game_server.clients = 2
    recorder = HistoryRecorder(services.instances, services.history, interval=0.05)
    recorder.start()
    try:
        wait_for(lambda: services.history.first_sample(instance.id) is not None)
    finally:
        recorder.close()
    assert not [t for t in threading.enumerate() if t.name == "player-history"]
