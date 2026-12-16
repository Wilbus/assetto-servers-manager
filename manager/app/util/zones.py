"""Time zones for scheduled restarts: IANA names, resolved and described.

A schedule stores wall-clock times ("04:00") and the name of the zone they are
read in, so the same number means a different moment on every server. The manager
itself never leaves UTC: a zone only ever decides how a typed time is turned into
an instant, and every comparison the scheduler makes is between instants.

`zoneinfo` needs the system's tzdata, which the manager image carries.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from functools import cache
from zoneinfo import ZoneInfo, available_timezones

log = logging.getLogger(__name__)

UTC = ZoneInfo("UTC")

# How far ahead to look for a zone's next offset change, a day at a time. A year
# covers every real zone; the hint only ever shows a date.
SCAN_DAYS = 366


@cache
def names() -> tuple[str, ...]:
    """Every zone name worth suggesting, for the edit form's list.

    Of the 599 names tzdata carries, the 46 without a "/" are legacy aliases
    (CET, EST5EDT, ...) or not zones at all (Factory, localtime). UTC is the one
    worth keeping, and first: it is what an empty field means.
    """
    return ("UTC",) + tuple(sorted(name for name in available_timezones()
                                   if "/" in name))


def load(name: str) -> ZoneInfo | None:
    """A zone by IANA name, or None when this install does not know it.

    Not cached: the names arrive from a text field, and ZoneInfo already keeps
    its own instances, so a cache here would only grow with what is typed.
    """
    try:
        return ZoneInfo(name)
    except (ValueError, OSError, KeyError):  # KeyError: ZoneInfoNotFoundError
        return None


def known(name: str) -> bool:
    """Whether `name` is a zone this install can resolve."""
    return bool(name) and load(name) is not None


@cache
def fallback(name: str) -> ZoneInfo:
    """`name`, or UTC when it is not a zone this install knows -- said once.

    Only for values that arrived from somewhere other than the form, which
    refuses an unknown zone: a hand-edited instance.json must not stop a server
    from being listed, nor a status poll spam the log about it.
    """
    if (zone := load(name)) is not None:
        return zone
    if name:
        log.warning("unknown time zone %r; using UTC", name)
    return UTC


def offset_label(zone: ZoneInfo, when: datetime) -> str:
    """"UTC+02:00", the way the field under a zone spells it."""
    delta = when.astimezone(zone).utcoffset() or timedelta()
    total = int(delta.total_seconds() // 60)
    sign = "+" if total >= 0 else "-"
    hours, minutes = divmod(abs(total), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def next_change(zone: ZoneInfo, when: datetime) -> datetime | None:
    """The next moment this zone's offset changes, or None within a year.

    Swept a day at a time and then pinned to the hour: a zone's rules are not ours
    to model, and the hint shows a date, not a minute. Stepping the clock hourly
    instead would mean thousands of conversions for a zone that never changes.

    The walk compares each day against the offset it has *now*, not the one it had
    at midnight: on the day of a switch those differ, and starting from midnight
    would report the change that already happened this morning.
    """
    local = when.astimezone(zone)
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    offset = local.utcoffset()
    for _ in range(SCAN_DAYS):
        tomorrow = day + timedelta(days=1)
        if tomorrow.utcoffset() != offset:
            return _hour_of(day, tomorrow)
        day, offset = tomorrow, tomorrow.utcoffset()
    return None


def _hour_of(start: datetime, end: datetime) -> datetime:
    """The first hour boundary in [start, end] at which the offset has changed."""
    probe = start
    while probe < end:
        following = probe + timedelta(hours=1)
        if following.utcoffset() != probe.utcoffset():
            return following
        probe = following
    return end


def describe(zone: ZoneInfo, when: datetime) -> str:
    """What the edit form says about a zone: its offset, and its next change."""
    text = offset_label(zone, when)
    if when.astimezone(zone).dst():
        text += ", daylight saving"
    if change := next_change(zone, when):
        text += f"; changes {change.astimezone(zone):%a %d %b %Y}"
    return text
