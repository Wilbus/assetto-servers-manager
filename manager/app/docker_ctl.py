"""Docker lifecycle for server containers.

Runtime state is never cached: `status()` asks the daemon every time, and containers
are found by name rather than by a remembered id. That is what makes a manager
restart a non-event -- servers keep running, and the UI picks them straight back up.
"""

from __future__ import annotations

import codecs
import math
import re
import shlex
import threading
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime

import docker
from docker.errors import APIError, ImageNotFound, NotFound
from docker.types import LogConfig
from requests.exceptions import RequestException

from .config import Settings
from .games import acevo
from .instances import Instance, InstanceError, InstanceStore
from .util.text import visible_line

LABEL_MANAGED = "acevo.managed"
LABEL_INSTANCE = "acevo.instance"

# Where an instance's materialised mods appear inside its container. The
# entrypoint links this into the wine prefix; both sides must agree on it.
MODS_BIND = "/mods"

# A server's log cap is split across this many files: Docker deletes the oldest
# whole file when the newest fills, so more files means less lost at a time.
LOG_FILES = 5

# The base image puts the game's user in the sudo group, with its own name as the
# password. This is its switch for leaving the user out.
NO_SUDO = "USER_SUDO=no"

# The bridge driver's switch for traffic between containers on one network. Off,
# a server can reach neither its neighbours nor anything else on the daemon's
# default bridge.
ICC_OPTION = "com.docker.network.bridge.enable_icc"
# Where the server's output lands inside its container: the named pipe the
# entrypoint reads through, so that the manager can write into a server's log too
# (see announce). The entrypoint and this must agree on the path.
SERVER_PIPE = "/tmp/acevo-server-output"

# How long announce() waits for the entrypoint's reader to take the line. Opening
# the pipe blocks until there is one, and a server whose reader has died must not
# take the manager's thread with it.
ANNOUNCE_TIMEOUT = 10

# What announce()'s command exits with when there is no pipe to write to. The
# message for it is built in Python: a server's name is whatever was typed, and
# it must never reach a shell.
NO_PIPE = 3

# What `timeout` exits with when the write never got through, which is what a
# server whose log reader has died looks like from here.
TIMED_OUT = 124


def log_config(instance: Instance) -> dict[str, str]:
    """json-file options capping an instance's container log at its log_max_mb.

    The values are strings because that is how Docker reports them back in
    HostConfig.LogConfig.Config, which _stale() compares against.
    """
    per_file = math.ceil(instance.log_max_mb / LOG_FILES)
    return {"max-size": f"{per_file}m", "max-file": str(LOG_FILES)}


def published_ports(cfg: dict) -> dict[str, int]:
    """The config's ports, each published under the same number on the host:
    the server tells the AC EVO backend the numbers it listens on."""
    return {spec.key: spec.port for spec in acevo.ports(cfg)}


# What a call to the daemon can raise: its refusal, or the HTTP client giving up.
DAEMON_ERRORS = (APIError, RequestException)

# `docker ps` summary text, e.g. "Exited (137) 2 hours ago", "Up 5 min (healthy)".
_EXITED = re.compile(r"Exited \((-?\d+)\)")
_HEALTH = re.compile(r"\((healthy|unhealthy|health: starting)\)")


class DockerError(Exception):
    """A Docker-side failure worth showing to the user verbatim."""


@dataclass
class Status:
    exists: bool
    state: str          # running | exited | created | missing | ...
    health: str | None
    started_at: datetime | None     # this run's start; only status() fills it
    exit_code: int | None
    container_id: str | None

    @property
    def running(self) -> bool:
        return self.state == "running"

    @property
    def badge(self) -> str:
        if not self.exists:
            return "missing"
        if self.running:
            return "running"
        if self.exit_code:
            return "failed"
        return "stopped"


MISSING = Status(False, "missing", None, None, None, None)


def _status_from_summary(attrs: dict) -> Status:
    """A Status from one `docker ps` row (a sparse container), without inspecting.

    The summary has no ExitCode or StartedAt fields; the exit code is read back out
    of the human-readable status text, which is the only place the list API has it.
    """
    state = attrs.get("State")
    if isinstance(state, dict):
        state = state.get("Status")
    text = attrs.get("Status") or ""
    exited = _EXITED.search(text)
    health = _HEALTH.search(text)
    return Status(
        exists=True,
        state=state or "unknown",
        health=health.group(1).removeprefix("health: ") if health else None,
        started_at=None,
        exit_code=int(exited.group(1)) if exited else None,
        container_id=(attrs.get("Id") or "")[:12] or None,
    )


class DockerController:
    def __init__(self, settings: Settings, store: InstanceStore) -> None:
        self.settings = settings
        self.store = store
        self._client: docker.DockerClient | None = None
        self._network_lock = threading.Lock()

    @property
    def client(self) -> docker.DockerClient:
        if self._client is None:
            try:
                self._client = docker.from_env()
            except Exception as exc:  # noqa: BLE001
                raise DockerError(
                    "Cannot reach the Docker daemon. Is /var/run/docker.sock "
                    f"mounted into this container? ({exc})") from exc
        return self._client

    def container_name(self, instance: Instance) -> str:
        return f"{self.settings.container_prefix}-{instance.id}"

    @property
    def network_name(self) -> str:
        """The bridge every server is on, by itself: see ensure_network()."""
        return f"{self.settings.container_prefix}-servers"

    # -- inspection ----------------------------------------------------------

    def find(self, instance: Instance):
        try:
            return self.client.containers.get(self.container_name(instance))
        except NotFound:
            return None
        except DAEMON_ERRORS as exc:
            raise DockerError(str(exc)) from exc

    def status(self, instance: Instance) -> Status:
        container = self.find(instance)
        if container is None:
            return MISSING
        attrs = container.attrs.get("State", {})
        return Status(
            exists=True,
            state=attrs.get("Status", container.status),
            health=(attrs.get("Health") or {}).get("Status"),
            started_at=_parse_docker_time(attrs.get("StartedAt")),
            exit_code=attrs.get("ExitCode"),
            container_id=container.short_id,
        )

    def statuses(self) -> dict[str, Status]:
        """Status of every container on the daemon, keyed by container name.

        One list call however many instances there are -- the instance page polls
        this, so a per-instance inspect would multiply by tabs and by servers.
        Callers look their instance up with container_name(); absent means MISSING.
        """
        try:
            containers = self.client.containers.list(all=True, sparse=True)
        except DAEMON_ERRORS as exc:
            raise DockerError(str(exc)) from exc
        found: dict[str, Status] = {}
        for container in containers:
            for name in container.attrs.get("Names") or []:
                found[name.lstrip("/")] = _status_from_summary(container.attrs)
        return found

    # -- lifecycle -----------------------------------------------------------

    def ensure_network(self) -> None:
        """Create the servers' network if it is missing.

        A network of their own, rather than the daemon's default bridge, keeps
        them away from whatever else runs on that (Portainer, say), and with
        inter-container traffic off they cannot reach each other either. Both
        are fixed when a network is created, so one that exists without them is
        refused rather than used.
        """
        name = self.network_name
        with self._network_lock:
            try:
                try:
                    network = self.client.networks.get(name)
                except NotFound:
                    try:
                        self.client.networks.create(
                            name, driver="bridge", options={ICC_OPTION: "false"},
                            labels={LABEL_MANAGED: "1"})
                        return
                    except APIError as exc:
                        if exc.status_code != 409:
                            raise
                        # Made since the lookup, by someone else.
                        network = self.client.networks.get(name)
            except DAEMON_ERRORS as exc:
                raise DockerError(_explain(exc)) from exc
        attrs = network.attrs or {}
        options = attrs.get("Options") or {}
        if attrs.get("Driver") != "bridge" or options.get(ICC_OPTION) != "false":
            raise DockerError(
                f"Docker network {name!r} already exists, but lets containers on "
                "it reach each other. Stop the containers using it and run "
                f"`docker network rm {name}`; the manager recreates it.")

    def create(self, instance: Instance, recreate: bool = False):
        existing = self.find(instance)
        if existing is not None:
            # Mounts, the log cap and the image are fixed when the container is
            # created, so one that no longer matches is never what the caller
            # wants.
            if not recreate and not self._stale(existing, instance):
                return existing
            try:
                if existing.status == "running":
                    existing.stop(timeout=30)
                existing.remove(force=True)
            except NotFound:
                pass  # gone already
            except DAEMON_ERRORS as exc:
                raise DockerError(_explain(exc)) from exc

        host_game_dir = self.store.host_game_dir(instance)
        image = self.settings.server_image

        ports = published_ports(self.store.load_config(instance))
        self.ensure_network()

        try:
            return self.client.containers.create(
                image=image,
                name=self.container_name(instance),
                detach=True,
                # The image already defaults the executable and the config path.
                # Not no-new-privileges: under snap Docker with AppArmor, a
                # container with it cannot execute anything.
                environment=["GAME_DIR=" + host_game_dir, NO_SUDO],
                # Its own network stack, so it cannot reach the host's
                # localhost, on a bridge shared with no other kind of container.
                network=self.network_name,
                ports=ports,
                volumes={
                    self.store.host_library(instance): {
                        "bind": self.store.host_library(instance), "mode": "ro"},
                    self.settings.host_instance_dir(instance.id): {
                        "bind": "/config", "mode": "rw"},
                    # Only the mods this instance's grid uses, not the whole store.
                    # Mounted at a neutral path and symlinked into the wine prefix
                    # by the entrypoint: binding straight into the prefix would have
                    # Docker create /home/wineuser/.wine as root, which breaks
                    # wineboot and defeats the entrypoint's first-start check.
                    self.settings.host_instance_mods_dir(instance.id): {
                        "bind": MODS_BIND, "mode": "ro"},
                },
                labels={
                    LABEL_MANAGED: "1",
                    LABEL_INSTANCE: instance.id,
                },
                restart_policy={"Name": "unless-stopped"} if instance.autostart
                else {"Name": "no"},
                # Without a cap the log grows until the disk is full.
                log_config=LogConfig(type=LogConfig.types.JSON,
                                     config=log_config(instance)),
                stop_signal="SIGTERM",
                # No stop_timeout here: docker-py rejects it on create. The grace
                # period is passed explicitly to container.stop() instead.
            )
        except ImageNotFound:
            raise DockerError(
                f"Image {image!r} not found. Build the server images with "
                "./build.sh, or point SERVER_IMAGE at one that exists.") from None
        except DAEMON_ERRORS as exc:
            raise DockerError(_explain(exc)) from exc

    def start(self, instance: Instance) -> None:
        # create() rebuilds a container that has drifted, so this always starts
        # one that matches what is saved.
        container = self.create(instance)
        try:
            container.start()
        except DAEMON_ERRORS as exc:
            raise DockerError(_explain(exc)) from exc

    def stop(self, instance: Instance) -> None:
        container = self.find(instance)
        if container is None:
            return
        try:
            container.stop(timeout=30)
        except NotFound:
            return
        except DAEMON_ERRORS as exc:
            raise DockerError(_explain(exc)) from exc

    def restart(self, instance: Instance) -> None:
        """Apply a config edit. The entrypoint regenerates launch arguments on every
        start, and mods are read from a bind mount, so a plain restart is enough --
        unless something baked in at create time changed (see _stale)."""
        container = self.find(instance)
        if container is None:
            self.start(instance)
            return
        if self._stale(container, instance):
            self.create(instance, recreate=True)
            self.start(instance)
            return
        try:
            container.restart(timeout=30)
        except DAEMON_ERRORS as exc:
            raise DockerError(_explain(exc)) from exc

    def remove(self, instance: Instance) -> None:
        container = self.find(instance)
        if container is None:
            return
        try:
            container.remove(force=True)
        except NotFound:
            return
        except DAEMON_ERRORS as exc:
            raise DockerError(_explain(exc)) from exc

    # -- saying something -----------------------------------------------------

    def announce(self, instance: Instance, line: str) -> None:
        """Write one line into a running container's log.

        The server has no interface for this -- its HTTP port answers one path
        with a player count, and nothing the manager can send reaches the game's
        chat -- so a warning about a scheduled restart goes where an administrator
        would look instead: the container's log, beside the server's own output.

        It gets there through the pipe the entrypoint reads the server's output
        through, which is why every run has one whether or not the log filter is
        on. Going in at that end means the line is treated as any other line the
        server writes, and `[manager] ` is not a prefix the filter drops.
        """
        container = self.find(instance)
        if container is None:
            raise DockerError(f"{instance.name} has no container to write to")
        # The pipe is checked for first: on a container still running an image
        # from before it existed there is nothing there, and `>` would quietly
        # create an ordinary file and call it a success. Nothing about the server
        # reaches the shell but the pipe and the message, and the message is
        # quoted: `Ann "Quick` as a name must not break the command, and `$HOME`
        # in one must not be expanded inside the server.
        write = f"printf '%s\\n' {shlex.quote(line)} > {SERVER_PIPE}"
        try:
            result = container.exec_run(
                ["timeout", str(ANNOUNCE_TIMEOUT), "sh", "-c",
                 f"[ -p {SERVER_PIPE} ] || exit {NO_PIPE}; {write}"],
                demux=True,
                # As the user the server runs as, not as root: the pipe is that
                # user's, and the kernel refuses to let a different user write a
                # file in a world-writable sticky directory such as /tmp (the
                # fs.protected_fifos and fs.protected_regular settings), root
                # included. Seen on Docker 29.10 with Ubuntu's defaults.
                user=str(self.settings.server_uid))
        except DAEMON_ERRORS as exc:
            raise DockerError(_explain(exc)) from exc
        # ExecResult has no stderr of its own: with demux, output is the pair.
        stdout, stderr = result.output if result.output else (None, None)
        if result.exit_code == NO_PIPE:
            raise DockerError(
                f"Could not warn {instance.name}: there is no log pipe at "
                f"{SERVER_PIPE}. Restart it to pick up the new server image.")
        if result.exit_code == TIMED_OUT:
            raise DockerError(
                f"{instance.name} did not take the line: nothing read its log "
                f"for {ANNOUNCE_TIMEOUT} seconds.")
        if result.exit_code:
            raise DockerError(f"Could not write to {instance.name}'s log: "
                              f"{_text(stderr, stdout)}")

    def needs_recreate(self, instance: Instance) -> str | None:
        """Why the container must be recreated rather than restarted, or None."""
        container = self.find(instance)
        return None if container is None else self._stale(container, instance)

    def _stale(self, container, instance: Instance) -> str | None:
        """Why the container must be rebuilt rather than merely restarted, as a
        clause for "recreated because ...", or None when a restart will do.
        Everything checked here is fixed when a container is created."""
        host_config = container.attrs.get("HostConfig", {})

        # A container made before the mods mount existed can never see /mods
        # however often it is restarted.
        binds = {mount.get("Destination")
                 for mount in container.attrs.get("Mounts", [])}
        if MODS_BIND not in binds:
            return "it has no mods folder mounted"

        if NO_SUDO not in ((container.attrs.get("Config") or {}).get("Env") or []):
            return "it lets the game use sudo"

        # Only the options log_config() sets: the daemon adds its own log-opts
        # defaults (daemon.json) to a container's config when creating it.
        logging = host_config.get("LogConfig") or {}
        options = logging.get("Config") or {}
        if logging.get("Type") != LogConfig.types.JSON or any(
                options.get(key) != value
                for key, value in log_config(instance).items()):
            return "its log size limit changed"

        # A rebuilt server image brings a new entrypoint and launch-argument
        # builder (new log channels, say), which a restart would not pick up.
        image = self._image_id()
        if image is not None and container.attrs.get("Image") not in (None, image):
            return "the server image was rebuilt"

        if host_config.get("NetworkMode") == "host":
            return "it uses host networking"
        if host_config.get("NetworkMode") != self.network_name:
            return "it is not on the isolated server network"

        try:
            wanted = published_ports(self.store.load_config(instance))
        except InstanceError:
            return None  # starting it reports the unreadable config
        published = {
            key: int(bindings[0]["HostPort"])
            for key, bindings in (host_config.get("PortBindings") or {}).items()
            if bindings
        }
        if published != wanted:
            return "its ports changed"
        return None

    def _image_id(self) -> str | None:
        """The id of the image a new container would get, or None when it cannot
        be told (then the image is not a reason to recreate)."""
        try:
            return self.client.images.get(self.settings.server_image).id
        except (*DAEMON_ERRORS, DockerError):
            return None

    def host_port_conflicts(self, instance: Instance, cfg: dict) -> list[str]:
        """Ports wanted by this config that another *container* already holds.

        Docker refuses to start a container on a taken port; this says so when the
        config is saved instead. It sees any running container that publishes
        ports, not only managed ones, which catches the likes of Jenkins on 8080.
        """
        wanted = {spec.key: spec for spec in acevo.ports(cfg)}
        mine = self.container_name(instance)
        problems: list[str] = []

        try:
            containers = self.client.containers.list()
        except DAEMON_ERRORS:
            return problems

        for container in containers:
            if container.name == mine:
                continue
            host_config = container.attrs.get("HostConfig", {})
            taken: set[str] = set()
            for key, bindings in (host_config.get("PortBindings") or {}).items():
                proto = key.split("/")[-1]
                for binding in bindings or []:
                    if binding.get("HostPort"):
                        taken.add(f"{binding['HostPort']}/{proto}")
            for key in wanted:
                if key in taken:
                    problems.append(
                        f"Port {key} is already published by container "
                        f"{container.name!r}")
        return problems

    # -- logs ----------------------------------------------------------------

    def follow(self, instance: Instance, tail: int = 200,
               since: datetime | None = None) -> LogFollow:
        """Live log lines: the last `tail` lines, then new ones until the
        container stops or the follower is closed.

        With `since`, every line from that moment instead of a tail: the roster
        passes the container's start time to replay the current run in full.
        """
        return LogFollow(self, instance, tail, since)


class LogFollow:
    """Iterate a container's log as clean text lines; close() from any thread.

    Docker hands back raw chunks: one can hold several lines, part of a line,
    or half of a multi-byte character. Iterating reassembles whole lines.

    The read blocks inside the Docker socket while the server is quiet, so the
    only way to stop the reader thread when the browser leaves is to close
    the socket under it, which is what close() does.
    """

    def __init__(self, controller: DockerController, instance: Instance,
                 tail: int, since: datetime | None = None) -> None:
        self._controller = controller
        self._instance = instance
        self._tail = tail
        self._since = since
        self._lock = threading.Lock()
        self._stream = None
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            stream, self._stream = self._stream, None
        if stream is not None:
            with suppress(Exception):  # already closed by the daemon
                stream.close()

    def __iter__(self) -> Iterator[str]:
        try:
            container = self._controller.find(self._instance)
            if container is None:
                yield "(no container yet — press Start)"
                return
            if self._since is not None:
                # A float: docker-py truncates a datetime to whole seconds.
                stream = container.logs(stream=True, follow=True,
                                        since=self._since.timestamp())
            else:
                stream = container.logs(stream=True, follow=True, tail=self._tail)
        except (APIError, DockerError) as exc:
            yield f"(could not read logs: {exc})"
            return

        with self._lock:
            if self._closed:  # the browser left while we were connecting
                with suppress(Exception):
                    stream.close()
                return
            self._stream = stream

        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        partial = ""
        try:
            for chunk in stream:
                partial += decoder.decode(chunk)
                *complete, partial = partial.split("\n")
                for line in complete:
                    yield visible_line(line)
            partial += decoder.decode(b"", final=True)
            if partial:
                yield visible_line(partial)
        except Exception as exc:  # noqa: BLE001 - shown in the pane
            if not self._closed:
                yield f"(log stream ended: {exc})"
        finally:
            self.close()


def _parse_docker_time(value: str | None) -> datetime | None:
    """Docker's RFC 3339 timestamps carry nanoseconds, which datetime cannot
    hold: trim the fraction to microseconds before parsing."""
    if not value or value.startswith("0001-"):  # the zero time: never started
        return None
    match = re.match(r"^(.*?T\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$", value)
    if not match:
        return None
    base, fraction, zone = match.groups()
    micro = f".{(fraction or '0')[:6].ljust(6, '0')}"
    zone = "+00:00" if zone == "Z" else zone
    try:
        return datetime.fromisoformat(base + micro + zone)
    except ValueError:
        return None


def _explain(exc: Exception) -> str:
    """Turn the more common Docker failures into something actionable."""
    message = str(exc)
    if "port is already allocated" in message or "address already in use" in message:
        return (f"{message}\n\nAnother process on the host is already using that "
                "port. Pick a different port, or stop whatever holds it.")
    if "permission denied" in message.lower() and "docker.sock" in message:
        return (f"{message}\n\nThe manager cannot use the Docker socket. Check the "
                "bind mount and the container's group membership.")
    return message


def _text(*outputs) -> str:
    """An exec result's streams as text: docker-py hands back bytes, and with
    demux the two arrive separately."""
    for output in outputs:
        if isinstance(output, bytes | bytearray):
            output = output.decode("utf-8", "replace")
        if text := str(output or "").strip():
            return text
    return "(no output)"
