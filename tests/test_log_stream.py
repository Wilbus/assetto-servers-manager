"""Container log SSE stream and the Docker log follower, in-process.

No Docker: the follower is fed fake containers, and the route is fed a fake
Docker, so line splitting, SSE framing and reader shutdown are all checked
without a daemon.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from app.docker_ctl import LogFollow
from app.streams import sse
from fakes import FakeFollower
from helpers import parse_sse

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
        self.asked: dict = {}

    def logs(self, **kwargs):
        self.asked = kwargs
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


def test_a_since_follow_reads_from_that_moment() -> None:
    container = FakeContainer(FakeStream([b"hello\r\n"]))
    since = datetime(2026, 12, 12, 8, 2, 35, 382489, tzinfo=timezone.utc)
    assert list(LogFollow(FakeController(container), None, 200, since)) == ["hello"]
    # Fractional seconds: docker-py would truncate a datetime to whole ones.
    assert container.asked["since"] == since.timestamp()
    assert "tail" not in container.asked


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


def test_stream_sends_lines_then_end_and_closes_follower(client, docker,
                                                         new_instance) -> None:
    instance = new_instance()
    follower = FakeFollower(["alpha", "beta\nsplit", ""])
    docker.follow = lambda _instance, tail=200: follower
    with client.stream("GET", f"/instances/{instance.id}/logs/stream") as r:
        assert r.status_code == 200
        frames = parse_sse(r.iter_lines())
    assert frames == [("line", "alpha"), ("line", "beta\nsplit"),
                      ("line", ""), ("end", "")], frames
    assert follower.closed.wait(2)


def test_logs_page_does_not_prerender_the_tail(client, docker, new_instance) -> None:
    instance = new_instance()
    docker.logs[instance.id] = ["should not be in the page"]
    r = client.get(f"/instances/{instance.id}/logs")
    assert r.status_code == 200
    assert f'data-stream="/instances/{instance.id}/logs/stream"></pre>' in r.text
    assert "should not be in the page" not in r.text
    assert "js/logs.js" in r.text


def test_logs_of_an_unknown_instance_is_404(client) -> None:
    assert client.get("/instances/nope/logs").status_code == 404
    assert client.get("/instances/nope/logs/stream").status_code == 404
