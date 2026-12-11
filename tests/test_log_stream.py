#!/usr/bin/env python3
"""Container log SSE stream and the Docker log follower, in-process.

No Docker: the follower is fed fake containers, and the route is fed a fake
follower, so line splitting, SSE framing and reader shutdown are all checked
without a daemon.

Run:  python3 tests/test_log_stream.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent

tmp = Path(tempfile.mkdtemp(prefix="acevo-log-stream-"))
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

from app import main  # noqa: E402
from app.docker_ctl import LogFollow  # noqa: E402
from app.streams import sse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

sys.path.insert(0, str(PROJECT / "tests"))
from test_steam_routes import login, parse_sse  # noqa: E402

# -- SSE framing ------------------------------------------------------------------ #


def test_sse_splits_multiline_data_into_fields() -> None:
    frame = sse("line", "one\ntwo\r\nthree")
    assert frame == ("event: line\ndata: one\ndata: two\ndata: three\n\n")
    assert parse_sse(frame.split("\n")) == [("line", "one\ntwo\nthree")]


def test_sse_bare_event_still_carries_a_data_field() -> None:
    """EventSource drops a frame with no data field, so `guard` and `end`
    would never reach their listeners without one."""
    frame = sse("guard")
    assert frame == "event: guard\ndata:\n\n"
    assert parse_sse(frame.split("\n")) == [("guard", "")]


# -- follower --------------------------------------------------------------------- #


class FakeStream:
    def __init__(self, chunks, block: threading.Event | None = None) -> None:
        self._chunks = iter(chunks)
        self._block = block
        self.closed = threading.Event()

    def __iter__(self):
        return self

    def __next__(self):
        if self.closed.is_set():
            raise StopIteration
        try:
            return next(self._chunks)
        except StopIteration:
            if self._block is None:
                raise
            # A quiet, still-running container: block until closed.
            self.closed.wait()
            raise StopIteration from None

    def close(self) -> None:
        self.closed.set()


class FakeContainer:
    def __init__(self, stream: FakeStream) -> None:
        self.stream = stream

    def logs(self, **_):
        return self.stream


class FakeController:
    def __init__(self, container) -> None:
        self.container = container

    def find(self, _instance):
        return self.container


def follow(chunks, block=None):
    stream = FakeStream(chunks, block)
    return LogFollow(FakeController(FakeContainer(stream)), None, 200), stream


def test_follower_reassembles_lines_across_chunks() -> None:
    follower, stream = follow([
        b"first line\nsecond ",
        b"half\nthird\r\n",
        "café — ok\n".encode()[:5],   # split inside a multi-byte char
        "café — ok\n".encode()[5:],
        b"\x1b[32mgreen\x1b[0m\n",
        b"10%\r50%\r100%\n",
        b"no newline at end",
    ])
    assert list(follower) == [
        "first line", "second half", "third", "café — ok",
        "green", "100%", "no newline at end",
    ]
    assert stream.closed.is_set()


def test_follower_without_container_says_so() -> None:
    follower = LogFollow(FakeController(None), None, 200)
    assert list(follower) == ["(no container yet — press Start)"]


def test_close_unblocks_a_quiet_follower() -> None:
    """The reader thread sits in a blocking read while the server is quiet;
    close() from the request side must end it."""
    follower, _ = follow([b"hello\n"], block=threading.Event())
    got = []
    reader = threading.Thread(target=lambda: got.extend(follower), daemon=True)
    reader.start()
    time.sleep(0.2)
    assert reader.is_alive() and got == ["hello"]
    follower.close()
    reader.join(timeout=2)
    assert not reader.is_alive()


# -- route ------------------------------------------------------------------------- #


class FakeFollower:
    def __init__(self, lines) -> None:
        self.lines = lines
        self.closed = threading.Event()

    def __iter__(self):
        yield from self.lines

    def close(self) -> None:
        self.closed.set()


def _with_instance():
    store = main.store
    instance = store.list()[0] if store.list() else store.create("log test", main.DEFAULT_GAME)
    return instance


def test_stream_sends_lines_then_end_and_closes_follower() -> None:
    follower = FakeFollower(["alpha", "beta\nsplit", ""])
    original_follow = main.docker_ctl.follow
    main.docker_ctl.follow = lambda _instance: follower
    try:
        with TestClient(main.app, follow_redirects=False) as client:
            login(client)
            instance = _with_instance()
            with client.stream("GET",
                               f"/instances/{instance.id}/logs/stream") as r:
                assert r.status_code == 200
                frames = parse_sse(r.iter_lines())
    finally:
        main.docker_ctl.follow = original_follow
    assert frames == [("line", "alpha"), ("line", "beta\nsplit"),
                      ("line", ""), ("end", "")], frames
    assert follower.closed.wait(2)


def test_logs_page_does_not_prerender_the_tail() -> None:
    with TestClient(main.app, follow_redirects=False) as client:
        login(client)
        instance = _with_instance()
        r = client.get(f"/instances/{instance.id}/logs")
    assert r.status_code == 200
    assert '<pre id="log" class="log"></pre>' in r.text
    assert "createLogPane" in r.text


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001 - keep the batch running
            failures += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    sys.exit(1 if failures else 0)
