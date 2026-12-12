"""Steam SSE endpoint and the install / guard / cancel routes, in-process.

No steamcmd or Docker: a Job is injected straight into the app's SteamCmd, and the
stream frames are parsed back out of the SSE wire format the way EventSource would.
"""

from __future__ import annotations

import json
import os
import threading
import time

from app.steam import Job
from helpers import parse_sse

HX = {"HX-Request": "true"}


def read_stream(client, url: str = "/steam/job/stream",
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


def wait_unsubscribed(job: Job, timeout: float = 3) -> None:
    deadline = time.time() + timeout
    while job.subscriber_count() and time.time() < deadline:
        time.sleep(0.05)
    assert job.subscriber_count() == 0


# -- auth ---------------------------------------------------------------------- #


def test_anonymous_stream_redirects_to_login(anon) -> None:
    r = anon.get("/steam/job/stream")
    assert r.status_code == 307 and r.headers["location"] == "/login"


def test_anonymous_guard_rejected(anon) -> None:
    assert anon.post("/steam/guard", data={"code": "ABCDE"}).status_code == 307


# -- stream framing ------------------------------------------------------------ #


def test_stream_idle_is_status_then_close(client) -> None:
    frames = read_stream(client, stop_after="never")
    assert status_of(frames) == {
        "title": "", "state": "idle", "exit_code": None, "needs_guard": False}


def test_stream_finished_job_replays_log_and_reports_exit(client, steam) -> None:
    job = Job(title="Installing app 1")
    job.append("hello\nworld")
    job.finished, job.exit_code = True, 0
    steam._job = job
    frames = read_stream(client)
    status = status_of(frames)
    assert status["state"] == "finished" and status["exit_code"] == 0
    assert [d for e, d in frames if e == "line"] == ["hello", "world"]
    assert frames[-1] == ("done", "0")


def test_stream_live_job_then_done(client, steam) -> None:
    job = steam._job = Job(title="Installing app 1")

    def feed() -> None:
        time.sleep(0.3)  # let the client subscribe first
        job.append("chunk-a")
        job.append("chunk-b")
        job.finish(0, "Done.")

    threading.Thread(target=feed, daemon=True).start()
    frames = read_stream(client)
    assert status_of(frames)["state"] == "running"
    assert [d for e, d in frames if e == "line"] == ["chunk-a", "chunk-b", "Done."]
    assert frames[-1] == ("done", "0")
    wait_unsubscribed(job)  # the generator's finally must have unsubscribed


def test_stream_delivers_guard_prompt_and_acceptance(client, steam) -> None:
    """The Guard form opens on `guard` and closes on `guard-accepted`; both must
    survive a browser-faithful parse."""
    job = steam._job = Job(title="Installing app 1")
    read_fd, write_fd = os.pipe()
    job.attach(None, write_fd)

    def feed() -> None:
        time.sleep(0.3)
        job.append("Steam Guard code:")
        job.prompt_guard()
        job.send("ABCDE")
        job.finish(0, "Done.")

    threading.Thread(target=feed, daemon=True).start()
    try:
        events = [e for e, _ in read_stream(client)]
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert "guard" in events and "guard-accepted" in events, events
    assert events.index("guard") < events.index("guard-accepted")


def test_disconnect_during_close_unsubscribes(client, steam) -> None:
    """Leaving the stream while the job still runs must not leak the subscriber.
    TestClient cannot deliver a real mid-stream disconnect to an endless
    generator, so the job finishes a moment after the client walks away: the
    abandoning close and the generator's cleanup race, which is exactly the
    sequence that must not leak. Real transport aborts are covered end to end in
    test_steam_e2e."""
    job = steam._job = Job(title="Installing app 1")

    def finish_later() -> None:
        time.sleep(0.5)
        job.finish(0, "Done.")

    threading.Thread(target=finish_later, daemon=True).start()
    with client.stream("GET", "/steam/job/stream") as response:
        first = next(response.iter_lines())
        assert first.startswith("event: status"), first
    wait_unsubscribed(job)


# -- guard form ---------------------------------------------------------------- #


def test_guard_without_job_is_400(client) -> None:
    assert client.post("/steam/guard", data={"code": "ABCDE"}).status_code == 400


def test_guard_sends_code_to_job_fd(client, steam) -> None:
    job = steam._job = Job(title="Installing app 1")
    read_fd, write_fd = os.pipe()
    try:
        job.attach(None, write_fd)
        r = client.post("/steam/guard", data={"code": "ABCDE"})
        assert r.status_code == 200, r.status_code
        assert os.read(read_fd, 64) == b"ABCDE\n"
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_guard_on_finished_job_is_400(client, steam) -> None:
    job = steam._job = Job(title="t")
    job.finished = True
    r = client.post("/steam/guard", data={"code": "ABCDE"})
    assert r.status_code == 400 and "no longer accepting" in r.text


# -- install and cancel -------------------------------------------------------- #


def test_install_without_credentials_is_refused_with_a_toast(client) -> None:
    r = client.post("/steam/install", data={"game": "acevo"}, headers=HX)
    assert r.status_code == 400
    toast = json.loads(r.headers["HX-Trigger"])["toast"]["items"][0]
    assert toast["kind"] == "error" and "STEAM_USER" in toast["message"]


def test_install_without_credentials_redirects_without_htmx(client) -> None:
    r = client.post("/steam/install", data={"game": "acevo"})
    assert r.status_code == 303 and r.headers["location"] == "/steam"
    page = client.get("/steam")
    assert "STEAM_USER" in page.text  # the flashed toast is on the next page


def test_install_unknown_game_is_an_error_not_a_crash(client) -> None:
    r = client.post("/steam/install", data={"game": "nope"}, headers=HX)
    assert r.status_code == 400
    assert "unknown game" in json.loads(r.headers["HX-Trigger"])["toast"]["items"][0]["message"]


def test_cancel_flags_the_job(client, steam) -> None:
    job = steam._job = Job(title="t")
    r = client.post("/steam/cancel", headers=HX)
    assert r.status_code == 200 and job.cancelled
    assert "Cancelling" in r.headers["HX-Trigger"]


# -- page ---------------------------------------------------------------------- #


def test_steam_page_wires_the_stream_and_wrap_toggle(client) -> None:
    r = client.get("/steam")
    assert r.status_code == 200
    assert 'data-stream="/steam/job/stream"' in r.text
    assert "data-wrap-target" in r.text
    assert "js/steam.js" in r.text


def test_steam_page_disables_install_without_credentials(client) -> None:
    r = client.get("/steam")
    assert "No Steam account configured" in r.text
    assert "data-locked" in r.text


def test_old_polled_fragment_endpoint_is_gone(client) -> None:
    assert client.get("/steam/job").status_code == 404
