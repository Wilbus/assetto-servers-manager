"""Fixtures: a fresh app per test around a temporary data dir, the fixture game
install, an in-memory Docker, a stub game server for player counts and a stand-in
for Steam's website."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.avatars import SteamAvatars
from app.services.players import PlayerProbe
from app.steam import SteamCmd
from fakes import FakeDocker, FakeSteamWeb, StubGameServer
from helpers import login, make_settings


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path)


@pytest.fixture
def docker(settings) -> FakeDocker:
    return FakeDocker(settings)


@pytest.fixture
def players():
    probe = PlayerProbe("127.0.0.1", timeout=1.0)
    yield probe
    probe.close()


@pytest.fixture
def steam() -> SteamCmd:
    return SteamCmd()


@pytest.fixture
def game_server():
    """A stub AC EVO HTTP status port. Point an instance's HttpPort at
    `game_server.port` and set `game_server.clients` to move its player count."""
    stub = StubGameServer()
    yield stub
    stub.close()


@pytest.fixture
def steam_web() -> FakeSteamWeb:
    """Steam profiles and avatars: `steam_web.add_player(steam_id)` gives one an
    avatar. Anyone else's lookup fails as if offline."""
    return FakeSteamWeb()


@pytest.fixture
def avatars(steam_web) -> SteamAvatars:
    return SteamAvatars(steam_web)


@pytest.fixture
def app(settings, docker, steam, players, avatars):
    return create_app(settings, docker=docker, steam=steam, players=players,
                      avatars=avatars)


@pytest.fixture
def services(app):
    return app.state.services


@pytest.fixture
def anon(app):
    with TestClient(app, follow_redirects=False) as client:
        yield client


@pytest.fixture
def client(app):
    with TestClient(app, follow_redirects=False) as client:
        login(client)
        yield client


def make_instance(services, name: str = "Test Server", *, port: int = 9700,
                  http_port: int | None = None):
    """A saved, valid instance on its own ports."""
    instance = services.store.create(name=name, game="acevo")
    cfg = services.store.load_config(instance)
    cfg["Server"].update(TcpPort=port, UdpPort=port,
                         HttpPort=http_port if http_port is not None else port + 1000)
    services.store.save_config(instance, cfg)
    return instance


@pytest.fixture
def new_instance(services):
    """Factory fixture: new_instance("Name", port=..., http_port=...)."""
    def factory(name: str = "Test Server", **kwargs):
        return make_instance(services, name, **kwargs)
    return factory
