"""Stand-ins for the things tests must not touch: the Docker daemon and real
game servers."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.docker_ctl import MISSING, DockerController, DockerError, Status
from app.instances import Instance


@dataclass
class FakeContainer:
    state: str = "created"          # created | running | exited
    exit_code: int = 0
    starts: int = 0


class FakeFollower:
    """What DockerController.follow returns: iterable lines plus close()."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.closed = threading.Event()

    def __iter__(self):
        yield from self.lines

    def close(self) -> None:
        self.closed.set()


class FakeDocker(DockerController):
    """An in-memory daemon. Subclassed so the interface cannot drift, with the
    client poisoned so a method that is not faked fails loudly instead of
    reaching for a real socket."""

    def __init__(self, settings) -> None:
        super().__init__(settings, store=None)
        self.containers: dict[str, FakeContainer] = {}
        self.calls: list[tuple[str, str]] = []
        self.logs: dict[str, list[str]] = {}
        self.down = False                       # daemon unreachable
        self.fail_next: dict[str, str] = {}     # action -> error message, once
        self.taken_ports: dict[str, str] = {}   # "9700/udp" -> container name
        self.stale = False

    @property
    def client(self):  # noqa: D401 - poison, not a property anyone should read
        raise AssertionError("FakeDocker must never reach the Docker daemon")

    # -- helpers for tests ----------------------------------------------------

    def set_state(self, instance: Instance, state: str, exit_code: int = 0) -> None:
        self.containers[self.container_name(instance)] = FakeContainer(
            state=state, exit_code=exit_code)

    def _check(self, action: str) -> None:
        if self.down:
            raise DockerError("Cannot reach the Docker daemon (fake)")
        if action in self.fail_next:
            raise DockerError(self.fail_next.pop(action))

    # -- inspection -----------------------------------------------------------

    def _status(self, container: FakeContainer | None) -> Status:
        if container is None:
            return MISSING
        return Status(exists=True, state=container.state, health=None,
                      started_at=None,
                      exit_code=container.exit_code if container.state == "exited" else 0,
                      container_id="fake")

    def statuses(self) -> dict[str, Status]:
        self._check("statuses")
        return {name: self._status(c) for name, c in self.containers.items()}

    def status(self, instance: Instance) -> Status:
        self._check("status")
        return self._status(self.containers.get(self.container_name(instance)))

    def needs_recreate(self, instance: Instance, cfg: dict) -> bool:
        self._check("needs_recreate")
        return self.stale and self.container_name(instance) in self.containers

    def host_port_conflicts(self, instance: Instance, cfg: dict) -> list[str]:
        self._check("host_port_conflicts")
        mine = self.container_name(instance)
        return [f"Port {spec.key} is already published by container {owner!r}"
                for spec in instance.adapter.ports(cfg)
                if (owner := self.taken_ports.get(spec.key)) and owner != mine]

    # -- lifecycle ------------------------------------------------------------

    def create(self, instance: Instance, cfg: dict, recreate: bool = False):
        self._check("create")
        self.calls.append(("create", instance.id))
        return self.containers.setdefault(self.container_name(instance),
                                          FakeContainer())

    def start(self, instance: Instance, cfg: dict) -> None:
        self._check("start")
        container = self.create(instance, cfg)
        self.calls.append(("start", instance.id))
        container.state, container.exit_code = "running", 0
        container.starts += 1

    def stop(self, instance: Instance) -> None:
        self._check("stop")
        self.calls.append(("stop", instance.id))
        if (container := self.containers.get(self.container_name(instance))):
            container.state, container.exit_code = "exited", 0

    def restart(self, instance: Instance, cfg: dict) -> None:
        self._check("restart")
        self.calls.append(("restart", instance.id))
        self.start(instance, cfg)

    def remove(self, instance: Instance) -> None:
        self._check("remove")
        self.calls.append(("remove", instance.id))
        self.containers.pop(self.container_name(instance), None)

    def follow(self, instance: Instance, tail: int = 200) -> FakeFollower:
        return FakeFollower(list(self.logs.get(instance.id, [])))


class StubGameServer:
    """What an AC EVO server answers on its HTTP port: GET / -> status JSON."""

    def __init__(self, clients: int = 0) -> None:
        self.clients = clients
        self.body: bytes | None = None   # override the whole response body
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server's naming
                if self.path != "/":
                    self.send_response(404)
                    self.end_headers()
                    return
                body = stub.body if stub.body is not None else json.dumps(
                    {"clients": stub.clients, "version": 6, "protocol": 8},
                    indent="\t").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")  # as the game does
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        daemon=True, name="stub-game-server")
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
