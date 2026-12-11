#!/usr/bin/env python3
"""Job event fan-out: the plumbing that feeds the steamcmd SSE stream.

The stream endpoint subscribes to a Job and forwards these events, so ordering,
replay consistency and "a dead subscriber must never stall append()" are the
properties that matter.

Run:  python3 tests/test_steam_job.py
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "manager"))
sys.path.insert(0, str(ROOT / "shared"))

from app.steam import STREAM_END, Job, SteamError  # noqa: E402


def _lines_of(queue) -> list[str]:
    """Drain a subscriber queue, returning just the line events' payloads."""
    out = []
    while not queue.empty():
        event = queue.get_nowait()
        if isinstance(event, dict) and event.get("event") == "line":
            out.append(event["data"])
    return out


# -- fan-out ------------------------------------------------------------------ #


def test_append_fans_out_in_order() -> None:
    job = Job(title="t")
    q1, replay1 = job.subscribe()
    q2, replay2 = job.subscribe()
    assert (replay1, replay2) == ([], [])

    job.append("alpha\nbeta\n")
    assert _lines_of(q1) == _lines_of(q2) == ["alpha", "beta"]
    assert job.snapshot() == ["alpha", "beta"]


def test_blank_and_ansi_are_dropped_before_publish() -> None:
    job = Job(title="t")
    queue, _ = job.subscribe()
    job.append("\x1b[2K\r  \nfine\r\n")
    assert _lines_of(queue) == ["fine"]


def test_subscribe_replay_and_live_do_not_overlap() -> None:
    """Replay is captured under the same lock that publishes, so a line is
    either in the replay or in the queue, never both."""
    job = Job(title="t")
    job.append("old")
    queue, replay = job.subscribe()
    job.append("new")
    assert replay == ["old"]
    assert _lines_of(queue) == ["new"]


def test_unsubscribe_stops_delivery() -> None:
    job = Job(title="t")
    queue, _ = job.subscribe()
    assert job.subscriber_count() == 1
    job.unsubscribe(queue)
    assert job.subscriber_count() == 0
    job.append("dropped")
    assert queue.empty()
    job.unsubscribe(queue)  # a second unsubscribe must be a no-op


# -- backpressure --------------------------------------------------------------- #


def test_full_subscriber_drops_oldest_and_never_blocks_append() -> None:
    """A wedged consumer (dead browser tab) must not stall the pump thread."""
    job = Job(title="t")
    queue, _ = job.subscribe()
    while True:  # wedge the queue: fill it so new events must evict
        try:
            queue.put_nowait({"event": "noise"})
        except Exception:
            break

    for i in range(10):
        job.append(f"line {i}")  # would hang if publishing blocked

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    line_events = [e["data"] for e in events
                   if isinstance(e, dict) and e.get("event") == "line"]
    assert line_events[-1] == "line 9"  # newest survived the eviction


# -- guard prompt and answers --------------------------------------------------- #


def test_prompt_guard_publishes_once_per_prompt() -> None:
    job = Job(title="t")
    queue, _ = job.subscribe()
    job.prompt_guard()
    job.prompt_guard()  # pump may re-detect the same prompt; publish once
    events = [queue.get_nowait()["event"] for _ in range(queue.qsize())]
    assert events == ["guard"]
    assert job.needs_guard is True


def test_send_answers_prompt_and_announces_it() -> None:
    job = Job(title="t")
    read_fd, write_fd = os.pipe()
    try:
        job._fd = write_fd
        job.prompt_guard()
        queue, _ = job.subscribe()
        job.send(" ABCDE ")
        assert os.read(read_fd, 64) == b"ABCDE\n"
        assert queue.get_nowait()["event"] == "guard-accepted"
        assert job.needs_guard is False
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_send_rejects_finished_jobs() -> None:
    job = Job(title="t")
    job.finished = True
    job._fd = 0  # must not matter; finished is checked first
    try:
        job.send("nope")
    except SteamError:
        pass
    else:
        raise AssertionError("send() on a finished job should raise")


# -- finish --------------------------------------------------------------------- #


def test_finish_closes_subscribers_with_done() -> None:
    job = Job(title="t")
    queue, _ = job.subscribe()
    job._finish(3, "steamcmd exited with status 3.")
    assert job.finished and job.exit_code == 3
    assert queue.get_nowait() == {"event": "line",
                                  "data": "steamcmd exited with status 3."}
    assert queue.get_nowait() == {"event": "done", "data": "3"}
    assert queue.get_nowait() is STREAM_END
    assert queue.empty()


def test_subscribing_to_a_finished_job_queues_done() -> None:
    job = Job(title="t")
    job._finish(0, "Done.")
    queue, replay = job.subscribe()
    assert replay == ["Done."]
    assert queue.get_nowait() == {"event": "done", "data": "0"}
    assert queue.get_nowait() is STREAM_END
    assert job.subscriber_count() == 0  # nothing left to deliver to it


def test_finish_right_after_subscribe_reaches_the_queue() -> None:
    """The stream replays, then drains: a job that finishes in between must
    have its closing line in the queue, since the replay predates it."""
    job = Job(title="t")
    job.append("working")
    queue, replay = job.subscribe()
    job._finish(0, "Done.")
    assert replay == ["working"]
    assert queue.get_nowait() == {"event": "line", "data": "Done."}
    assert queue.get_nowait() == {"event": "done", "data": "0"}
    assert queue.get_nowait() is STREAM_END


def test_final_line_is_logged_before_finished_flips() -> None:
    """A stream that sees `finished` replays the log and stops, so the
    closing line must already be in the log by then."""
    job = Job(title="t")
    seen = []
    original = job.append

    def spy(text: str) -> None:
        seen.append(job.finished)
        original(text)

    job.append = spy
    job._finish(0, "Done.")
    assert seen == [False]
    assert job.snapshot()[-1] == "Done."


def test_install_without_account_fails_before_any_job() -> None:
    import tempfile

    from app.steam import SteamCmd
    steam = SteamCmd()
    try:
        steam.install_app(library=Path(tempfile.mkdtemp()), app_id=1,
                          install_dir="x", username="", password="")
    except SteamError:
        assert steam.job is None
    else:
        raise AssertionError("install_app without STEAM_USER should raise")


def test_install_failure_in_background_finishes_the_job() -> None:
    """steamcmd provisioning runs on the job's thread: when it fails, the job
    must still finish, with the reason in its log."""
    import tempfile
    import time

    from app.steam import SteamCmd

    class Broken(SteamCmd):
        def ensure_installed(self, library, log=lambda _: None):
            log("Downloading steamcmd ...")
            raise SteamError("Could not install steamcmd: offline")

    steam = Broken()
    job = steam.install_app(library=Path(tempfile.mkdtemp()), app_id=1,
                            install_dir="x", username="u", password="p")
    assert steam.job is job  # visible to the page before provisioning ends
    deadline = time.time() + 5
    while not job.finished and time.time() < deadline:
        time.sleep(0.02)
    assert job.finished and job.exit_code is None
    assert job.snapshot() == ["Downloading steamcmd ...",
                              "Steam job failed: Could not install steamcmd: offline"]


# -- concurrency ------------------------------------------------------------------ #


def test_concurrent_append_storm_loses_nothing() -> None:
    job = Job(title="t")
    queue, _ = job.subscribe()

    def writer(worker: int) -> None:
        for i in range(100):
            job.append(f"w{worker}-{i}")

    threads = [threading.Thread(target=writer, args=(w,)) for w in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    received = _lines_of(queue)
    expected = sorted(f"w{w}-{i}" for w in range(2) for i in range(100))
    assert sorted(received) == expected  # no loss
    assert len(received) == len(set(received))  # no duplication
    assert sorted(job.snapshot()) == expected


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {name}: {exc}")
    sys.exit(1 if failures else 0)
