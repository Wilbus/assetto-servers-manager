"""steamcmd provisioning and app installs.

steamcmd is not baked into any image. The manager image carries only the 32-bit
runtime deps; the binaries themselves are downloaded into the *library* on first
use, so steamcmd's self-update on each run persists instead of being redone in a
throwaway layer, and a library is self-contained enough to move between hosts.

Installs run as a subprocess under a pty rather than in a spawned container,
because Steam Guard is interactive: `Steam Guard code:` is a prompt written to the
process's terminal, and the code has to be typed back into its stdin.
"""

from __future__ import annotations

import errno
import os
import pty
import re
import select
import shlex
import signal
import subprocess
import tarfile
import threading
import time
import urllib.request
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from queue import Queue

from .streams import STREAM_END, offer
from .util.text import strip_ansi

STEAMCMD_URL = "https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz"

# steamcmd prompts without a newline, so these are matched against a rolling tail
# of output rather than against whole lines.
GUARD_PROMPT = re.compile(r"Steam Guard code:|Two-factor code:", re.I)
PASSWORD_PROMPT = re.compile(r"password:\s*$", re.I)

# Per-subscriber event buffer. A wedged browser tab must never stall the
# steamcmd pump, so slow subscribers drop their oldest events instead of
# blocking append().
_EVENT_BUFFER = 1000

__all__ = ["STREAM_END", "Job", "SteamCmd", "SteamError", "is_installed"]


class SteamError(Exception):
    """A problem the operator can act on."""


@dataclass
class Job:
    """One steamcmd run, streamed to the UI.

    Output lines are buffered in `lines` and fanned out to subscriber queues as
    event dicts ({"event": ..., "data": ...}) so the UI can follow the job over
    an SSE stream without repainting the page.
    """

    title: str
    lines: deque = field(default_factory=lambda: deque(maxlen=2000))
    finished: bool = False
    exit_code: int | None = None
    needs_guard: bool = False
    started: float = field(default_factory=time.time)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _subscribers: list = field(default_factory=list)
    _fd: int | None = None
    _pid: int | None = None
    _cancelled: bool = False

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    # -- streaming -----------------------------------------------------------

    def subscribe(self) -> tuple[Queue, list[str]]:
        """Attach an event queue and get the log so far.

        Both happen under one lock, so replaying the returned lines and then
        draining the queue can neither miss nor duplicate a line. A job that
        has already finished queues its done event straight away, so draining
        always ends the same way whichever side of the finish we landed on.
        """
        queue: Queue = Queue(maxsize=_EVENT_BUFFER)
        with self._lock:
            if self.finished:
                offer(queue, {"event": "done", "data": str(self.exit_code)})
                offer(queue, STREAM_END)
            else:
                self._subscribers.append(queue)
            return queue, list(self.lines)

    def unsubscribe(self, queue: Queue) -> None:
        with self._lock:
            with suppress(ValueError):
                self._subscribers.remove(queue)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def _publish(self, event: dict) -> None:
        """Fan out to every subscriber. Caller must hold _lock.

        Never blocks: a full queue drops its oldest event. That is always
        better than backing the pump thread up against a dead client.
        """
        for queue in self._subscribers:
            offer(queue, event)

    def finish(self, exit_code: int | None, message: str) -> None:
        """Log the outcome, mark the job finished and close every subscriber.

        The closing line goes into the log *before* `finished` flips: a stream
        that sees `finished` replays the log and stops, so the line must
        already be there or that stream would never show it.
        """
        self.exit_code = exit_code
        self.needs_guard = False
        self.append(message)
        with self._lock:
            self.finished = True
            for queue in self._subscribers:
                offer(queue, {"event": "done", "data": str(exit_code)})
                offer(queue, STREAM_END)

    def prompt_guard(self) -> None:
        """Steam Guard is being asked for on the terminal."""
        with self._lock:
            if not self.needs_guard:
                self._publish({"event": "guard"})
            self.needs_guard = True

    # -- running -------------------------------------------------------------

    def append(self, text: str) -> None:
        with self._lock:
            # splitlines() also breaks on a bare \r, so a redrawn progress line
            # arrives as separate pieces and the blank ones are dropped below.
            for line in text.splitlines():
                cleaned = strip_ansi(line).rstrip()
                if cleaned:
                    self.lines.append(cleaned)
                    self._publish({"event": "line", "data": cleaned})

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self.lines)

    def attach(self, pid: int | None, fd: int | None) -> None:
        """Bind the job to its running process: `fd` is the pty that answers
        prompts, `pid` is what cancel() signals. A job cancelled while the
        process was being spawned is cancelled again now that it can be."""
        self._pid, self._fd = pid, fd
        if self._cancelled:
            self.cancel()

    def detach(self) -> None:
        """The process is gone: nothing can be written to it any more."""
        self._fd = None

    def send(self, text: str) -> None:
        """Answer a prompt (the Steam Guard code)."""
        if self._fd is None or self.finished:
            raise SteamError("That job is no longer accepting input")
        os.write(self._fd, (text.strip() + "\n").encode())
        with self._lock:
            self.needs_guard = False
            self._publish({"event": "guard-accepted"})

    def cancel(self) -> None:
        # Flag first: a job still downloading steamcmd has no pid yet, and
        # checks this before it spawns.
        self._cancelled = True
        if self._pid and not self.finished:
            with suppress(ProcessLookupError):
                os.kill(self._pid, signal.SIGTERM)


class SteamCmd:
    def __init__(self) -> None:
        self._job: Job | None = None
        self._lock = threading.Lock()

    @property
    def job(self) -> Job | None:
        return self._job

    # -- provisioning --------------------------------------------------------

    @staticmethod
    def steamcmd_dir(library: Path) -> Path:
        return Path(library) / "steamcmd"

    @staticmethod
    def home_dir(library: Path) -> Path:
        """Where the sentry file lands, so Steam Guard is asked once per library."""
        return Path(library) / "steamcmd-home"

    def ensure_installed(self, library: Path, log=lambda _: None) -> Path:
        """Download and extract steamcmd if it is not already in this library."""
        target = self.steamcmd_dir(library)
        script = target / "steamcmd.sh"
        if script.is_file():
            return script

        _check_library(Path(library))
        target.mkdir(parents=True, exist_ok=True)
        archive = target / "steamcmd_linux.tar.gz"
        log(f"Downloading steamcmd into {target} ...")
        try:
            with urllib.request.urlopen(STEAMCMD_URL, timeout=60) as response:
                archive.write_bytes(response.read())
            with tarfile.open(archive) as tar:
                tar.extractall(target)  # noqa: S202 - trusted first-party archive
        except Exception as exc:  # noqa: BLE001
            raise SteamError(f"Could not install steamcmd: {exc}") from exc
        finally:
            archive.unlink(missing_ok=True)

        if not script.is_file():
            raise SteamError(f"steamcmd.sh missing after extracting into {target}")
        script.chmod(0o755)
        log("steamcmd installed.")
        return script

    # -- running -------------------------------------------------------------

    def install_app(self, *, library: Path, app_id: int, target: Path,
                    username: str, password: str, validate: bool = True,
                    platform: str = "windows", title: str | None = None) -> Job:
        """Start an app_update into `target`. Returns immediately; watch the Job.

        `target` is the game's directory inside `library`, as the caller resolved
        it -- this module does not know the steamapps layout.

        Problems the operator can fix before anything runs are raised here.
        Everything slow (downloading steamcmd on first use, then the update
        itself) happens on a background thread and reports through the job's
        log, so the page can follow it from the start.
        """
        library = Path(library)
        with self._lock:
            if self._job and not self._job.finished:
                raise SteamError("A Steam job is already running")
            if not username:
                raise SteamError(
                    "No Steam account configured. Set STEAM_USER and STEAM_PASS "
                    "— this app is licence-gated, so anonymous login will not work.")
            _check_library(library)

            job = Job(title=title or f"Installing app {app_id}")
            self._job = job
        threading.Thread(
            target=self._run, daemon=True, name=f"steamcmd-{app_id}",
            kwargs={"job": job, "library": library, "app_id": app_id,
                    "target": Path(target), "username": username,
                    "password": password, "validate": validate,
                    "platform": platform},
        ).start()
        return job

    def _run(self, *, job: Job, library: Path, app_id: int, target: Path,
             username: str, password: str, validate: bool, platform: str) -> None:
        try:
            script = self.ensure_installed(library, job.append)
            if job.cancelled:
                job.finish(None, "Cancelled.")
                return

            target.mkdir(parents=True, exist_ok=True)

            # Order matters: steamcmd applies these positionally. Forcing the
            # platform after +login is silently ignored, and force_install_dir after
            # +app_update installs to the wrong place.
            argv = [
                str(script),
                "+@sSteamCmdForcePlatformType", platform,
                "+force_install_dir", str(target),
                "+login", username, password,
                "+app_update", str(app_id),
            ]
            if validate:
                argv.append("validate")
            argv.append("+quit")

            home = self.home_dir(library)
            home.mkdir(parents=True, exist_ok=True)
            env = {
                **os.environ,
                "HOME": str(home),
                "TERM": "dumb",
                # steamcmd writes its own copy of the client here.
                "STEAMROOT": str(self.steamcmd_dir(library)),
            }

            job.append(f"$ {_redact(argv, password)}")
            process, fd = self._spawn(job, argv, env, cwd=self.steamcmd_dir(library))
        except Exception as exc:  # noqa: BLE001 - the job must always finish
            job.finish(None, f"Steam job failed: {exc}")
            return
        self._pump(job, process, fd)

    @staticmethod
    def _spawn(job: Job, argv: list[str], env: dict,
               cwd: Path) -> tuple[subprocess.Popen, int]:
        # A pty, not a pipe: steamcmd only prompts for the Guard code when it
        # believes it is attached to a terminal, and prompts without a newline.
        primary, secondary = pty.openpty()
        try:
            process = subprocess.Popen(  # noqa: S603 - argv is built here, not parsed
                argv, stdin=secondary, stdout=secondary, stderr=secondary,
                env=env, cwd=str(cwd), close_fds=True, start_new_session=True,
            )
        except FileNotFoundError as exc:
            os.close(primary)
            os.close(secondary)
            raise SteamError(f"Could not run steamcmd: {exc}") from exc
        os.close(secondary)
        job.attach(process.pid, primary)
        return process, primary

    @staticmethod
    def _pump(job: Job, process: subprocess.Popen, fd: int) -> None:
        tail = ""
        try:
            while True:
                ready, _, _ = select.select([fd], [], [], 0.5)
                if ready:
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError as exc:
                        # The child closing the pty shows up as EIO, not EOF.
                        if exc.errno in (errno.EIO, errno.EBADF):
                            break
                        raise
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", "replace")
                    job.append(text)
                    tail = (tail + strip_ansi(text))[-200:]
                    if GUARD_PROMPT.search(tail):
                        job.prompt_guard()
                        tail = ""
                elif process.poll() is not None:
                    break
        finally:
            exit_code = process.wait()
            job.detach()
            with suppress(OSError):
                os.close(fd)
            job.finish(exit_code,
                        "Done." if exit_code == 0
                        else f"steamcmd exited with status {exit_code}.")


def _redact(argv: list[str], password: str) -> str:
    shown = [("*" * 8) if password and a == password else a for a in argv]
    return " ".join(shlex.quote(a) for a in shown)


def _check_library(library: Path) -> None:
    """Problems with the library that would make any install fail."""
    if not library.is_dir():
        raise SteamError(f"Steam library {library} does not exist")
    if not os.access(library, os.W_OK):
        raise SteamError(
            f"Steam library {library} is not writable by the manager. "
            "It must be mounted read-write.")


def is_installed(game_dir: Path, executable: str) -> bool:
    return (Path(game_dir) / executable).is_file()
