"""Scheduled restarts: when each server restarts itself, and what it is told first.

A schedule is a set of wall-clock times read in *that server's* time zone, so the
manager keeps one clock and converts: every comparison here is between instants,
and a zone only decides how a typed "04:00" becomes one. Two servers set to the
same hour in different zones therefore restart an hour apart, and a server's
daylight saving shift needs nothing from anyone.

Nothing about a schedule is remembered. Whether a restart is due is worked out
from the container's own start time -- the same rule the rest of the manager
follows, that runtime state lives in Docker rather than here -- so a manager that
restarts, or crashes, cannot restart a server twice. The one exception is the
announcement, which Docker cannot report and so is deduplicated in memory: a
repeated line in a log is harmless, a repeated restart is not.

The game itself has no way to be told anything -- its HTTP port answers one path
with a player count and nothing else -- so the warning goes into the container's
log instead (see DockerController.announce). Drivers do not see it in game.
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..docker_ctl import DockerController
from ..games.acevo_log import MANAGER_PREFIX
from ..instances import DEFAULT_RESTART_MESSAGE, Instance, RestartSchedule
from ..util import zones

log = logging.getLogger(__name__)

# How long after its time a restart may still happen. Long enough to cover a
# manager that was busy or briefly unreachable, short enough that a manager down
# overnight skips the restart instead of doing it at breakfast.
GRACE = 120.0
TICK = 15.0


def zone_for(name: str, default: ZoneInfo) -> ZoneInfo:
    """A schedule's zone, or the manager's when it has none (or a bad one)."""
    return zones.fallback(name) if name else default


def _day(schedule: RestartSchedule, zone: ZoneInfo, day) -> list[datetime]:
    """That day's scheduled instants. Python counts Monday as 0, as `days` does.

    Each one is put back through UTC before it is kept: a time inside a
    daylight-saving gap has no local representation, and a datetime carrying one
    does not compare reliably against an ordinary instant.
    """
    if schedule.days and day.weekday() not in schedule.days:
        return []
    out = []
    for text in schedule.times:
        hour, minute = (int(part) for part in text.split(":"))
        out.append(datetime(day.year, day.month, day.day, hour, minute,
                            tzinfo=zone).astimezone(timezone.utc))
    return out


def _around(schedule: RestartSchedule, zone: ZoneInfo, now: datetime,
            span: range) -> list[datetime]:
    local = now.astimezone(zone)
    instants = []
    for offset in span:
        instants += _day(schedule, zone, (local + timedelta(days=offset)).date())
    return sorted(instants)


def last_instant(schedule: RestartSchedule, zone: ZoneInfo,
                 now: datetime) -> datetime | None:
    """The most recent scheduled instant at or before `now`, or None.

    Two days back is enough for any set of times: the newest one is either today's
    or yesterday's last. A day filter that skips today simply has nothing here.
    """
    past = [at for at in _around(schedule, zone, now, range(-1, 1)) if at <= now]
    return max(past, default=None)


def next_instant(schedule: RestartSchedule, zone: ZoneInfo,
                 now: datetime) -> datetime | None:
    """The next scheduled instant after `now`, or None.

    A week ahead, because a schedule ticked for one day a week has to be able to
    see the day it is ticked for.
    """
    ahead = [at for at in _around(schedule, zone, now, range(0, 8)) if at > now]
    return min(ahead, default=None)


def countdown(seconds: float) -> str:
    """How long until something, coarsely: "5 h 12 min", "12 min", "48 s"."""
    total = int(max(seconds, 0))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min"
    return f"{secs} s"


def announcement(schedule: RestartSchedule, minutes: int) -> str:
    """The line to write into the server's log, `{minutes}` filled in.

    `minutes` is what is actually left, not the lead the schedule asked for: a
    manager that starts inside the lead window would otherwise overstate it.
    """
    text = (schedule.message or DEFAULT_RESTART_MESSAGE).replace("{minutes}", str(minutes))
    return MANAGER_PREFIX + text


@dataclass(frozen=True)
class NextRestart:
    """When a server next restarts, as its card shows it."""

    at: datetime            # the instant, in UTC
    zone: str               # the zone its times are read in, resolved
    countdown: str          # as of the row's own clock

    @property
    def clock(self) -> str:
        """"04:00": the time as typed, in the zone it was typed in."""
        return self.at.astimezone(zones.fallback(self.zone)).strftime("%H:%M")

    @property
    def label(self) -> str:
        return f"{self.clock} {self.zone}"


def view(schedule: RestartSchedule, default: ZoneInfo,
         now: datetime) -> NextRestart | None:
    """What a card shows for one server's schedule, or None when it has none."""
    if not schedule.active:
        return None
    zone = zone_for(schedule.zone, default)
    if (at := next_instant(schedule, zone, now)) is None:
        return None
    return NextRestart(at=at, zone=zone.key,
                       countdown=countdown((at - now).total_seconds()))


def zone_hint(name: str, default: ZoneInfo, now: datetime) -> tuple[str, bool]:
    """What the edit form says about a typed zone, and whether to show it as a
    warning.

    Asked as the field is typed, so a misspelling is caught before it is saved
    rather than after a restart has fired at the wrong hour.
    """
    name = name.strip()
    if not name:
        return f"Empty means {default.key}, the manager's own zone.", False
    if not (zone := zones.load(name)):
        return f"{name!r} is not a time zone this manager knows.", True
    return zones.describe(zone, now), False


class RestartScheduler:
    """Restarts servers whose time has come, whether or not anyone has a page
    open, and writes their warning into the log first."""

    def __init__(self, instances, docker: DockerController,
                 interval: float = TICK) -> None:
        self.instances = instances
        self.docker = docker
        self.interval = interval
        self._default = instances.zone()
        self._announced: dict[str, datetime] = {}  # instance -> instant noted
        # instance -> the failure already said, by (instant, message)
        self._reported: dict[str, tuple[datetime | None, str]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._failing = False  # a failure is logged once, not every tick

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="restart-scheduler")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # -- what is due ----------------------------------------------------------

    def tick(self, now: datetime | None = None) -> list[str]:
        """Do whatever is due and return the ids restarted. Called by the loop,
        and directly by tests, which pass their own `now`."""
        now = now or datetime.now(timezone.utc)
        restarted: list[str] = []
        for instance in self.instances.store.list():
            schedule = instance.restart_schedule
            if not schedule.active:
                continue
            at = None  # the instant this is about, once one is known
            try:
                # Nothing that can fail happens outside this try, so one server's
                # trouble cannot end the pass for the others -- which is what the
                # except below is for. _window() cannot raise today: a stored
                # schedule's times and zone were checked when the file was read.
                due = self._window(schedule, now)
                if due is None:
                    continue
                action, at = due
                if action == "note" and self._announced.get(instance.id) == at:
                    continue  # already told; Docker cannot say so, so this remembers
                if not self._may_act(instance, at):
                    continue
                if action == "note":
                    left = max(1, math.ceil((at - now).total_seconds() / 60))
                    self.docker.announce(instance,
                                         announcement(schedule, left))
                    self._announced[instance.id] = at
                else:
                    log.info("scheduled restart of %s", instance.name)
                    self.instances.restart(instance)
                    restarted.append(instance.id)
                # It worked: the next failure of this server is worth saying again.
                self._reported.pop(instance.id, None)
            except Exception as exc:  # noqa: BLE001 - one server must not stop
                # The others: an unreachable daemon, a config that will no longer
                # start, a container that will not take the line.
                self._failed(instance, exc, at)
        return restarted

    def _window(self, schedule: RestartSchedule,
                now: datetime) -> tuple[str, datetime] | None:
        """("note"|"restart", the instant) when one is in play, or None.

        Two different instants are involved, because they fall on either side of
        `now`: the restart is the one that has just passed and is still inside the
        grace window, the warning is the one coming up whose lead time has begun.

        Nothing that can fail happens here, and that is the point: the instant has
        to be known before anything that can fail, or a failure would be logged
        without saying which restart it was about -- and an unreachable Docker,
        the commonest failure there is, would be said once and never again.
        """
        zone = zone_for(schedule.zone, self._default)
        lead = timedelta(minutes=schedule.warn_minutes)
        if (past := last_instant(schedule, zone, now)) is not None \
                and now <= past + timedelta(seconds=GRACE):
            return "restart", past
        if (upcoming := next_instant(schedule, zone, now)) is not None \
                and schedule.warn_minutes and now >= upcoming - lead:
            return "note", upcoming
        return None

    def _may_act(self, instance: Instance, at: datetime) -> bool:
        """Whether there is anything to do to this server about `at`.

        The schedule says nothing about starting one, so a server that is stopped
        is left stopped however many times its time comes; and one that started
        after `at` has already been restarted, by this or by someone using the
        button.
        """
        status = self.docker.status(instance)
        if not status.running:
            return False
        return status.started_at is None or status.started_at < at

    def _failed(self, instance: Instance, exc: Exception,
                at: datetime | None) -> None:
        """Log a failure once per scheduled restart, not once per tick.

        A warning that cannot be written is retried every tick for the whole lead
        window -- hours, with a long lead -- and a server that will not start is
        retried for the whole grace window, so saying it every time would bury
        the log. Each restart gets its one line, which is also what makes a
        server that fails every night say so every night rather than only the
        first time.
        """
        key = (at, str(exc))
        if self._reported.get(instance.id) != key:
            self._reported[instance.id] = key
            log.warning("could not carry out %s's scheduled restart: %s",
                        instance.name, exc)

    # -- the loop -------------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one bad pass must not end scheduling
                # tick() handles a server that fails on its own; this is for the
                # pass as a whole, which should not happen. Said once until it
                # works again, rather than every 15 seconds.
                if not self._failing:
                    log.exception("could not run the restart scheduler; retrying "
                                  "every %g s", self.interval)
                    self._failing = True
            else:
                if self._failing:
                    log.info("the restart scheduler is running again")
                    self._failing = False
