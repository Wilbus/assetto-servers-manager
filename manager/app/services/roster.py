"""Who is on each running server, kept current by following its log.

A server's log is the only place its players are named, and Docker rotates that
log away once it reaches the server's size limit. Reading it only when someone
asks would miss every join or leave rotated out in between, so each running server
has a thread following its log as it is written. Rotation can then only cost
events while the manager itself is down.

Nothing is stored. A follower starts from the beginning of the server's current
run (its container's StartedAt), so a manager restart rebuilds every roster by
replaying, and a server restart starts its roster over.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime

from ..docker_ctl import DockerController, DockerError
from ..games import Driver, Roster
from ..instances import Instance, InstanceStore

log = logging.getLogger(__name__)

# How often the supervisor looks for servers that started or stopped.
SYNC_INTERVAL = 5.0


class _Watch:
    """One run of one server: a follower thread feeding one roster, from the
    moment the run started."""

    def __init__(self, instance: Instance, since: datetime,
                 docker: DockerController, roster: Roster) -> None:
        self._roster = roster
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._follower = docker.follow(instance, since=since)
        self._thread = threading.Thread(target=self._pump, daemon=True,
                                        name=f"roster-{instance.id}")
        self._thread.start()

    def _pump(self) -> None:
        bad_line_logged = False
        try:
            for line in self._follower:
                with self._lock:
                    try:
                        self._roster.feed(line)
                    except Exception:  # noqa: BLE001 - skip the line, keep reading
                        # Not fatal: ending here would replay the whole run on
                        # the next sync, only to fail on the same line again.
                        if not bad_line_logged:
                            log.exception("%s could not read %r", self._thread.name,
                                          line)
                            bad_line_logged = True
        except Exception:  # noqa: BLE001 - the supervisor starts a new one
            log.exception("roster follower for %s failed", self._thread.name)
        finally:
            self._done.set()

    @property
    def alive(self) -> bool:
        """False once the log stream has ended: the container stopped, or the
        stream broke. Either way this roster may be out of date."""
        return not self._done.is_set()

    def drivers(self) -> list[Driver] | None:
        if not self.alive:
            return None
        with self._lock:
            return self._roster.drivers()

    def reports_cars(self) -> bool | None:
        if not self.alive:
            return None
        with self._lock:
            return self._roster.reports_cars()

    def close(self) -> None:
        self._follower.close()
        self._thread.join(timeout=2.0)


class RosterWatcher:
    def __init__(self, store: InstanceStore, docker: DockerController,
                 interval: float = SYNC_INTERVAL) -> None:
        self.store = store
        self.docker = docker
        self.interval = interval
        self._watches: dict[str, _Watch] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="roster-supervisor")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        with self._lock:
            watches, self._watches = list(self._watches.values()), {}
        for watch in watches:
            watch.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sync()
            except Exception:  # noqa: BLE001 - one bad pass must not end watching
                log.exception("roster sync failed")
            self._stop.wait(self.interval)

    # -- work ------------------------------------------------------------------

    @staticmethod
    def supports(instance: Instance) -> bool:
        """Whether this game's server log can say who is on (see Roster)."""
        return hasattr(instance.adapter, "new_roster")

    def sync(self) -> None:
        """Follow every running server that can list players; stop following
        the rest. Called by the supervisor, and directly by tests."""
        try:
            statuses = self.docker.statuses()
        except DockerError:
            return  # keep what we have until the daemon answers again

        running: dict[str, Instance] = {}
        for instance in self.store.list():
            status = statuses.get(self.docker.container_name(instance))
            if status is not None and status.running and self.supports(instance):
                running[instance.id] = instance

        with self._lock:
            gone = [self._watches.pop(instance_id) for instance_id in
                    list(self._watches) if instance_id not in running]
        for watch in gone:
            watch.close()

        for instance_id, instance in running.items():
            with self._lock:
                current = self._watches.get(instance_id)
            if current is not None and current.alive:
                continue
            # New, restarted, or its stream broke: start from this run's start.
            # A restart always ends the old stream, so a live watch is never a
            # previous run's.
            try:
                status = self.docker.status(instance)
            except DockerError:
                continue
            if not status.running or status.started_at is None:
                continue  # stopped between the list call and now
            watch = _Watch(instance, status.started_at, self.docker,
                           instance.adapter.new_roster())
            with self._lock:
                self._watches[instance_id] = watch
            if current is not None:
                current.close()

    def snapshot(self, instance: Instance) -> list[Driver] | None:
        """The drivers on a server right now, or None when its log is not being
        followed (not running, just started, or not a game that can say)."""
        with self._lock:
            watch = self._watches.get(instance.id)
        return None if watch is None else watch.drivers()

    def reports_cars(self, instance: Instance) -> bool | None:
        """Whether a server's current run logs its drivers' cars, or None when
        that is not known (see snapshot, and Roster.reports_cars)."""
        with self._lock:
            watch = self._watches.get(instance.id)
        return None if watch is None else watch.reports_cars()
