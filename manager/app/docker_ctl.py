"""Docker lifecycle for server containers.

Runtime state is never cached: `status()` asks the daemon every time, and containers
are found by label rather than by a remembered id. That is what makes a manager
restart a non-event -- servers keep running, and the UI picks them straight back up.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator

import docker
from docker.errors import APIError, ImageNotFound, NotFound

from .config import Settings
from .games import GameAdapter
from .instances import Instance, InstanceStore

LABEL_MANAGED = "acevo.managed"
LABEL_INSTANCE = "acevo.instance"
LABEL_GAME = "acevo.game"

# Where an instance's materialised mods appear inside its container. The
# entrypoint links this into the wine prefix; both sides must agree on it.
MODS_BIND = "/mods"


class DockerError(Exception):
    """A Docker-side failure worth showing to the user verbatim."""


@dataclass
class Status:
    exists: bool
    state: str          # running | exited | created | missing | ...
    health: str | None
    started_at: str | None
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


class DockerController:
    def __init__(self, settings: Settings, store: InstanceStore) -> None:
        self.settings = settings
        self.store = store
        self._client: docker.DockerClient | None = None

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

    # -- inspection ----------------------------------------------------------

    def find(self, instance: Instance):
        try:
            return self.client.containers.get(self.container_name(instance))
        except NotFound:
            return None
        except APIError as exc:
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
            started_at=attrs.get("StartedAt"),
            exit_code=attrs.get("ExitCode"),
            container_id=container.short_id,
        )

    def managed_containers(self) -> list:
        """Every container this manager owns, including orphans whose instance
        directory has been removed by hand."""
        try:
            return self.client.containers.list(
                all=True, filters={"label": f"{LABEL_MANAGED}=1"})
        except APIError as exc:
            raise DockerError(str(exc)) from exc

    # -- lifecycle -----------------------------------------------------------

    def create(self, instance: Instance, cfg: dict, recreate: bool = False):
        adapter: GameAdapter = instance.adapter

        existing = self.find(instance)
        if existing is not None:
            # Ports and mounts are both fixed when the container is created, so a
            # container that no longer matches the config is never what the caller
            # wants: starting it would publish the old ports and, worse, report a
            # conflict on a port the user has already changed away from.
            if not recreate and not self._stale(existing, instance, cfg):
                return existing
            if existing.status == "running":
                existing.stop(timeout=30)
            existing.remove(force=True)

        host_game_dir = self.store.host_game_dir(instance)

        # Host networking, not published ports. Going through Docker's NAT
        # (docker-proxy) breaks the AC EVO backend's UDP reachability probe: the
        # server registers, the backend cannot reach it by UDP, and it sends a
        # shutdown command that aborts the process with a crash dump. Verified
        # both ways -- identical RANKED config fails under -p and succeeds under
        # --network host. Ports are still 1:1 because the game binds them directly.
        netmode = {}
        if instance.network_mode == "host":
            netmode["network_mode"] = "host"
        else:
            netmode["ports"] = {f"{s.port}/{s.protocol}": s.port
                                for s in adapter.ports(cfg)}

        try:
            return self.client.containers.create(
                image=adapter.image,
                name=self.container_name(instance),
                detach=True,
                environment=adapter.container_env(cfg, host_game_dir),
                **netmode,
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
                    LABEL_GAME: instance.game,
                },
                restart_policy={"Name": "unless-stopped"} if instance.autostart
                else {"Name": "no"},
                stop_signal="SIGTERM",
                # No stop_timeout here: docker-py rejects it on create. The grace
                # period is passed explicitly to container.stop() instead.
            )
        except ImageNotFound:
            raise DockerError(
                f"Image {adapter.image!r} not found. Build it with:\n"
                f"  docker build -t {adapter.image} "
                f"-f images/acevo-server/Dockerfile .") from None
        except APIError as exc:
            raise DockerError(_explain(exc)) from exc

    def start(self, instance: Instance, cfg: dict) -> None:
        # create() rebuilds the container if it has drifted from the config, so this
        # always starts something that matches what is saved.
        container = self.create(instance, cfg)
        try:
            container.start()
        except APIError as exc:
            raise DockerError(_explain(exc)) from exc

    def stop(self, instance: Instance) -> None:
        container = self.find(instance)
        if container is None:
            return
        try:
            container.stop(timeout=30)
        except APIError as exc:
            raise DockerError(_explain(exc)) from exc

    def restart(self, instance: Instance, cfg: dict) -> None:
        """Apply a config edit. The entrypoint regenerates launch arguments on every
        start, and mods are read from a bind mount, so a plain restart is enough --
        unless the ports or mounts moved, which are baked in at create time."""
        container = self.find(instance)
        if container is None:
            self.start(instance, cfg)
            return
        if self._stale(container, instance, cfg):
            self.create(instance, cfg, recreate=True)
            self.start(instance, cfg)
            return
        try:
            container.restart(timeout=30)
        except APIError as exc:
            raise DockerError(_explain(exc)) from exc

    def remove(self, instance: Instance) -> None:
        container = self.find(instance)
        if container is None:
            return
        try:
            container.remove(force=True)
        except APIError as exc:
            raise DockerError(_explain(exc)) from exc

    def needs_recreate(self, instance: Instance, cfg: dict) -> bool:
        container = self.find(instance)
        return container is not None and self._stale(container, instance, cfg)

    def _stale(self, container, instance: Instance, cfg: dict) -> bool:
        """Whether the container must be rebuilt rather than merely restarted."""
        host_config = container.attrs.get("HostConfig", {})

        # Mounts are fixed at create time, so a container made before the mods
        # mount existed can never see /mods however often it is restarted.
        binds = {mount.get("Destination")
                 for mount in container.attrs.get("Mounts", [])}
        if MODS_BIND not in binds:
            return True

        running_host_net = host_config.get("NetworkMode") == "host"
        wants_host_net = instance.network_mode == "host"

        if running_host_net != wants_host_net:
            return True  # switching modes always needs a new container
        if wants_host_net:
            # Nothing is published in host mode, so a port edit only needs a
            # restart: the entrypoint regenerates the args and the game rebinds.
            return False

        current = set((host_config.get("PortBindings") or {}).keys())
        wanted = {spec.key for spec in instance.adapter.ports(cfg)}
        return current != wanted

    def host_port_conflicts(self, instance: Instance, cfg: dict) -> list[str]:
        """Ports wanted by this config that another *container* already holds.

        Under host networking Docker no longer refuses to start on a collision --
        the game just fails to bind and carries on half-working -- so the check
        Docker used to do for us has to happen here. This sees any container on
        the daemon, not only managed ones, which is what catches the likes of
        Jenkins on 8080.
        """
        wanted = {spec.key: spec for spec in instance.adapter.ports(cfg)}
        mine = self.container_name(instance)
        problems: list[str] = []

        try:
            containers = self.client.containers.list()
        except APIError:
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

    def tail(self, instance: Instance, lines: int = 200) -> str:
        container = self.find(instance)
        if container is None:
            return "(no container yet — press Start)"
        try:
            return container.logs(tail=lines).decode("utf-8", "replace")
        except APIError as exc:
            return f"(could not read logs: {exc})"

    def follow(self, instance: Instance, tail: int = 200) -> Iterator[str]:
        """Stream log lines for SSE. Ends when the container stops."""
        container = self.find(instance)
        if container is None:
            yield "(no container yet — press Start)"
            return
        try:
            for chunk in container.logs(stream=True, follow=True, tail=tail):
                yield chunk.decode("utf-8", "replace").rstrip("\n")
        except APIError as exc:
            yield f"(log stream ended: {exc})"


def _explain(exc: APIError) -> str:
    """Turn the more common Docker failures into something actionable."""
    message = str(exc)
    if "port is already allocated" in message or "address already in use" in message:
        return (f"{message}\n\nAnother process on the host is already using that "
                "port. Pick a different port, or stop whatever holds it.")
    if "permission denied" in message.lower() and "docker.sock" in message:
        return (f"{message}\n\nThe manager cannot use the Docker socket. Check the "
                "bind mount and the container's group membership.")
    return message
