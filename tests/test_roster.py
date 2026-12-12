"""The roster watcher: one follower per running server, started from the run's
beginning, replaced when the run changes, dropped when the server stops."""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from app.services.roster import RosterWatcher
from fakes import FAKE_EPOCH
from helpers import AVA, SAM, join_line, wait_for


def names(watcher, instance) -> list[str] | None:
    drivers = watcher.snapshot(instance)
    return None if drivers is None else [d.name for d in drivers]


@pytest.fixture
def watcher(services, docker):
    w = RosterWatcher(services.store, docker, interval=0.05)
    yield w
    w.close()


@pytest.fixture
def running(services, docker, new_instance):
    instance = new_instance()
    docker.logs[instance.id] = [join_line("Ava Racer", AVA)]
    docker.start(instance, services.store.load_config(instance))
    return instance


def roster_followers(docker, instance):
    return [f for iid, since, f in docker.followers
            if iid == instance.id and since is not None]


def test_a_running_server_is_followed_from_its_start(watcher, docker, running):
    watcher.sync()
    assert wait_for(lambda: names(watcher, running)) == ["Ava Racer"]
    [(_, since, _)] = [f for f in docker.followers if f[0] == running.id]
    assert since == FAKE_EPOCH + timedelta(seconds=1)  # the first run's start


def test_a_stopped_server_is_not_followed(watcher, docker, new_instance):
    instance = new_instance()
    watcher.sync()
    assert watcher.snapshot(instance) is None
    assert docker.followers == []


def test_a_stop_drops_the_roster(watcher, docker, running):
    watcher.sync()
    wait_for(lambda: names(watcher, running))
    docker.stop(running)
    watcher.sync()
    assert watcher.snapshot(running) is None
    assert roster_followers(docker, running)[0].closed.is_set()


def test_a_restart_starts_the_roster_over(watcher, services, docker, running):
    watcher.sync()
    wait_for(lambda: names(watcher, running))

    # The restart ends the old log stream, as the container stops.
    docker.logs[running.id] = [join_line("Sam Drift", SAM)]
    docker.restart(running, services.store.load_config(running))
    # Until the watcher catches up, it says it does not know rather than show
    # the last run's players.
    wait_for(lambda: watcher.snapshot(running) is None)

    watcher.sync()
    assert wait_for(lambda: names(watcher, running)) == ["Sam Drift"]
    second = [since for iid, since, _ in docker.followers if iid == running.id][-1]
    assert second == FAKE_EPOCH + timedelta(seconds=2)


def test_a_broken_stream_is_followed_again(watcher, docker, running):
    watcher.sync()
    wait_for(lambda: names(watcher, running))
    roster_followers(docker, running)[0].close()  # the stream broke; still running
    wait_for(lambda: watcher.snapshot(running) is None)
    watcher.sync()
    assert wait_for(lambda: names(watcher, running)) == ["Ava Racer"]
    assert len(roster_followers(docker, running)) == 2


def test_an_unreachable_daemon_keeps_what_is_known(watcher, docker, running):
    watcher.sync()
    wait_for(lambda: names(watcher, running))
    docker.down = True
    watcher.sync()
    assert names(watcher, running) == ["Ava Racer"]


def test_the_supervisor_follows_without_being_asked(watcher, running):
    watcher.start()
    assert wait_for(lambda: names(watcher, running)) == ["Ava Racer"]


def test_close_ends_every_thread(watcher, docker, running):
    watcher.start()
    wait_for(lambda: names(watcher, running))
    watcher.close()
    assert all(f.closed.is_set() for f in roster_followers(docker, running))
    assert not [t for t in threading.enumerate() if t.name.startswith("roster-")]
