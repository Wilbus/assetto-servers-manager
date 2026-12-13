"""Steam avatars for the Players list, fetched by the manager and served from it.

The server log gives each driver's Steam ID but not their avatar, so the avatar's
URL is looked up from one of two places:

* with `STEAM_API_KEY`, the Web API's `ISteamUser/GetPlayerSummaries`: official,
  100,000 calls a day per key;
* without one, Steam's public profile document
  (`steamcommunity.com/profiles/<id>?xml=1`), which Steam rate-limits per IP.

Both name the avatar of a private profile too. A refused key does not fall back to
the profile page: that would hide the mistake and lean on the very limit the key
avoids.

The manager fetches the avatar rather than the browser, which could not read either
answer anyway (Steam sends no CORS headers). It also means a browser never contacts
Steam, and one on a LAN with no internet access still gets avatars as long as the
manager has it.

Kept in memory only, like everything else about a running server: a restart
fetches again. A failure (no internet, Steam down, an unknown ID) is remembered
too, for less time, so an offline manager does not wait on Steam for every row of
every refresh. When Steam says to stop (429, or 403 to a key), every lookup pauses,
so retries do not prolong the block. The route shows a placeholder meanwhile.

The key travels in the URL, as the Web API requires, so no URL and no exception
that carries one is ever logged.
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

log = logging.getLogger(__name__)

# A SteamID64 of an individual account: universe 1, type 1, instance 1.
_STEAM_ID = re.compile(r"7656119\d{10}")
PROFILE_XML = "https://steamcommunity.com/profiles/{}?xml=1"
PLAYER_SUMMARIES = "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/"
# 64 x 64. The small one is 32 x 32, which is blurry on a high-DPI screen even at
# 24 px. The XML calls it avatarMedium, the Web API avatarmedium.
_AVATAR = re.compile(
    r"<avatarMedium>\s*<!\[CDATA\[\s*(\S+?)\s*\]\]>\s*</avatarMedium>")
# Avatars are a few KB; a profile document about 1 KB.
MAX_BYTES = 512 * 1024
# Raster only: an SVG served from the manager's own origin could carry script.
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})

# How long every lookup stops for when Steam says to stop.
RATE_LIMITED_PAUSE = 600.0   # a 429 with no usable Retry-After
KEY_REFUSED_PAUSE = 3600.0   # a 403 to the key: retrying will not help
MAX_PAUSE = 3600.0           # the most a Retry-After is honoured for


def is_steam_id(value: str) -> bool:
    return _STEAM_ID.fullmatch(value) is not None


@dataclass(frozen=True)
class Avatar:
    body: bytes
    content_type: str


# url -> (body, content type). Raises OSError for anything short of a 200: for an
# HTTP error status, urllib.error.HTTPError, whose .code says which.
Fetch = Callable[[str], tuple[bytes, str]]


def http_get(url: str, timeout: float = 3.0) -> tuple[bytes, str]:
    """GET a URL, refusing anything over MAX_BYTES."""
    request = urllib.request.Request(url, headers={"User-Agent": "game-server-manager"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            # Not naming the URL: a Web API one carries the key.
            raise OSError(f"response larger than {MAX_BYTES} bytes")
        return body, response.headers.get_content_type()


def _is_steam_cdn(url: str) -> bool:
    """Whether a URL is on Steam's avatar CDN. Steam's answer names the image, so
    this stops a bad answer pointing the manager anywhere else."""
    parts = urlsplit(url)
    return parts.scheme == "https" and (parts.hostname or "").endswith(".steamstatic.com")


def _retry_after(error: urllib.error.HTTPError) -> float | None:
    """A Retry-After given in seconds, kept between a minute and MAX_PAUSE."""
    value = (error.headers or {}).get("Retry-After", "")
    if not value.strip().isdigit():
        return None  # absent, or an HTTP date: use the default
    return min(max(float(value), 60.0), MAX_PAUSE)


class SteamAvatars:
    def __init__(self, fetch: Fetch = http_get, *, api_key: str = "",
                 ttl: float = 3600, failure_ttl: float = 300,
                 max_entries: int = 1000,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._fetch = fetch
        self.api_key = api_key
        self.ttl = ttl
        self.failure_ttl = failure_ttl
        self._max = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        # steam_id -> (expires, avatar or None for "none to be had right now")
        self._cache: OrderedDict[str, tuple[float, Avatar | None]] = OrderedDict()
        self._paused_until = 0.0

    def get(self, steam_id: str) -> Avatar | None:
        """The player's avatar, or None when it cannot be had right now.

        Two requests for the same uncached ID at once may both fetch it: harmless,
        and simpler than making one wait on the other.
        """
        if not is_steam_id(steam_id):
            raise ValueError(f"not a SteamID64: {steam_id!r}")
        now = self._clock()
        with self._lock:
            cached = self._cache.get(steam_id)
            if cached is not None and cached[0] > now:
                self._cache.move_to_end(steam_id)
                return cached[1]
            if self._paused_until > now:
                return None  # Steam said to stop; not cached, so asked after
        avatar = self._lookup(steam_id)
        expires = self._clock() + (self.ttl if avatar else self.failure_ttl)
        with self._lock:
            self._cache[steam_id] = (expires, avatar)
            self._cache.move_to_end(steam_id)
            while len(self._cache) > self._max:
                self._cache.popitem(last=False)
        return avatar

    def _lookup(self, steam_id: str) -> Avatar | None:
        try:
            url = self._avatar_url(steam_id)
        except urllib.error.HTTPError as error:
            # Only the lookup's refusals can pause: a CDN may 403 a missing image,
            # which says nothing about the key.
            self._told_to_stop(error)
            return None
        except (OSError, ValueError, http.client.HTTPException):
            return None  # offline, Steam unreachable, timed out, too large
        if url is None or not _is_steam_cdn(url):
            return None  # no such profile, or not an answer we know
        try:
            body, content_type = self._fetch(url)
        except (OSError, ValueError, http.client.HTTPException):
            return None
        if content_type not in IMAGE_TYPES or not body:
            return None
        return Avatar(body, content_type)

    def _avatar_url(self, steam_id: str) -> str | None:
        if not self.api_key:
            profile, _ = self._fetch(PROFILE_XML.format(steam_id))
            found = _AVATAR.search(profile.decode("utf-8", "replace"))
            return found.group(1) if found else None
        query = urlencode({"key": self.api_key, "steamids": steam_id})
        body, _ = self._fetch(f"{PLAYER_SUMMARIES}?{query}")
        try:
            players = json.loads(body)["response"]["players"]
        except (KeyError, TypeError):
            return None
        for player in players if isinstance(players, list) else ():
            # An ID Steam does not know is simply left out of the list.
            if isinstance(player, dict) and player.get("steamid") == steam_id:
                url = player.get("avatarmedium")
                return url if isinstance(url, str) else None
        return None

    def _told_to_stop(self, error: urllib.error.HTTPError) -> None:
        """Pause every lookup if Steam refused for a reason retrying will not fix
        soon: rate limiting, or a refused key. Warns once per pause."""
        if error.code == 429:
            seconds = _retry_after(error) or RATE_LIMITED_PAUSE
            reason = "Steam is rate-limiting avatar lookups (HTTP 429)"
        elif error.code == 403 and self.api_key:
            seconds = KEY_REFUSED_PAUSE
            reason = "Steam refused STEAM_API_KEY (HTTP 403); check the key in .env"
        else:
            return  # some other refusal: it fails just this player
        with self._lock:
            now = self._clock()
            already = self._paused_until > now
            self._paused_until = max(self._paused_until, now + seconds)
        if not already:
            log.warning("%s; avatars paused for %d min", reason, round(seconds / 60))
