#!/usr/bin/env python3
"""End-to-end steam flow against a real uvicorn and a fake steamcmd binary.

The point of this file is the chain no in-process test can reach: uvicorn ->
the steamcmd subprocess under a pty -> the pump thread and Guard-prompt regex
-> the SSE stream -> the Guard answer written back to the child's stdin. The
fake steamcmd (tests/fake_steamcmd/steamcmd.sh) reproduces the real thing's
behaviour; ensure_installed uses it in place of a download, so no Steam
account, network or Docker is involved.

Run:  python3 tests/test_steam_e2e.py
"""

from __future__ import annotations

import atexit
import contextlib
import httpx
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
FAKE_STEAMCMD = PROJECT / "tests" / "fake_steamcmd" / "steamcmd.sh"

tmp = Path(tempfile.mkdtemp(prefix="acevo-steam-e2e-"))
library = tmp / "library"
(library / "steamcmd").mkdir(parents=True)
shutil.copy(FAKE_STEAMCMD, library / "steamcmd" / "steamcmd.sh")
(library / "steamcmd" / "steamcmd.sh").chmod(0o755)
(tmp / "data" / "instances").mkdir(parents=True)
env_file = library / "steamcmd" / "fake.env"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


PORT = free_port()
BASE = f"http://127.0.0.1:{PORT}"
server_log = (tmp / "server.log").open("wb")
server = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "app.main:app",
     "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
    cwd=str(PROJECT / "manager"),
    env={
        **os.environ,
        "PYTHONPATH": f"{PROJECT / 'manager'}:{PROJECT / 'shared'}",
        "DATA_DIR": str(tmp / "data"),
        "LIBRARY_DIR": str(library),
        "HOST_DATA_DIR": str(tmp / "data"),
        "HOST_LIBRARY_DIR": str(library),
        "ADMIN_PASSWORD": "hunter2",
        "SESSION_SECRET": "e2e-secret",
        "STEAM_USER": "tester",
        "STEAM_PASS": "not-a-real-password",
    },
    stdout=server_log, stderr=server_log)


def _shutdown() -> None:
    if server.poll() is None:
        server.terminate()
        server.wait(timeout=5)


atexit.register(_shutdown)

# Server up?
_deadline = time.time() + 30
while True:
    try:
        if httpx.get(f"{BASE}/healthz", timeout=1).status_code == 200:
            break
    except httpx.HTTPError:
        pass
    if server.poll() is not None:
        raise RuntimeError("uvicorn died at startup:\n"
                           + (tmp / "server.log").read_text(errors="replace"))
    if time.time() > _deadline:
        raise RuntimeError("uvicorn did not come up in time")
    time.sleep(0.2)


# -- helpers ------------------------------------------------------------------- #


def logged_in_client() -> httpx.Client:
    client = httpx.Client(base_url=BASE, follow_redirects=False, timeout=20)
    r = client.post("/login", data={"password": "hunter2"})
    assert r.status_code == 303, r.status_code
    return client


def sse_frames(stream: httpx.Response):
    """Yield (event, data) from an open SSE stream response.

    Like EventSource, a frame with no `data:` field is dropped, not yielded.
    """
    event = data = None
    for line in stream.iter_lines():
        if not line:
            if data is not None:
                yield (event or "message", data)
            event = data = None
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            chunk = line[len("data:"):].removeprefix(" ")
            data = chunk if data is None else data + "\n" + chunk


def wait_no_running_job(client: httpx.Client, timeout: float = 30) -> None:
    """SteamCmd runs one job at a time; never install on top of a live one."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = "running"
        with client.stream("GET", "/steam/job/stream", timeout=10) as stream:
            for event, data in sse_frames(stream):
                if event == "status":
                    state = json.loads(data)["state"]
                    break
        if state != "running":
            return
        time.sleep(0.3)
    raise AssertionError("previous steam job never finished")


def set_knobs(**knobs) -> None:
    env_file.write_text("".join(f"{k}={v}\n" for k, v in knobs.items()))


def install(client: httpx.Client) -> None:
    wait_no_running_job(client)
    r = client.post("/steam/install",
                    data={"game": "acevo", "verify_files": "1"})
    assert r.status_code == 303, (r.status_code, r.text[:200])


def collect_job(client: httpx.Client, answer: str | None = None,
                abort_after_lines: int | None = None
                ) -> list[tuple[str, str | None]]:
    """Watch a started job over SSE. Guard prompts are answered with `answer`;
    with abort_after_lines the stream is dropped mid-job."""
    frames: list[tuple[str, str | None]] = []
    with client.stream("GET", "/steam/job/stream", timeout=60) as stream:
        assert stream.status_code == 200, stream.status_code
        for event, data in sse_frames(stream):
            frames.append((event, data))
            if event == "guard" and answer is not None:
                r = client.post("/steam/guard", data={"code": answer})
                assert r.status_code == 200, (r.status_code, r.text)
            if event == "done":
                break
            if (abort_after_lines is not None
                    and sum(1 for e, _ in frames if e == "line")
                    >= abort_after_lines):
                return frames  # walk away mid-stream
    return frames


def events_of(frames, name: str) -> list[str | None]:
    return [d for e, d in frames if e == name]


# -- scenarios -------------------------------------------------------------------- #


def test_guard_flow_end_to_end() -> None:
    """The exact operator story: watch a download, get asked for Steam Guard,
    answer it from the browser, watch the same download finish."""
    with contextlib.closing(logged_in_client()) as client:
        set_knobs(FAKE_STEP_LINES=5, FAKE_STEP_DELAY=0.05,
                  FAKE_NEEDS_GUARD=1, FAKE_EXIT=0)
        install(client)
        frames = collect_job(client, answer="ABCDE")

    events = [e for e, _ in frames]
    status = json.loads(frames[0][1])
    assert frames[0][0] == "status", frames[:1]
    assert status["state"] == "running" and status["title"]
    assert events.index("guard") < events.index("guard-accepted")
    lines = events_of(frames, "line")
    assert any(line.startswith("Downloading update 1/5") for line in lines), \
        lines[:3]
    assert any("Guard code accepted: ABCDE" in line for line in lines), lines
    assert lines[-1] == "Done.", lines[-3:]
    assert frames[-1] == ("done", "0"), frames[-1]


def test_exit_code_without_guard() -> None:
    with contextlib.closing(logged_in_client()) as client:
        set_knobs(FAKE_STEP_LINES=3, FAKE_STEP_DELAY=0.02,
                  FAKE_NEEDS_GUARD=0, FAKE_EXIT=3)
        install(client)
        frames = collect_job(client)

    events = [e for e, _ in frames]
    assert "guard" not in events
    lines = events_of(frames, "line")
    assert any("exited with status 3" in line for line in lines), lines[-3:]
    assert frames[-1] == ("done", "3"), frames[-1]


def test_abort_then_reconnect() -> None:
    """A browser tab closing mid-job must not wedge the server: the stream
    survives the abort, the manager keeps answering, and a fresh stream takes
    the same job all the way to done."""
    with contextlib.closing(logged_in_client()) as client:
        set_knobs(FAKE_STEP_LINES=80, FAKE_STEP_DELAY=0.05,
                  FAKE_NEEDS_GUARD=0, FAKE_EXIT=0)
        install(client)
        dropped = collect_job(client, abort_after_lines=5)
        assert len(events_of(dropped, "line")) >= 5

        assert httpx.get(f"{BASE}/healthz", timeout=5).status_code == 200

        # Reconnect: status plus everything up to the job's end.
        frames = collect_job(client)
    events = [e for e, _ in frames]
    assert events[0] == "status"
    status = json.loads(frames[0][1])
    assert status["state"] in ("running", "finished")
    assert frames[-1][0] == "done" and frames[-1][1] == "0", frames[-1]


def test_page_wires_stream_and_rejects_old_endpoint() -> None:
    with contextlib.closing(logged_in_client()) as client:
        r = client.get("/steam")
        assert r.status_code == 200
        assert "/steam/job/stream" in r.text and "data-wrap-target" in r.text
        assert client.get("/steam/job").status_code == 404


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001 - keep the batch running
            failures += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    _shutdown()
    if failures:
        print("\n--- server.log ---")
        print((tmp / "server.log").read_text(errors="replace")[-4000:])
    sys.exit(1 if failures else 0)
