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

## Modded cars

Upload mods on the **Mods** page. Each one becomes a *package* — a named directory
under `data/mods` — and its cars then appear in every instance's car table, tagged
`mod`. Selecting one and restarting that server is the whole flow.

A mod is normally a `.json` declaring its cars plus a `.kspkg` holding the content,
and **both belong in the server's mods folder**. Upload the whole thing (a zip is
fine) and every file in the package is delivered, whatever its extension and however
deeply the archive nested it — the "copy the inner folder" trap the mod guides warn
about does not apply here.

Plenty of mods circulate as a bare `.kspkg`, because the `.json` is a separate SDK
export. **Upload one anyway**: the manager reads the car out of the packfile and
writes the definition itself, and the package is tagged `auto-generated` on the Mods
page. See [Generating a missing definition](#generating-a-missing-definition).

Installed is not the same as loaded. The store is the menu; each instance gets its
own flat directory of hardlinks to just the packages whose cars it has selected,
and that is what its container mounts:

```
data/
├── mods/                       the store — upload target, one dir per package
│   ├── gt3pack/                gt3pack.json + gt3pack.kspkg
│   └── driftcar/
└── instances/my-server/
    ├── server_launcher.json    selects a gt3pack car
    └── mods/                   generated: hardlinks to gt3pack only
```

So a server loads only the content it allows, and adding a mod does not slow down
every other instance. Which packages are enabled is derived from the car selection
— there is no second list to keep in step.

Restricting the grid works exactly as it does for stock cars: selected cars become
`allowed_cars_list_full`, which the server advertises in its listing and enforces
at handshake. A client picking an unlisted car is refused whether it is modded or
not.

Deleting a package that an instance still selects makes that instance refuse to
start, naming the car. That is deliberate — the alternative is a server
advertising content no client can load.

Mods are read at process start, so changes need a **Restart**. Containers created
before the mods mount existed have to be *recreated*; the edit page says so when
that applies.

### Where they end up

The folder is `<Saved Games>\ACE-Server\mods`, globbed non-recursively for `*.json`
— hence the flat runtime layout. Under Wine that path is inside the prefix, which is
rebuilt with the container, so the entrypoint symlinks the `/mods` bind mount into
it after `wineboot`. Binding straight into the prefix does not work: Docker would
create `/home/wineuser/.wine` as root and break prefix creation.

That the server really reads this folder is not an inference. Put a malformed
`.kspkg` in it and the server aborts on start with `Couldn't read file table from
packfile`; remove it and the same server boots, registers with the backend and runs.

### The two files do different jobs

`AssettoCorsaEVOServer.exe` reads only the **`.kspkg`** from this folder. It never
parses the `.json` — its one JSON path is `ExternalLiveries`, and the car metadata it
works from (`ModdedCarContentData`: `brand`, `display_name`, `year`, `sub_tags`,
`is_ai_drivable`, `is_track_restricted`, `property_1`/`_2`/`_3`) is a protobuf
message carried inside the packfile. This is why a `.json` naming a car that does not
exist starts the server without complaint, while a bad `.kspkg` kills it outright.

The **`.json`** is for the launcher — and so for this manager, which fills the same
role. `ServerLauncher.dll` globs `mods\*.json` and merges what it finds into the car
list beside the stock `cars.json`. It has one car model, so a mod file uses the same
entry shape:

| Key | Type | Notes |
|---|---|---|
| `name` | string | The car id. The only field that matters — it becomes `allowed_cars_list_full` and must match the car in the `.kspkg`. |
| `display_name` | string | Shown in the car table; defaults to `name`. |
| `performance_indicator` | number | Sort/filter only; defaults to 0. |
| `property_1` / `_2` / `_3` | int enum | Road/Race/Track, Modern/Vintage/YoungTimer, ICE/EV/Hybrid. |
| `is_mod`, `is_selected`, `ballast`, `restrictor` | — | Per-server state, written back into `server_launcher.json`. |

Whether a mod file is a bare object or a `{"cars": [...]}` wrapper is not settled by
the binary, so the parser here accepts a bare object, a list, or the wrapper, and
requires only `name`.

### Generating a missing definition

A `.kspkg` is a run of protobuf-serialized assets followed by a file table, and a
modded car carries a `ModdedCarContentData` message. `manager/app/games/kspkg.py`
reads the table to find it — see [Reading the file table](#reading-the-file-table)
below — and falls back to scanning for the message when a packfile has no readable
table. The asset is a bare serialized `ModdedCarContentData`: no header, no footer,
and a real one re-serializes byte-identically. Its field numbers are the schema, read
out of the `LogicScene.proto` descriptor compiled into the SDK's
`AssettoCorsaEVOEditor.exe` — the editor that writes these files — and they are the
whole message, so there is no field the decoder has not seen:

| Field | # | Becomes |
|---|---|---|
| `display_name` | 4 | `display_name` |
| `year` | 5 | `year` |
| `is_track_restricted` | 8 | `is_track_restricted` |
| `is_ai_drivable` | 9 | `is_ai_drivable` |
| `brand` | 10 | `brand` |
| `sub_tags` | 17 | `sub_tags` |
| `sub_categories` | 30 | `sub_categories`, as names |
| `property_1` / `_2` / `_3` | 41-43 | ints, as in `cars.json` — Road/Race/Track, Modern/Vintage/YoungTimer, ICE/EV/Hybrid |

Everything the message carries is written out, not just what the car table needs: the
launcher ignores keys it does not know, so a fuller definition costs nothing.
`sub_categories` are `CarSubCategoryEnum` members resolved to their names, so a car's
`[1, 11, 24, 71]` becomes `["rwd", "front_engine", "estate", "turbo"]`. A number with
no known name is kept as its digits rather than dropped, so a future game build adding
members degrades quietly. The field is a *repeated* enum, so it arrives
either packed or one value per message; both are handled.

### Reading the file table

A packfile ends with a fixed-size index: `0x100`-byte entries naming every asset and
where it lives, ordered by an FNV1A-64 of the lowercased path in **UTF-16LE** bytes
(the game bsearches it), terminated by a zero hash, and obfuscated with a repeating
8-byte XOR key. Two sizes exist — 64 MiB from game build 0.7, 32 MiB before it — and
`read_table` tries both.

A candidate is accepted by **recomputing the first entry's path hash** and checking it
against the one stored beside it. That is a 64-bit agreement, so one entry settles it,
and it avoids leaning on what a path looks like — which matters, because paths vary
more than you would guess. The SDK's own `sdk.kspkg` carries `editor\` and `system\`
trees interleaved with `content\` (the table is hash-ordered, so genuinely
interleaved), and its top-level directory entries are a bare word with no separator at
all. Requiring a `content\` prefix stops the read at entry 3 of 2235.

Reading it turns two inferences into facts:

| | from the table | from a byte scan |
|---|---|---|
| the metadata blob | the `<car>.moddedcarcontent` asset | a signature match that has to be strict enough not to fire on noise |
| mechanical presets | the `<name>.mechanicalcarpreset` assets | a regex over raw bytes |
| car id | the one `content\cars\<id>\` the pack **contains** | every id it **mentions**, borrowed stock content included |
| a 771 MiB mod | **0.04 s**, one car, one preset, one id | 14 s, one car, seven candidate ids |

It also reads assets the scan cannot see at all: an entry may be individually
XOR-obfuscated, in which case the message is not present in the file as plaintext.

The XOR key is `0x9F9721A97D1135C1` on every build so far. If that ever changes, the
key is recovered from the table's own zero padding instead — the index is sized for a
whole game, so a car mod leaves most of it empty, and `0 ^ key == key`.

Only the first 1 MiB block of the table is decrypted for a typical mod, since the
loop stops at the terminator. A pure-Python byte loop over even that is slow enough to
notice, so the XOR is done as a single big-integer operation — about 60x quicker and
byte-identical.

`Scan.indexed` records which path produced a result, which is worth checking before
trusting `car_ids`: exact when true, evidence when false.

**Re-read from packfile** on the Mods page rebuilds a generated definition, keeping
the car id. Worth knowing about because the decoder learns: a definition written by
an older build records less than one written now.

`performance_indicator` is in no packfile at all and starts at 0; it only affects
sorting.

### A car id is a mechanical preset

The one thing worth getting right. A car id is **not** the mod's content folder — it
is a *mechanical preset*, and the ids come from the packfile's
`<name>.mechanicalcarpreset` assets. Three pieces of evidence agree:

- all 97 ids in the game's own `cars.json` end `_mech_<n>` (93 also start `preset_`,
  four start `ks_`, so the suffix is the rule and the prefix is not);
- the field a client sends at handshake is `choosen_car_mech`;
- a server offering the folder name gets **"Wrong car selected"** on joining, while
  the same server offering the preset id lets the player onto the track.

So for a packfile whose content folder is `content\cars\<content_id>\`, the id to
offer is the `<preset_id>` from its `<preset_id>.mechanicalcarpreset` asset, not
`<content_id>`. Both ids exist and both are real — the server logs the connected car
by its *content* id (`connected (true) on car <content_id>`) while allowing it by its
*preset* id — which is exactly why this is easy to get wrong.

One mod can declare several mechanical presets, and each is a separately selectable
car; all of them go into the definition. If a packfile declares none, the id falls
back to the file name and the package is flagged, because that fallback is very
likely to produce "Wrong car selected". Ids can be corrected on the Mods page
(comma-separated for several), which rewrites the definition and re-syncs every
instance.

Any `.json` the mod author shipped wins: a package that has one is never
regenerated, only checked — and if the names it declares are not among the
packfile's mechanical presets, that is flagged too.

## Player count

Each server card shows a live `players / max` count. It comes from the server
itself: the AC EVO server's HTTP port (`HttpPort` in its config) answers `GET /`
with a small status document,

```
{ "clients": 3, "version": 6, "protocol": 8 }
```

and `clients` is the number of connected players. Nothing else on that port
answers -- every other path is a 404. The manager asks only servers that are
running, all at once with a one-second timeout, and stores nothing: like container
status, the number is whatever the server says right now.

Servers use host networking, so from inside the manager's container that port is
on the Docker host, which `docker-compose.yml` maps to `host.docker.internal`.
`GAME_HOST` overrides it. A running server that does not answer shows `? / max`:
it is still starting, or the manager cannot reach the host (check `GAME_HOST`).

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
| `manager/app/main.py` | `create_app()`: wires settings and services into the app. |
| `manager/app/routes/` | HTTP routes, one module per page. Thin by design. |
| `manager/app/services/` | What the routes call: instance lifecycle and validation, mod handling, player counts. |
| `manager/app/web.py` | Rendering, toasts, asset URLs. |
| `manager/app/games/base.py` | The `GameAdapter` seam. |
| `manager/app/games/acevo.py` | Everything AC-EVO-specific, including the player-count probe. |
| `manager/app/steam.py` | steamcmd provisioning, pty runner, Guard handling. |
| `manager/app/mods.py` | The mod store: packages, uploads, hardened extraction. |
| `manager/app/games/kspkg.py` | Reads car metadata out of a packfile. |
| `manager/app/docker_ctl.py` | Container lifecycle and label-based discovery. |
| `manager/app/templates/`, `static/` | The GUI: Jinja templates, one stylesheet, small scripts. |
| `tests/` | Unit, route and browser tests; see [Tests](#tests). |

### Adding a game

Implement the `GameAdapter` protocol in `manager/app/games/`, `register()` it, and
add an image if the game needs a different runtime. The routes, services and
`docker_ctl.py` never import a concrete adapter.

## The GUI

Server-rendered HTML: Jinja templates, [htmx](https://htmx.org) 2.0.4 for requests
that update part of a page, and [Alpine.js](https://alpinejs.dev) 3.17.6 for the
little client state there is (the car table filter, unsaved-changes flag, toasts).
Both are vendored under `static/vendor/`, so there is no build step and nothing is
fetched from a CDN -- the GUI works on a LAN with no internet access.

* Actions (start, stop, save, upload...) post with htmx and swap only what changed;
  the result is a toast. Every form still works as a plain POST without JavaScript.
* The server list polls one endpoint every 5 s for each card's status and player
  count, swapped in out of band so the rest of the card is left alone. Polling
  pauses while the tab is hidden or an action is in flight.
* Logs and steamcmd output stream over server-sent events.
* Static URLs carry a content hash (`app.css?v=...`) and are cached for good;
  pages themselves are `no-store`.

## Debugging a crash

Each server's edit page has a **Debug** card. Both settings are off by default, and
a change applies with Save, then Restart.

| Setting | Effect |
|---|---|
| Crash dump for every exception | Passes `-veh_crashdumps` to the server. Dumps go to `Saved Games\ACE-Server\crashdumps` inside the container. |
| Wine debug output | Sets `WINEDEBUG`. **Errors** is `err+all,fixme-all`; the last choice adds `+seh`, which traces every exception and is very noisy. |

Extra output lands in the container log (the **Logs** page). The log and dumps
survive a restart, but not the container: copy the dumps out before deleting or
recreating a server.

```bash
docker cp "acevo-<id>:/home/wineuser/.wine/drive_c/users/wineuser/Saved Games/ACE-Server/crashdumps" .
```

Expect lag and large logs with everything on, so turn it off once the crash is
caught.

## Tests

Everything runs from a project-local virtualenv that the script creates and keeps
in sync with `requirements-dev.txt` (it also downloads Chromium for Playwright the
first time):

```bash
scripts/test.sh                          # the whole suite, including the browser
scripts/test.sh -m "not browser"         # fast loop, no Chromium
scripts/test.sh tests/browser/test_edit_ui.py --headed --slowmo 300   # watch it
KSPKG=/path/to/mod.kspkg scripts/test.sh tests/test_kspkg.py          # a real packfile
```

No Docker daemon, game install or Steam account is needed. The tests run against:

* `tests/fixtures/game/` -- a miniature dedicated-server install (a few cars and
  tracks, same file shapes as the real one);
* `FakeDocker` (`tests/fakes.py`) -- an in-memory daemon that fails loudly if any
  code path tries to reach a real one;
* `StubGameServer` -- answers like a server's HTTP status port, for player counts;
* `tests/fake_steamcmd/steamcmd.sh` -- prompts for Steam Guard like the real thing.

| Layer | Where | What |
|---|---|---|
| Unit | `tests/test_*.py` | encoder, packfiles, mod store, steamcmd job, helpers |
| Routes | `tests/test_*_routes.py` | every route and error path, in-process |
| Browser | `tests/browser/` | every page in headless Chromium: clicks, swaps, streams, dialogs |
| End to end | `tests/test_steam_e2e.py` | real uvicorn + steamcmd under a pty |
| Real install | `tests/test_real_library.py` | the routes against `STEAM_LIBRARY_DIR`; skipped without it |

If Chromium will not launch for want of system libraries, install them once with
`sudo .venv/bin/playwright install-deps chromium`. Lint with `.venv/bin/ruff check
manager tests`.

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

Freeroam shares none of those session fields. It sends only `freeroam_time_of_day`,
`freeroam_traffic_mode`, `freeroam_traffic_quantity`,
`freeroam_enable_traffic_collisions` and `freeroam_spawn_park`; there is no
`freeroam_duration`. `freeroam_spawn_park` is the spawn's *position* in
`events_freeroam.json`, while the config stores its name, so the encoder needs
`--game-dir` to translate. The names come from the protobuf descriptors in the server
exe and the conversion from `ServerLauncher.dll`.

`acevo_args.py` is copied into both images: after changing it, rerun `./build.sh`,
`docker compose up -d`, and recreate any existing server containers.

## Security

The manager mounts `/var/run/docker.sock`, which is **root-equivalent on the
host**. Keep `MANAGER_BIND=127.0.0.1`, or put a reverse proxy with TLS in front.
Do not expose it to the internet on the strength of the admin password alone.

`data/` holds admin passwords in each instance's config and is gitignored, as is
`.env`.
