"""Player counts over time: one sample a minute from every running server.

The one thing the manager records rather than asks for. Docker and the servers
only know how many players are on right now, so the history lives in a small
SQLite file under the data directory. Not in an instance's own directory: that is
mounted read-write into its server's container, and the game has no business
rewriting the manager's records.

Two tables, the same shape:

* `samples` -- every minute, for the last RAW_DAYS;
* `hourly`  -- each hour's peak, for anything older, kept for good.

A server that is stopped or does not answer is not sampled at all, so a stretch
with no rows is a gap in the graph, never a run of zeros. Rows go when their server
is deleted (InstanceService.delete) and nowhere else.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .instances import InstanceService

log = logging.getLogger(__name__)

FILENAME = "player_history.sqlite3"

MINUTE, HOUR, DAY = 60, 3600, 86400

# How often each running server is asked, and how often old samples are rolled up.
SAMPLE_INTERVAL = 60.0
COMPACT_INTERVAL = float(HOUR)
# Minute detail is kept this long; after that, only each hour's peak.
RAW_DAYS = 90

SCHEMA_VERSION = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    instance TEXT NOT NULL,
    at INTEGER NOT NULL,          -- unix seconds
    players INTEGER NOT NULL,
    PRIMARY KEY (instance, at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hourly (
    instance TEXT NOT NULL,
    at INTEGER NOT NULL,          -- the hour's start, unix seconds
    players INTEGER NOT NULL,     -- the most connected during it
    PRIMARY KEY (instance, at)
) WITHOUT ROWID;
"""


class HistoryError(Exception):
    """The history file could not be read or written; safe to show."""


# -- ranges ------------------------------------------------------------------- #

# key -> (button label, span in seconds or None for everything, bucket seconds).
# A bucket is one step of the graph: the most players seen in it. None of the
# sub-hour buckets ever reach back past RAW_DAYS, where only hourly peaks remain.
RANGES: dict[str, tuple[str, int | None, int]] = {
    "24h": ("24h", DAY, 5 * MINUTE),
    "7d": ("7d", 7 * DAY, 30 * MINUTE),
    "30d": ("30d", 30 * DAY, 2 * HOUR),
    "90d": ("90d", 90 * DAY, 6 * HOUR),
    "all": ("All", None, 0),
}
DEFAULT_RANGE = "24h"

# "All" picks the first of these that keeps the graph to MAX_BUCKETS steps. Past
# RAW_DAYS that is at least 6 hours, so whole hourly peaks always fit a bucket.
ALL_BUCKETS = (5 * MINUTE, 30 * MINUTE, HOUR, 2 * HOUR, 6 * HOUR, 12 * HOUR, DAY,
               2 * DAY, 7 * DAY, 14 * DAY, 30 * DAY)
MAX_BUCKETS = 360


@dataclass(frozen=True)
class Window:
    """What one range covers: [start, end) in steps of `bucket` seconds."""

    range: str
    start: int
    end: int
    bucket: int


def window(range_key: str, now: float, first_sample: int | None) -> Window:
    """The window a range shows at `now`. An unknown key is the default range;
    "all" starts at the server's first sample (or is a day long without one)."""
    if range_key not in RANGES:
        range_key = DEFAULT_RANGE
    end = int(now)
    _label, span, bucket = RANGES[range_key]
    if span is not None:
        start = end - span
    else:
        start = first_sample if first_sample is not None else end - DAY
        bucket = next((size for size in ALL_BUCKETS
                       if (end - start) / size <= MAX_BUCKETS), ALL_BUCKETS[-1])
    return Window(range_key, start - start % bucket, end, bucket)


def bucket_label(seconds: int) -> str:
    """'5 minutes', '2 hours', 'day': how long one step of the graph is."""
    for unit, name in ((DAY, "day"), (HOUR, "hour"), (MINUTE, "minute")):
        if seconds % unit == 0:
            count = seconds // unit
            return name if count == 1 else f"{count} {name}s"
    return f"{seconds} seconds"


# -- storage ------------------------------------------------------------------ #


class PlayerHistory:
    """The history file. Thread-safe: one connection behind one lock, since the
    recorder writes once a minute and a graph is one small query."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = None

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """The connection, inside one transaction, with the lock held. Opened on
        first use, so a broken file fails a graph rather than the manager's start."""
        with self._lock:
            try:
                db = self._open()
                with db:  # commits, or rolls back on an exception
                    yield db
            except sqlite3.Error as exc:
                raise HistoryError(f"Cannot use {self.path.name}: {exc}") from exc

    def _open(self) -> sqlite3.Connection:
        if self._db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, check_same_thread=False)
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
                db.executescript(_SCHEMA)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            except sqlite3.Error:
                db.close()
                raise
            self._db = db
        return self._db

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    # -- writing ---------------------------------------------------------------

    def record(self, at: int, counts: Mapping[str, int],
               keep: Callable[[str], bool] = lambda _id: True) -> None:
        """One sample per server, all taken at `at`.

        `keep` is asked under the same lock forget() takes, so a sample racing a
        delete cannot outlive it: delete removes the server's directory, then
        forgets. A sample checked before that is forgotten with the rest; one
        checked after finds the directory gone.
        """
        with self._transaction() as db:
            db.executemany(
                "INSERT OR REPLACE INTO samples (instance, at, players) VALUES (?, ?, ?)",
                [(instance_id, int(at), int(players))
                 for instance_id, players in counts.items() if keep(instance_id)])

    def forget(self, instance_id: str) -> None:
        """Remove everything recorded for one server."""
        with self._transaction() as db:
            db.execute("DELETE FROM samples WHERE instance = ?", (instance_id,))
            db.execute("DELETE FROM hourly WHERE instance = ?", (instance_id,))

    def compact(self, now: float) -> None:
        """Roll samples older than RAW_DAYS into hourly peaks.

        The cutoff is on an hour boundary, so no hour is ever split between the
        tables. It only touches rows past the cutoff, which makes it cheap to run
        every hour and lets it catch up after any downtime.
        """
        cutoff = int(now) - RAW_DAYS * DAY
        cutoff -= cutoff % HOUR
        with self._transaction() as db:
            # Merged with any peak already there (a clock set back can bring an
            # hour round twice), never replacing it.
            db.execute(
                "INSERT INTO hourly (instance, at, players) "
                "SELECT instance, at / 3600 * 3600, MAX(players) FROM samples "
                "WHERE at < ? GROUP BY instance, at / 3600 "
                "ON CONFLICT (instance, at) DO UPDATE "
                "SET players = max(players, excluded.players)", (cutoff,))
            db.execute("DELETE FROM samples WHERE at < ?", (cutoff,))

    # -- reading ---------------------------------------------------------------

    def series(self, instance_id: str, start: int, end: int,
               bucket: int) -> list[tuple[int, int]]:
        """(bucket start, peak) for each bucket in [start, end) that has any
        sample, in order. A bucket with none is left out: that is a gap."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT at / :bucket * :bucket AS t, MAX(players) FROM ("
                "  SELECT at, players FROM samples"
                "  WHERE instance = :instance AND at >= :start AND at < :end"
                "  UNION ALL"
                "  SELECT at, players FROM hourly"
                "  WHERE instance = :instance AND at >= :start AND at < :end"
                ") GROUP BY t ORDER BY t",
                {"instance": instance_id, "start": int(start), "end": int(end),
                 "bucket": int(bucket)}).fetchall()
        return [(int(t), int(players)) for t, players in rows]

    def first_sample(self, instance_id: str) -> int | None:
        """When this server was first sampled, or None if it never has been."""
        with self._transaction() as db:
            (first,) = db.execute(
                "SELECT min(first) FROM ("
                "  SELECT min(at) AS first FROM samples WHERE instance = ?"
                "  UNION ALL"
                "  SELECT min(at) FROM hourly WHERE instance = ?)",
                (instance_id, instance_id)).fetchone()
        return None if first is None else int(first)


# -- recording ---------------------------------------------------------------- #


class HistoryRecorder:
    """Samples every running server once a minute, whether or not anyone has
    the page open, and rolls old samples up once an hour."""

    def __init__(self, instances: InstanceService, history: PlayerHistory,
                 interval: float = SAMPLE_INTERVAL) -> None:
        self.instances = instances
        self.history = history
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._failing = False  # a failure is logged once, not every minute

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="player-history")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def sample(self, now: float | None = None) -> dict[str, int]:
        """Record the count of every running server that answered, and return
        what was recorded. Called by the loop, and directly by tests.

        Uses the same rows the server list shows: one Docker call, every running
        server asked in parallel. With Docker unreachable no row is running, so
        nothing is recorded, as for a server that did not answer.
        """
        at = int(time.time() if now is None else now)
        counts = {row.instance.id: row.players for row in self.instances.rows()
                  if row.running and row.players is not None}
        store = self.instances.store
        self.history.record(at, counts, keep=lambda instance_id:
                            store.dir_for(instance_id).is_dir())
        return counts

    def _loop(self) -> None:
        last_compact: float | None = None
        while not self._stop.is_set():
            if last_compact is None or time.monotonic() - last_compact >= COMPACT_INTERVAL:
                self._attempt("compact player history", self.history.compact,
                              time.time())
                last_compact = time.monotonic()
            if self._stop.wait(self.interval):
                return
            self._attempt("record player counts", self.sample)

    def _attempt(self, what: str, action: Callable, *args) -> None:
        try:
            action(*args)
        except Exception:  # noqa: BLE001 - one bad pass must not end recording
            if not self._failing:
                log.exception("could not %s; retrying every minute", what)
                self._failing = True
        else:
            if self._failing:
                log.info("player history is being recorded again")
                self._failing = False
