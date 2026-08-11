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
            if not recreate:
                return existing
            if existing.status == "running":
                existing.stop(timeout=30)
            existing.remove(force=True)

        host_game_dir = self.store.host_game_dir(instance)
        ports = {}
        for spec in adapter.ports(cfg):
            # 1:1 mapping: the server advertises its own port, so remapping breaks it.
            ports[f"{spec.port}/{spec.protocol}"] = spec.port

        try:
            return self.client.containers.create(
                image=adapter.image,
                name=self.container_name(instance),
                detach=True,
                environment=adapter.container_env(cfg, host_game_dir),
                ports=ports,
                volumes={
                    self.store.host_library(instance): {
                        "bind": self.store.host_library(instance), "mode": "ro"},
                    self.settings.host_instance_dir(instance.id): {
                        "bind": "/config", "mode": "rw"},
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
        container = self.find(instance) or self.create(instance, cfg)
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
        start, so a plain restart is enough -- unless the ports moved, which is
        baked into the container at create time."""
        container = self.find(instance)
        if container is None:
            self.start(instance, cfg)
            return
        if self._ports_changed(container, instance, cfg):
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
        return container is not None and self._ports_changed(container, instance, cfg)

    def _ports_changed(self, container, instance: Instance, cfg: dict) -> bool:
        current = set(
            (container.attrs.get("HostConfig", {}).get("PortBindings") or {}).keys())
        wanted = {spec.key for spec in instance.adapter.ports(cfg)}
        return current != wanted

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
