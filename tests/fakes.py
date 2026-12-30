"""Stand-ins for the things tests must not touch: the Docker daemon, real game
servers and Steam's website."""

from __future__ import annotations

import email.message
import json
import re
import struct
import threading
import urllib.error
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from docker.errors import ImageNotFound, NotFound

from app.docker_ctl import MISSING, DockerController, DockerError, Status
from app.instances import Instance
from app.services.avatars import PLAYER_SUMMARIES


@dataclass
class FakeContainer:
    state: str = "created"          # created | running | exited
    exit_code: int = 0
    starts: int = 0


class FakeFollower:
    """What DockerController.follow returns: iterable lines plus close().

    With `live` (the container was running), it behaves like a real follow: after
    the lines it blocks until closed, or until the container stops.
    """

    def __init__(self, lines: list[str], live: bool = False) -> None:
        self.lines = lines
        self.live = live
        self.closed = threading.Event()

    def __iter__(self):
        yield from self.lines
        if self.live:
            self.closed.wait()

    def close(self) -> None:
        self.closed.set()


# When fake container runs start: run N started N seconds after this.
FAKE_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)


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
        # Actions that fail every time, for a thing that must stay broken.
        self.fail_every: dict[str, str] = {}
        self.taken_ports: dict[str, str] = {}   # "9700/udp" -> container name
        self.stale: str | None = None           # needs_recreate's reason, if any
        # Every follow() handed out: (instance id, since, follower).
        self.followers: list[tuple[str, datetime | None, FakeFollower]] = []
        # Every announce() received: (instance id, line).
        self.announced: list[tuple[str, str]] = []

    @property
    def client(self):  # noqa: D401 - poison, not a property anyone should read
        raise AssertionError("FakeDocker must never reach the Docker daemon")

    # -- helpers for tests ----------------------------------------------------

    def set_state(self, instance: Instance, state: str, exit_code: int = 0):
        self.containers[self.container_name(instance)] = FakeContainer(
            state=state, exit_code=exit_code)
        return self.containers[self.container_name(instance)]

    def _check(self, action: str) -> None:
        if self.down:
            raise DockerError("Cannot reach the Docker daemon (fake)")
        if action in self.fail_next:
            raise DockerError(self.fail_next.pop(action))
        if action in self.fail_every:
            raise DockerError(self.fail_every[action])

    # -- inspection -----------------------------------------------------------

    def _status(self, container: FakeContainer | None) -> Status:
        if container is None:
            return MISSING
        running = container.state == "running"
        return Status(exists=True, state=container.state, health=None,
                      started_at=FAKE_EPOCH + timedelta(seconds=container.starts)
                      if running else None,
                      exit_code=container.exit_code if container.state == "exited" else 0,
                      container_id="fake")

    def statuses(self) -> dict[str, Status]:
        self._check("statuses")
        return {name: self._status(c) for name, c in self.containers.items()}

    def status(self, instance: Instance) -> Status:
        self._check("status")
        return self._status(self.containers.get(self.container_name(instance)))

    def needs_recreate(self, instance: Instance) -> str | None:
        self._check("needs_recreate")
        exists = self.container_name(instance) in self.containers
        return self.stale if exists else None

    def host_port_conflicts(self, instance: Instance, cfg: dict) -> list[str]:
        self._check("host_port_conflicts")
        mine = self.container_name(instance)
        return [f"Port {spec.key} is already published by container {owner!r}"
                for spec in instance.adapter.ports(cfg)
                if (owner := self.taken_ports.get(spec.key)) and owner != mine]

    # -- lifecycle ------------------------------------------------------------

    def create(self, instance: Instance, recreate: bool = False):
        self._check("create")
        self.calls.append(("create", instance.id))
        return self.containers.setdefault(self.container_name(instance),
                                          FakeContainer())

    def start(self, instance: Instance) -> None:
        self._check("start")
        container = self.create(instance)
        self.calls.append(("start", instance.id))
        container.state, container.exit_code = "running", 0
        container.starts += 1

    def stop(self, instance: Instance) -> None:
        self._check("stop")
        self.calls.append(("stop", instance.id))
        if (container := self.containers.get(self.container_name(instance))):
            container.state, container.exit_code = "exited", 0
        self._end_follows(instance)

    def restart(self, instance: Instance) -> None:
        self._check("restart")
        self.calls.append(("restart", instance.id))
        self._end_follows(instance)
        self.start(instance)

    def remove(self, instance: Instance) -> None:
        self._check("remove")
        self.calls.append(("remove", instance.id))
        self.containers.pop(self.container_name(instance), None)
        self._end_follows(instance)

    def announce(self, instance: Instance, line: str) -> None:
        self._check("announce")
        self.calls.append(("announce", instance.id))
        self.announced.append((instance.id, line))

    def follow(self, instance: Instance, tail: int = 200,
               since: datetime | None = None) -> FakeFollower:
        container = self.containers.get(self.container_name(instance))
        follower = FakeFollower(list(self.logs.get(instance.id, [])),
                                live=container is not None and container.state == "running")
        self.followers.append((instance.id, since, follower))
        return follower

    def _end_follows(self, instance: Instance) -> None:
        """A container that stops ends every log stream following it."""
        for instance_id, _since, follower in self.followers:
            if instance_id == instance.id:
                follower.close()


class StubDockerClient:
    """Just enough of docker.DockerClient for DockerController's own logic to run
    against: one list call, create() (captured), and the server image's id."""

    IMAGE = "sha256:current"

    def __init__(self, rows=(), image_id: str | None = IMAGE,
                 networks: dict[str, dict] | None = None) -> None:
        self.rows = rows
        self.image_id = image_id
        self.created: dict = {}
        self.containers = self
        self.images = SimpleNamespace(get=self._image)
        # Network name -> its inspect attrs; create() adds to it.
        self.network_attrs: dict[str, dict] = dict(networks or {})
        self.networks = SimpleNamespace(get=self._network,
                                        create=self._create_network)

    def list(self, all=False, sparse=False, filters=None):
        assert all and sparse, "statuses() must be one cheap list call"
        # As the daemon does: a regular expression, searched for in the full name.
        assert filters and "name" in filters, "unfiltered, the daemon lists the host"
        return [SimpleNamespace(attrs=row) for row in self.rows
                if any(re.search(filters["name"], name) for name in row["Names"])]

    def get(self, name):
        raise NotFound(name)

    def create(self, **kwargs):
        self.created = kwargs
        return SimpleNamespace(**kwargs)

    def _network(self, name):
        if name not in self.network_attrs:
            raise NotFound(name)
        return SimpleNamespace(attrs=self.network_attrs[name])

    def _create_network(self, name, driver=None, options=None, labels=None):
        assert name not in self.network_attrs, "networks are created once"
        self.network_attrs[name] = {"Name": name, "Driver": driver,
                                    "Options": options or {},
                                    "Labels": labels or {}}
        return self._network(name)

    def _image(self, _name):
        if self.image_id is None:
            raise ImageNotFound("no such image")
        return SimpleNamespace(id=self.image_id)


class StubGameServer:
    """What a server answers on its HTTP port: AC EVO's GET / -> status JSON, or
    AssettoServer's with path="/INFO"."""

    def __init__(self, clients: int = 0, path: str = "/") -> None:
        self.clients = clients
        self.body: bytes | None = None   # override the whole response body
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server's naming
                if self.path != path:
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


def png(size: int = 4, rgb: tuple[int, int, int] = (200, 60, 60)) -> bytes:
    """A real, solid-colour PNG, so a browser can decode it."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))
    rows = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def profile_xml(steam_id: str, avatar_url: str) -> bytes:
    """Steam's public profile document, in the shape it really has (trimmed)."""
    icon = avatar_url.replace("_medium", "")
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?><profile>
\t<steamID64>{steam_id}</steamID64>
\t<steamID><![CDATA[Somebody]]></steamID>
\t<privacyState>friendsonly</privacyState>
\t<avatarIcon><![CDATA[{icon}]]></avatarIcon>
\t<avatarMedium><![CDATA[{avatar_url}]]></avatarMedium>
\t<avatarFull><![CDATA[{avatar_url.replace("_medium", "_full")}]]></avatarFull>
</profile>""".encode()


NO_PROFILE = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><response>'
              b"<error><![CDATA[The specified profile could not be found.]]></error>"
              b"</response>")


# The only key the fake Web API accepts.
API_KEY = "test-api-key-0123456789abcdef"


class FakeSteamWeb:
    """steamcommunity.com, the Web API's GetPlayerSummaries and Steam's avatar CDN,
    as the avatar service's fetch.

    Answers only what it has been given and refuses the rest as an offline manager
    would, so nothing reaches the real Steam. Records every request. The Web API
    accepts only API_KEY, and answers a 403 to any other, as Steam does; a test can
    script one exact answer through `pages`.
    """

    def __init__(self) -> None:
        self.pages: dict[str, tuple[bytes, str]] = {}
        self.avatars: dict[str, str] = {}   # steam_id -> avatar URL, for the Web API
        self.requests: list[str] = []
        # Refuse every profile and Web API request with this status, as Steam does
        # when it rate-limits (429). The CDN still answers.
        self.fail_with: int | None = None
        self.retry_after: str | None = None
        self.refused: dict[str, int] = {}  # url -> the HTTP error it gets

    def add_player(self, steam_id: str, image: bytes | None = None,
                   content_type: str = "image/png") -> str:
        """Give a player a profile and an avatar; returns the avatar's URL."""
        url = f"https://avatars.fastly.steamstatic.com/{steam_id:0>40}_medium.jpg"
        self.pages[f"https://steamcommunity.com/profiles/{steam_id}?xml=1"] = (
            profile_xml(steam_id, url), "text/xml")
        self.pages[url] = (png() if image is None else image, content_type)
        self.avatars[steam_id] = url
        return url

    def __call__(self, url: str) -> tuple[bytes, str]:
        self.requests.append(url)
        parts = urlsplit(url)
        if self.fail_with and parts.hostname in ("steamcommunity.com",
                                                 "api.steampowered.com"):
            raise self._error(url, self.fail_with)
        if url in self.refused:
            raise self._error(url, self.refused[url])
        if url.startswith(PLAYER_SUMMARIES + "?") and url not in self.pages:
            return self._player_summaries(url, parse_qs(parts.query))
        try:
            return self.pages[url]
        except KeyError:
            raise OSError(f"no network in tests: {url}") from None

    def _player_summaries(self, url: str, query: dict[str, list[str]]):
        if query.get("key") != [API_KEY]:
            raise self._error(url, 403)
        players = []
        for steam_id in query.get("steamids", [""])[0].split(","):
            if steam_id in self.avatars:  # Steam leaves unknown IDs out
                medium = self.avatars[steam_id]
                players.append({
                    "steamid": steam_id, "personaname": "Somebody",
                    "communityvisibilitystate": 3, "profilestate": 1,
                    "avatar": medium.replace("_medium", ""), "avatarmedium": medium,
                    "avatarfull": medium.replace("_medium", "_full"),
                })
        return (json.dumps({"response": {"players": players}}).encode(),
                "application/json")

    def _error(self, url: str, code: int) -> urllib.error.HTTPError:
        headers = email.message.Message()
        if self.retry_after is not None:
            headers["Retry-After"] = self.retry_after
        return urllib.error.HTTPError(url, code, "refused", headers, None)
