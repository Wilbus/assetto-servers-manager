#!/usr/bin/env python3
"""Steam SSE endpoint and guard form routes, in-process.

No steamcmd or Docker: the job is injected directly into the SteamCmd
singleton, and the stream frames are parsed back out of the SSE wire format.

Run:  python3 tests/test_steam_routes.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent

tmp = Path(tempfile.mkdtemp(prefix="acevo-steam-routes-"))
(tmp / "data" / "instances").mkdir(parents=True)
os.environ.update(
    DATA_DIR=str(tmp / "data"),
    LIBRARY_DIR=str(tmp / "library"),
    HOST_DATA_DIR=str(tmp / "data"),
    HOST_LIBRARY_DIR=str(tmp / "library"),
    ADMIN_PASSWORD="hunter2",
    SESSION_SECRET="test-secret-not-random",
    STEAM_USER="", STEAM_PASS="",
)

sys.path.insert(0, str(PROJECT / "manager"))
sys.path.insert(0, str(PROJECT / "shared"))

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app, steamcmd  # noqa: E402
from app.steam import Job  # noqa: E402


def login(client: TestClient) -> None:
    r = client.post("/login", data={"password": "hunter2"})
    assert r.status_code == 303, r.status_code


def parse_sse(lines) -> list[tuple[str, str | None]]:
    """Turn an iterator of SSE lines into (event, data) tuples.

    Mirrors EventSource: a frame with no `data:` field is dropped, not
    dispatched, so a server event that a browser would never see is not seen
    here either.
    """
    frames, event, data = [], None, None
    for raw in lines:
        line = raw.rstrip("\r")
        if not line:
            if data is not None:
                frames.append((event or "message", data))
            event = data = None
        elif line.startswith(":"):
            continue  # heartbeat comment
        elif line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            # One leading space after "data:" is part of the wire format, not data.
            chunk = line[len("data:"):].removeprefix(" ")
            data = chunk if data is None else data + "\n" + chunk
    return frames


def read_stream(client: TestClient, url: str = "/steam/job/stream",
                stop_after: str = "done") -> list[tuple[str, str | None]]:
    with client.stream("GET", url) as response:
        assert response.status_code == 200, response.status_code
        frames = []
        for frame in parse_sse(response.iter_lines()):
            frames.append(frame)
            if frame[0] == stop_after:
                break
        return frames


def status_of(frames) -> dict:
    event, data = frames[0]
    assert event == "status", frames[:1]
    return json.loads(data)


# -- auth ---------------------------------------------------------------------- #


def test_anonymous_stream_redirects_to_login() -> None:
    with TestClient(app, follow_redirects=False) as anon:
        r = anon.get("/steam/job/stream")
        assert r.status_code == 307, r.status_code
        assert r.headers.get("location") == "/login"


def test_anonymous_guard_rejected() -> None:
    with TestClient(app, follow_redirects=False) as anon:
        r = anon.post("/steam/guard", data={"code": "ABCDE"})
        assert r.status_code == 307, r.status_code


# -- stream framing -------------------------------------------------------------- #


def test_stream_idle_is_status_then_close() -> None:
    steamcmd._job = None
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        frames = read_stream(client, stop_after="never")
    assert status_of(frames) == {
        "title": "", "state": "idle", "exit_code": None, "needs_guard": False}


def test_stream_finished_job_replays_log_and_reports_exit() -> None:
    job = Job(title="Installing app 1")
    job.append("hello\nworld")
    job.finished = True
    job.exit_code = 0
    steamcmd._job = job
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        frames = read_stream(client)
    status = status_of(frames)
    assert status["state"] == "finished" and status["exit_code"] == 0
    lines = [d for e, d in frames if e == "line"]
    assert lines == ["hello", "world"]
    assert frames[-1] == ("done", "0")


def test_stream_live_job_then_done() -> None:
    job = Job(title="Installing app 1")
    steamcmd._job = job

    def feed() -> None:
        time.sleep(0.3)  # let the client subscribe first
        job.append("chunk-a")
        job.append("chunk-b")
        job._finish(0, "Done.")

    threading.Thread(target=feed, daemon=True).start()
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        frames = read_stream(client)
    assert status_of(frames)["state"] == "running"
    assert [d for e, d in frames if e == "line"] == ["chunk-a", "chunk-b", "Done."]
    assert frames[-1] == ("done", "0")
    # The generator's finally must have unsubscribed on stream end.
    deadline = time.time() + 2
    while job.subscriber_count() and time.time() < deadline:
        time.sleep(0.05)
    assert job.subscriber_count() == 0


def test_stream_delivers_guard_prompt_and_acceptance() -> None:
    """The Guard form opens on the `guard` event and closes on
    `guard-accepted`; both must survive a browser-faithful parse."""
    job = Job(title="Installing app 1")
    steamcmd._job = job

    def feed() -> None:
        time.sleep(0.3)  # let the client subscribe first
        job.append("Steam Guard code:")
        job.prompt_guard()
        with job._lock:
            job.needs_guard = False
            job._publish({"event": "guard-accepted"})
        job._finish(0, "Done.")

    threading.Thread(target=feed, daemon=True).start()
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        frames = read_stream(client)
    events = [e for e, _ in frames]
    assert "guard" in events and "guard-accepted" in events, events
    assert events.index("guard") < events.index("guard-accepted")


def test_disconnect_during_close_unsubscribes() -> None:
    """Leaving the stream while the job is still running must not leak the
    subscriber queue. TestClient cannot deliver a real mid-stream disconnect
    to an endless generator (it blocks until the app task exits), so the job
    is finished a moment after the client walks away: the client-abandoning-
    close and the generator's finally-cleanup race, which is exactly the
    sequence that must not leak. Real transport-level aborts are covered by
    the uvicorn-backed end-to-end test."""
    job = Job(title="Installing app 1")
    steamcmd._job = job

    def finish_later() -> None:
        time.sleep(0.5)
        job._finish(0, "Done.")

    threading.Thread(target=finish_later, daemon=True).start()
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        with client.stream("GET", "/steam/job/stream") as response:
            first = next(response.iter_lines())
            assert first.startswith("event: status"), first
        deadline = time.time() + 3
        while job.subscriber_count() and time.time() < deadline:
            time.sleep(0.05)
        assert job.subscriber_count() == 0


# -- guard form ------------------------------------------------------------------- #


def test_guard_without_job_is_400() -> None:
    steamcmd._job = None
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        r = client.post("/steam/guard", data={"code": "ABCDE"})
        assert r.status_code == 400, r.status_code


def test_guard_sends_code_to_job_fd() -> None:
    job = Job(title="Installing app 1")
    read_fd, write_fd = os.pipe()
    try:
        job._fd = write_fd
        steamcmd._job = job
        with TestClient(app, follow_redirects=False) as client:
            login(client)
            r = client.post("/steam/guard", data={"code": "ABCDE"})
            assert r.status_code == 200, r.status_code
        assert os.read(read_fd, 64) == b"ABCDE\n"
    finally:
        os.close(read_fd)
        os.close(write_fd)
    steamcmd._job = None


def test_guard_on_finished_job_is_400() -> None:
    job = Job(title="t")
    job.finished = True
    steamcmd._job = job
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        r = client.post("/steam/guard", data={"code": "ABCDE"})
        assert r.status_code == 400, r.status_code
    steamcmd._job = None


# -- page and old endpoint ----------------------------------------------------------- #


def test_steam_page_wires_the_stream_and_wrap_toggle() -> None:
    steamcmd._job = None
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        r = client.get("/steam")
    assert r.status_code == 200
    assert "/steam/job/stream" in r.text
    assert "data-wrap-target" in r.text


def test_old_polled_fragment_endpoint_is_gone() -> None:
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        r = client.get("/steam/job")
        assert r.status_code == 404, r.status_code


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
