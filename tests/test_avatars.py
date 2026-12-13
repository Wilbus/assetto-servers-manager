"""Steam avatars beside each driver: looked up by the manager, cached, and a
placeholder whenever Steam cannot be reached."""

from __future__ import annotations

import json
import logging

import pytest

from app.main import build_services
from app.routes.steam import AVATAR_PLACEHOLDER
from app.services.avatars import (
    MAX_BYTES,
    PLAYER_SUMMARIES,
    SteamAvatars,
    http_get,
    is_steam_id,
)
from fakes import (
    API_KEY,
    NO_PROFILE,
    FakeDocker,
    FakeSteamWeb,
    StubGameServer,
    png,
    profile_xml,
)
from helpers import AVA, CAR_A, SAM, join_line, make_settings, wait_for

PROFILE = f"https://steamcommunity.com/profiles/{AVA}?xml=1"
LOGGER = "app.services.avatars"


def api_url(steam_id: str, key: str = API_KEY) -> str:
    return f"{PLAYER_SUMMARIES}?key={key}&steamids={steam_id}"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def web() -> FakeSteamWeb:
    return FakeSteamWeb()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def service(web, clock) -> SteamAvatars:
    # Not "avatars": that is the app's, which the route tests below use.
    return SteamAvatars(web, ttl=3600, failure_ttl=300, clock=clock)


# -- the service --------------------------------------------------------------- #


def test_reads_the_medium_avatar_from_the_profile(service, web) -> None:
    image = web.add_player(AVA)
    found = service.get(AVA)
    assert found is not None
    assert (found.body, found.content_type) == (png(), "image/png")
    assert web.requests == [PROFILE, image]
    assert image.endswith("_medium.jpg")


def test_keeps_an_avatar_until_it_expires(service, web, clock) -> None:
    web.add_player(AVA)
    service.get(AVA)
    clock.now += 3599
    assert service.get(AVA) is not None
    assert len(web.requests) == 2  # from memory
    clock.now += 2
    service.get(AVA)
    assert len(web.requests) == 4  # asked Steam again


def test_offline_is_none_and_not_retried_at_once(service, web, clock) -> None:
    assert service.get(AVA) is None
    assert web.requests == [PROFILE]
    clock.now += 299
    assert service.get(AVA) is None
    assert web.requests == [PROFILE]
    # Back online: picked up once the failure expires.
    web.add_player(AVA)
    clock.now += 2
    assert service.get(AVA) is not None


def test_unknown_profile_is_none(service, web) -> None:
    web.pages[PROFILE] = (NO_PROFILE, "text/xml")
    assert service.get(AVA) is None
    assert web.requests == [PROFILE]


@pytest.mark.parametrize("url", [
    "http://avatars.fastly.steamstatic.com/abc_medium.jpg",  # not https
    "https://169.254.169.254/latest/meta-data",
    "https://steamstatic.com.example.net/abc_medium.jpg",
    "https://localhost/abc_medium.jpg",
])
def test_only_fetches_images_from_steams_cdn(service, web, url) -> None:
    web.pages[PROFILE] = (profile_xml(AVA, url), "text/xml")
    web.pages[url] = (png(), "image/png")
    assert service.get(AVA) is None
    assert web.requests == [PROFILE]


@pytest.mark.parametrize("body, content_type", [
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>", "image/svg+xml"),
    (b"<html>", "text/html"),
    (b"", "image/jpeg"),
])
def test_refuses_anything_but_a_raster_image(service, web, body, content_type) -> None:
    web.add_player(AVA, image=body, content_type=content_type)
    assert service.get(AVA) is None


def test_refuses_what_is_not_a_steam_id(service, web) -> None:
    for bad in ("", "123", "76561198000000001/../x", "7656119800000000a",
                "76561198000000001 ", "86561198000000001"):
        assert not is_steam_id(bad)
        with pytest.raises(ValueError):
            service.get(bad)
    assert web.requests == []


def test_forgets_the_least_recently_used(web, clock) -> None:
    service = SteamAvatars(web, max_entries=2, clock=clock)
    for steam_id in (AVA, SAM, AVA):
        web.add_player(steam_id)
        service.get(steam_id)
    third = "76561198000000009"
    web.add_player(third)
    service.get(third)  # SAM was used least recently, so it goes
    web.requests.clear()
    service.get(AVA)
    assert web.requests == []
    service.get(SAM)
    assert len(web.requests) == 2


def test_http_get_refuses_a_large_body() -> None:
    server = StubGameServer()
    try:
        server.body = b"x" * 10
        assert http_get(f"http://127.0.0.1:{server.port}/") == (b"x" * 10, "text/html")
        server.body = b"x" * (MAX_BYTES + 1)
        with pytest.raises(OSError, match="larger than") as refused:
            http_get(f"http://127.0.0.1:{server.port}/")
        # The URL stays out of the message: a Web API one carries the key.
        assert str(server.port) not in str(refused.value)
    finally:
        server.close()


# -- with a Web API key ---------------------------------------------------------- #


@pytest.fixture
def keyed(web, clock) -> SteamAvatars:
    return SteamAvatars(web, api_key=API_KEY, clock=clock)


def test_with_a_key_asks_the_web_api(keyed, web) -> None:
    image = web.add_player(AVA)
    found = keyed.get(AVA)
    assert found is not None and found.body == png()
    assert web.requests == [api_url(AVA), image]  # never steamcommunity.com


def test_with_a_key_an_unknown_player_is_none(keyed, web) -> None:
    assert keyed.get(AVA) is None
    assert web.requests == [api_url(AVA)]


@pytest.mark.parametrize("answer", [
    # About someone else: not this player's avatar.
    {"response": {"players": [{"steamid": AVA, "avatarmedium": "{ava}"}]}},
    {"response": {"players": [{"steamid": SAM}]}},
    {"response": {"players": "nope"}},
    {"response": {}},
    [],
    "not an object",
], ids=["someone else", "no avatar", "not a list", "no players", "a list", "a string"])
def test_with_a_key_an_odd_answer_is_none(keyed, web, answer) -> None:
    web.add_player(AVA)
    text = json.dumps(answer).replace("{ava}", web.avatars[AVA])
    web.pages[api_url(SAM)] = (text.encode(), "application/json")
    assert keyed.get(SAM) is None


def test_with_a_key_an_answer_that_is_not_json_is_none(keyed, web) -> None:
    web.pages[api_url(SAM)] = (b"<html>Bad Gateway</html>", "text/html")
    assert keyed.get(SAM) is None


def test_a_refused_key_pauses_every_lookup(web, clock, caplog) -> None:
    service = SteamAvatars(web, api_key="not-the-key", clock=clock)
    web.add_player(AVA)
    web.add_player(SAM)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert service.get(AVA) is None
        assert service.get(SAM) is None  # paused: Steam is not asked
        assert web.requests == [api_url(AVA, "not-the-key")]
        clock.now += 3601
        assert service.get(SAM) is None  # asked again, refused again
        assert len(web.requests) == 2
    warnings = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert len(warnings) == 2  # one per pause, not one per player
    assert "STEAM_API_KEY" in warnings[0] and "60 min" in warnings[0]
    assert "not-the-key" not in caplog.text


def test_a_refused_image_does_not_blame_the_key(keyed, web, caplog) -> None:
    web.add_player(AVA)
    web.refused[web.avatars[AVA]] = 403  # the Web API answered; the CDN refuses
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert keyed.get(AVA) is None
    web.add_player(SAM)
    assert keyed.get(SAM) is not None  # not paused
    assert caplog.records == []


# -- when Steam rate-limits ------------------------------------------------------ #


@pytest.mark.parametrize("key", ["", API_KEY], ids=["profile page", "web api"])
def test_a_rate_limit_pauses_every_lookup(web, clock, caplog, key) -> None:
    service = SteamAvatars(web, api_key=key, clock=clock)
    web.add_player(AVA)
    assert service.get(AVA) is not None
    web.fail_with = 429
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert service.get(SAM) is None
        asked = len(web.requests)
        assert service.get("76561198000000009") is None
        clock.now += 599
        assert service.get("76561198000000009") is None
        assert len(web.requests) == asked  # paused for 10 min
        assert service.get(AVA) is not None  # what is cached still shows
    assert "rate-limiting" in caplog.text and "10 min" in caplog.text
    web.fail_with = None
    web.add_player(SAM)
    clock.now += 2
    assert service.get(SAM) is not None


@pytest.mark.parametrize("retry_after, paused", [
    ("120", 120), ("5", 60), ("86400", 3600),
    ("Wed, 21 Oct 2026 07:28:00 GMT", 600),  # a date: the default
])
def test_retry_after_is_honoured(service, web, clock, retry_after, paused) -> None:
    web.fail_with, web.retry_after = 429, retry_after
    assert service.get(AVA) is None
    web.fail_with = None
    web.add_player(SAM)
    clock.now += paused - 1
    assert service.get(SAM) is None
    clock.now += 2
    assert service.get(SAM) is not None


def test_the_key_comes_from_settings(tmp_path) -> None:
    settings = make_settings(tmp_path, steam_api_key="from-env")
    services = build_services(settings, docker=FakeDocker(settings))
    try:
        assert services.avatars.api_key == "from-env"
        assert "from-env" not in repr(settings)
    finally:
        services.players.close()


# -- the route and the list ----------------------------------------------------- #


def test_route_serves_the_avatar(client, steam_web) -> None:
    steam_web.add_player(AVA)
    r = client.get(f"/steam/avatars/{AVA}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "private, max-age=3600"
    assert r.content == png()


def test_route_serves_a_placeholder_when_offline(client, steam_web) -> None:
    r = client.get(f"/steam/avatars/{AVA}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/svg+xml"
    assert r.headers["cache-control"] == "private, max-age=300"
    assert r.content == AVATAR_PLACEHOLDER
    assert b"<script" not in AVATAR_PLACEHOLDER


def test_route_404s_what_is_not_a_steam_id(client, steam_web) -> None:
    assert client.get("/steam/avatars/12345").status_code == 404
    assert steam_web.requests == []


def test_route_needs_a_login(anon, steam_web) -> None:
    steam_web.add_player(AVA)
    assert anon.get(f"/steam/avatars/{AVA}").status_code == 307
    assert steam_web.requests == []


def test_players_list_shows_each_drivers_avatar(client, services, docker,
                                               game_server, new_instance) -> None:
    instance = new_instance("COTA", http_port=game_server.port)
    docker.logs[instance.id] = [join_line("Ava Racer", AVA, CAR_A)]
    game_server.clients = 1
    docker.set_state(instance, "running")
    services.roster.sync()
    wait_for(lambda: services.roster.snapshot(instance) is not None)
    html = client.get(f"/instances/{instance.id}/players",
                      headers={"HX-Request": "true"}).text
    assert f'src="/steam/avatars/{AVA}"' in html
    assert html.index('data-testid="avatar"') < html.index("Ava Racer")
