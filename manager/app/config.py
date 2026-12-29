"""Process configuration, all from the environment.

The one subtlety here is host-vs-container paths. The manager creates *sibling*
containers on the host's Docker daemon, so every bind mount it declares must use a
path as the host sees it -- while the manager's own reads go through its own mounts.
Both views are kept side by side rather than derived from each other.
"""

from __future__ import annotations

import os
import secrets
import socket
from dataclasses import dataclass, field
from pathlib import Path

# What build.sh tags the per-server images as.
DEFAULT_SERVER_IMAGE = "acevo-server:latest"
DEFAULT_AC_SERVER_IMAGE = "ac-server:latest"


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"required environment variable {name} is not set")
    return value


def _flag(name: str) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if value not in ("", "0", "false", "no", "1", "true", "yes"):
        # A typo must not silently leave the block off.
        raise RuntimeError(f"{name} must be yes or no, not {value!r}")
    return value in ("1", "true", "yes")


def default_gateway(routes: Path = Path("/proc/net/route")) -> str:
    """This container's default gateway, from the kernel's IPv4 routing table."""
    for line in routes.read_text().splitlines()[1:]:
        _iface, destination, gateway = line.split()[:3]
        if destination == "00000000":
            # Hex of the address as a little-endian machine holds it.
            return socket.inet_ntoa(bytes.fromhex(gateway)[::-1])
    raise RuntimeError(f"BLOCK_SERVER_CLIENTS is on, but {routes} has no default route")


@dataclass(frozen=True)
class Settings:
    # Manager-side paths (what this process opens).
    data_dir: Path
    library_dir: Path

    # Host-side paths (what gets handed to the Docker daemon as bind sources).
    host_data_dir: str
    host_library_dir: str

    admin_password: str
    session_secret: str
    session_max_age: int

    steam_user: str
    steam_pass: str

    server_image: str          # what each AC EVO server container runs
    container_prefix: str
    # uid the game runs as inside its container; instance dirs are chowned to it so
    # the server can write results. 1010 is docker-wine's wineuser.
    server_uid: int

    # Where this process reaches a game server's own HTTP port (for the player
    # count). Servers publish it on the host, so from inside the manager's container
    # that is the Docker host, which compose maps to host.docker.internal.
    game_host: str = "host.docker.internal"

    # A Steam Web API key, for drivers' avatars in the Players list. Empty means
    # Steam's keyless profile page, which Steam rate-limits per IP. Kept out of
    # repr() so a printed Settings never shows it.
    steam_api_key: str = field(default="", repr=False)

    # A client address to refuse outright, or "" for none. BLOCK_SERVER_CLIENTS
    # sets it to the gateway, which is where game servers' requests come from.
    blocked_client: str = ""

    # The manager's own time zone, and the default a server's scheduled restart
    # falls back to. Server containers stay on UTC whatever this says: the log
    # parser reads their timestamps as UTC.
    tz: str = "UTC"

    ac_server_image: str = DEFAULT_AC_SERVER_IMAGE  # the same, for Assetto Corsa

    @property
    def instances_dir(self) -> Path:
        return self.data_dir / "instances"

    @property
    def mods_dir(self) -> Path:
        """AC EVO's mod store: one directory per mod package.

        This is the *menu*, not what any server loads. Each instance gets its own
        flat subset materialised under its instance directory -- see
        InstanceStore.sync_files.
        """
        return self.data_dir / "mods"

    @property
    def ac_mods_dir(self) -> Path:
        """The same for Assetto Corsa. Apart, because every .json in the other is
        read as an AC EVO car."""
        return self.data_dir / "mods-ac"

    def host_instance_dir(self, instance_id: str) -> str:
        """Bind source for an instance's config directory, as the host sees it."""
        return f"{self.host_data_dir.rstrip('/')}/instances/{instance_id}"

    def host_instance_mods_dir(self, instance_id: str) -> str:
        """Bind source for the mods this instance actually uses."""
        return f"{self.host_instance_dir(instance_id)}/mods"

    def to_local_library(self, library: Path | str) -> Path:
        """A host library path as this process should open it.

        Libraries other than the default are expected to live *under* the mounted
        parent, so this is a prefix swap rather than a lookup table.
        """
        library = str(library).rstrip("/")
        base = self.host_library_dir.rstrip("/")
        if library == base:
            return self.library_dir
        if library.startswith(base + "/"):
            return Path(str(self.library_dir).rstrip("/") + library[len(base):])
        return Path(library)


def load_settings() -> Settings:
    data_dir = Path(_env("DATA_DIR", "/data"))
    library_dir = Path(_env("LIBRARY_DIR", "/library"))

    session_secret = os.environ.get("SESSION_SECRET") or ""
    if not session_secret:
        # Usable out of the box, but every restart invalidates existing sessions.
        session_secret = secrets.token_urlsafe(32)
        print("WARNING: SESSION_SECRET unset, generated an ephemeral one; "
              "logins will not survive a restart")

    return Settings(
        data_dir=data_dir,
        library_dir=library_dir,
        host_data_dir=_env("HOST_DATA_DIR", str(data_dir)),
        host_library_dir=_env("HOST_LIBRARY_DIR", str(library_dir)),
        admin_password=_env("ADMIN_PASSWORD"),
        session_secret=session_secret,
        session_max_age=int(os.environ.get("SESSION_MAX_AGE", "86400")),
        steam_user=os.environ.get("STEAM_USER", ""),
        steam_pass=os.environ.get("STEAM_PASS", ""),
        server_image=os.environ.get("SERVER_IMAGE") or DEFAULT_SERVER_IMAGE,
        container_prefix=os.environ.get("CONTAINER_PREFIX", "acevo"),
        server_uid=int(os.environ.get("SERVER_UID", "1010")),
        game_host=os.environ.get("GAME_HOST", "host.docker.internal"),
        steam_api_key=os.environ.get("STEAM_API_KEY", "").strip(),
        blocked_client=default_gateway() if _flag("BLOCK_SERVER_CLIENTS") else "",
        tz=os.environ.get("TZ", "").strip() or "UTC",
        ac_server_image=os.environ.get("AC_SERVER_IMAGE") or DEFAULT_AC_SERVER_IMAGE,
    )
