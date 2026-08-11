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
from dataclasses import dataclass, field
from pathlib import Path

STEAMCMD_URL = "https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz"

# steamcmd prompts without a newline, so these are matched against a rolling tail
# of output rather than against whole lines.
GUARD_PROMPT = re.compile(r"Steam Guard code:|Two-factor code:", re.I)
PASSWORD_PROMPT = re.compile(r"password:\s*$", re.I)

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\r")


class SteamError(Exception):
    """A problem the operator can act on."""


@dataclass
class Job:
    """One steamcmd run, streamed to the UI."""

    title: str
    lines: deque = field(default_factory=lambda: deque(maxlen=2000))
    finished: bool = False
    exit_code: int | None = None
    needs_guard: bool = False
    started: float = field(default_factory=time.time)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _fd: int | None = None
    _pid: int | None = None

    def append(self, text: str) -> None:
        with self._lock:
            for line in text.splitlines():
                cleaned = _ANSI.sub("", line).rstrip()
                if cleaned:
                    self.lines.append(cleaned)

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self.lines)

    def send(self, text: str) -> None:
        """Answer a prompt (the Steam Guard code)."""
        if self._fd is None or self.finished:
            raise SteamError("That job is no longer accepting input")
        os.write(self._fd, (text.strip() + "\n").encode())
        self.needs_guard = False

    def cancel(self) -> None:
        if self._pid and not self.finished:
            try:
                os.kill(self._pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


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

        library = Path(library)
        if not library.is_dir():
            raise SteamError(f"Steam library {library} does not exist")
        if not os.access(library, os.W_OK):
            raise SteamError(
                f"Steam library {library} is not writable by the manager. "
                "It must be mounted read-write.")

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

    def install_app(self, *, library: Path, app_id: int, install_dir: str,
                    username: str, password: str, validate: bool = True,
                    platform: str = "windows") -> Job:
        """Start an app_update. Returns immediately; watch the Job for output."""
        with self._lock:
            if self._job and not self._job.finished:
                raise SteamError("A Steam job is already running")

            library = Path(library)
            job = Job(title=f"Installing app {app_id}")
            script = self.ensure_installed(library, job.append)

            if not username:
                raise SteamError(
                    "No Steam account configured. Set STEAM_USER and STEAM_PASS "
                    "— this app is licence-gated, so anonymous login will not work.")

            target = library / "steamapps" / "common" / install_dir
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
            self._spawn(job, argv, env, cwd=self.steamcmd_dir(library))
            self._job = job
            return job

    def _spawn(self, job: Job, argv: list[str], env: dict, cwd: Path) -> None:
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

        job._fd = primary
        job._pid = process.pid

        threading.Thread(target=self._pump, args=(job, process, primary),
                         daemon=True).start()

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
                    tail = (tail + _ANSI.sub("", text))[-200:]
                    if GUARD_PROMPT.search(tail):
                        job.needs_guard = True
                        tail = ""
                elif process.poll() is not None:
                    break
        finally:
            job.exit_code = process.wait()
            job.finished = True
            job.needs_guard = False
            try:
                os.close(fd)
            except OSError:
                pass
            job._fd = None
            job.append(
                "Done." if job.exit_code == 0
                else f"steamcmd exited with status {job.exit_code}.")


def _redact(argv: list[str], password: str) -> str:
    shown = [("*" * 8) if password and a == password else a for a in argv]
    return " ".join(shlex.quote(a) for a in shown)


def is_installed(game_dir: Path, executable: str) -> bool:
    return (Path(game_dir) / executable).is_file()
