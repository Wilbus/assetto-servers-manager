# Steam Game Server Host

A self-hosted control plane for Windows-only Steam dedicated servers running under
Wine. A password-protected web GUI creates, edits, starts, stops and removes
servers; each server runs in its own container.

Assetto Corsa EVO is the first game, behind a `GameAdapter` seam so adding another
is a new module rather than a rewrite.

## How it fits together

```
acevo-manager  (the only long-running service)
├── web GUI + REST-ish routes            :8080
├── steamcmd  (subprocess, under a pty)  → installs into the Steam library
└── Docker socket
    ├── acevo-<instance-a>   wine AssettoCorsaEVOServer.exe   9700/8081
    ├── acevo-<instance-b>   wine AssettoCorsaEVOServer.exe   9701/8082
    └── ...                  one container per server
```

Two rules explain most of the design:

**Config lives on disk, runtime state lives in Docker.** Each instance is a
directory under `data/instances/<id>/`. Nothing caches which servers are running —
that is queried from the daemon by label (`acevo.instance=<id>`). Restarting or
crashing the manager therefore does not disturb running servers, and the UI picks
them straight back up.

**Launch arguments are regenerated at container start.** The AC EVO server takes
its whole configuration as two deflate+base64 blobs on the command line. The
container entrypoint rebuilds them from the mounted `server_launcher.json` every
time it starts, so applying a config edit is a plain `docker restart`. Only a port
change needs a container recreate, and the UI says so when that happens.

## Setup

```bash
cp .env.example .env      # set ADMIN_PASSWORD, SESSION_SECRET, STEAM_*, STEAM_LIBRARY_DIR
./build.sh                # docker-wine → acevo-server → acevo-manager
docker compose up -d
```

Then open the GUI (`http://127.0.0.1:8080` by default), and use **Steam → Install**
if the game is not already in your library.

### The Steam library

`STEAM_LIBRARY_DIR` is any host directory, on any disk — it is expected to live
wherever you have room, not inside this repo. A library is self-contained:

```
<library>/
├── steamcmd/                              downloaded on first use
├── steamcmd-home/                         sentry file — Steam Guard asked once
└── steamapps/common/<game>/                the game itself
```

Pointing it at an empty directory is a supported cold start. It is mounted
**read-write** into the manager (which owns installs) and **read-only** into every
server container.

An instance may override the library via `steam_library` in its `instance.json`,
which is how you run two servers on different game builds. Keep such libraries
*under* `STEAM_LIBRARY_DIR` so the manager can still read their car and track lists.

### Steam Guard

The AC EVO dedicated server is licence-gated, so anonymous login does not work —
you need an account that owns it (use a dedicated one, not your main).

`Steam Guard code:` is a prompt written to steamcmd's terminal, not a command-line
flag, which is why the manager runs steamcmd as a subprocess under a pty rather
than in a spawned container. When the prompt appears, a code box appears on the
Steam page. The sentry file persists in the library, so this is asked once per
library rather than once per run.

## Ports

### The UDP port must be reachable from the internet

This is the failure you are most likely to hit, and it does not look like a
networking problem. Shortly after a server registers, the AC EVO backend **probes
its UDP port from outside** and, if the probe fails, sends a shutdown command. The
server then aborts with a crash dump:

```
[network] [error] Backend controlled shutdown: Server can't be reached by UDP
messages, please check firewall and port forwarding
[crash] [error] ****** CRASH DETECTED ******
```

The server starts, logs `Listening to UDP <port>`, and dies ~2 seconds later, so it
reads like a game bug rather than a missing router rule. If you see this, forward
that **UDP** port to this host and open it in the host firewall. A server on a port
your router does not forward will never stay up.

### No port remapping

Ports are published **1:1** (`-p 9700:9700/udp`, never `-p 9701:9700/udp`). The
server advertises the port it was configured with, so a remapped container fails
the backend's UDP probe for exactly the reason above, even though the port is open.

The manager rejects a config whose ports collide with another instance, but it
cannot see ports held by unrelated processes on the host; those surface as a Docker
"port is already allocated" error on start.

## Layout

| Path | What |
|---|---|
| `shared/acevo_args.py` | `server_launcher.json` → the two launch blobs. Copied into both images. |
| `images/acevo-server/` | The per-server image: Wine + the launch wrapper. No steamcmd. |
| `manager/app/games/base.py` | The `GameAdapter` seam. |
| `manager/app/games/acevo.py` | Everything AC-EVO-specific. |
| `manager/app/steam.py` | steamcmd provisioning, pty runner, Guard handling. |
| `manager/app/docker_ctl.py` | Container lifecycle and label-based discovery. |
| `tests/` | Encoder regression against known-good launcher output. |

### Adding a game

Implement the `GameAdapter` protocol in `manager/app/games/`, `register()` it, and
add an image if the game needs a different runtime. `main.py` and `docker_ctl.py`
never import a concrete adapter.

## Tests

```bash
python3 tests/test_acevo_args.py          # encoder, no dependencies
STEAM_LIBRARY_DIR=... python3 tests/smoke_manager.py   # routes + validation
```

`tests/fixtures/known_good_cmdline.txt` holds blobs produced by the real
ServerLauncher.exe. It is the only ground truth for the wire format, so the encoder
must keep reproducing it byte for byte — any change that breaks this test has
broken the launch path, whatever else it seems to do.

The other encoder tests guard field names that were wrong in the original script
and only surfaced by crashing a live server. The season definition is a protobuf
message, and an unknown field is fatal, not ignored:

| Correct | Wrong, and why it matters |
|---|---|
| `qualify_*` | `qualifying_*` → `Cannot find field`, then a crash on start |
| `race_duration` + `race_duration_type` | `race_laps` does not exist |
| `GameModeType_RACE_WEEKEND` | `GameModeType_RACE` is not in the enum |

All three were verified against the literals in `AssettoCorsaEVOServer.exe`, and a
race-weekend server was booted end to end to confirm
`BuildSeasonDefinitionRequest pasted`.

## Security

The manager mounts `/var/run/docker.sock`, which is **root-equivalent on the
host**. Keep `MANAGER_BIND=127.0.0.1`, or put a reverse proxy with TLS in front.
Do not expose it to the internet on the strength of the admin password alone.

`data/` holds admin passwords in each instance's config and is gitignored, as is
`.env`.
