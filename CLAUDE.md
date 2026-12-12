# Development notes

How the code works and why, for anyone changing it. Setup and day-to-day use are in
[README.md](README.md); keep this file for internals and that one for users.

## Commands

```bash
scripts/test.sh                          # the whole suite, including the browser
scripts/test.sh -m "not browser"         # fast loop, no Chromium
scripts/test.sh tests/browser/test_edit_ui.py --headed --slowmo 300   # watch it
KSPKG=/path/to/mod.kspkg scripts/test.sh tests/test_kspkg.py          # a real packfile
.venv/bin/ruff check manager tests       # lint

./build.sh && docker compose up -d       # rebuild both images and the manager
```

`scripts/test.sh` creates a project-local virtualenv and keeps it in sync with
`requirements-dev.txt` (it also downloads Chromium for Playwright the first time).
The host venv is Python 3.10; the manager image is 3.12, so ruff targets 3.10.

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

Assetto Corsa EVO is the first game, behind a `GameAdapter` seam so adding another
is a new module rather than a rewrite.

Two rules explain most of the design:

**Config lives on disk, runtime state lives in Docker.** Each instance is a
directory under `data/instances/<id>/`. Nothing caches which servers are running —
that is queried from the daemon by label (`acevo.instance=<id>`). Restarting or
crashing the manager therefore does not disturb running servers, and the UI picks
them straight back up.

**Launch arguments are regenerated at container start.** The AC EVO server takes
its whole configuration as two deflate+base64 blobs on the command line. The
container entrypoint rebuilds them from the mounted `server_launcher.json` every
time it starts, so applying a config edit is a plain `docker restart`. Only what is
fixed at create time (published ports, network mode, mounts, the log size limit, and
the image itself) needs a new container: `docker_ctl._stale` returns the reason,
`restart()` and `start()` recreate when it gives one, and the edit page shows that
reason beforehand. Recreating clears the container's log.

The manager creates *sibling* containers on the host daemon, so every bind source it
declares must be a host path: that is what `HOST_DATA_DIR` and `HOST_LIBRARY_DIR` in
`docker-compose.yml` are for.

### Why steamcmd runs under a pty

`Steam Guard code:` is a prompt written to steamcmd's terminal, not a command-line
flag, which is why the manager runs steamcmd as a subprocess under a pty rather
than in a spawned container. The GUI shows a code box when the prompt appears.

## Layout

| Path | What |
|---|---|
| `shared/acevo_args.py` | `server_launcher.json` → the two launch blobs. Copied into both images. |
| `images/acevo-server/` | The per-server image: Wine + the launch wrapper. No steamcmd. |
| `manager/app/main.py` | `create_app()`: wires settings and services into the app. |
| `manager/app/routes/` | HTTP routes, one module per page. Thin by design. |
| `manager/app/services/` | What the routes call: instance lifecycle and validation, mod handling, player counts. |
| `manager/app/services/roster.py` | Follows each running server's log to keep its Players list current. |
| `manager/app/web.py` | Rendering, toasts, asset URLs. |
| `manager/app/games/base.py` | The `GameAdapter` seam, plus the `Roster` and `Driver` types. |
| `manager/app/games/acevo.py` | Everything AC-EVO-specific, including the player-count probe. |
| `manager/app/games/acevo_log.py` | Rebuilds who is on an AC EVO server, and their laps, from its log. |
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
* The Players dialog re-fetches its list the same way while it is open; closing it
  empties it, which ends the poll. Every poll uses `poll_trigger()` from
  `components/ui.html`, so they all pause under the same conditions.
* Logs and steamcmd output stream over server-sent events.
* Static URLs carry a content hash (`app.css?v=...`) and are cached for good;
  pages themselves are `no-store`.

## The launch encoder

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

Log levels are command-line flags beside the blobs, not part of them:
`-log_<level>=<loggers>`, one flag per level naming every channel at it, as in
`-log_debug=server,network -log_off=traffic`. Repeating a flag does not add channels
(the last one wins), so `log_flags` groups channels by level. `LOG_CHANNELS` holds
the 18 logger names the exe accepts (tested on 0.10.1), and a level is only ever
taken from `LOG_LEVELS`, never copied from the file. Gameplay defaults to Debug,
because lap verdicts are Debug lines (see [Players list](#players-list)).

`acevo_args.py` is copied into both images: after changing it, rerun `./build.sh`
and `docker compose up -d`. Existing servers pick it up on their next Restart: a
rebuilt server image is one of `_stale`'s reasons, so each container is recreated,
and its log cleared.

## Mods internals

The user-facing flow (upload, select, restart) is in the README. Below is how the
manager finds the car ids and delivers the files.

### Where they end up

The folder is `<Saved Games>\ACE-Server\mods`, globbed non-recursively for `*.json`
— hence the flat runtime layout (`data/instances/<id>/mods/`, hardlinks to just the
packages whose cars the instance selects). Under Wine that path is inside the prefix,
which is rebuilt with the container, so the entrypoint symlinks the `/mods` bind
mount into it after `wineboot`. Binding straight into the prefix does not work:
Docker would create `/home/wineuser/.wine` as root and break prefix creation.

Which packages an instance gets is derived from its car selection — there is no
second list to keep in step. Mounts are fixed at create time, so a container created
before the mods mount existed must be recreated; `docker_ctl._stale` detects that.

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

`performance_indicator` is in no packfile at all and starts at 0; it only affects
sorting.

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
`<content_id>`. Both ids exist and both are real — the server logged the connected
car by its *content* id (`connected (true) on car <content_id>`, a line build 0.10.1
no longer writes) while allowing it by its *preset* id — which is exactly why this is
easy to get wrong.

One mod can declare several mechanical presets, and each is a separately selectable
car; all of them go into the definition. If a packfile declares none, the id falls
back to the file name and the package is flagged, because that fallback is very
likely to produce "Wrong car selected".

Any `.json` the mod author shipped wins: a package that has one is never
regenerated, only checked — and if the names it declares are not among the
packfile's mechanical presets, that is flagged too.

## Player count probe

The AC EVO server's HTTP port (`HttpPort` in its config) answers `GET /` with a
small status document,

```
{ "clients": 3, "version": 6, "protocol": 8 }
```

and `clients` is the number of connected players. Nothing else on that port
answers -- every other path is a 404. The manager asks only servers that are
running, all at once with a one-second timeout, and stores nothing: like container
status, the number is whatever the server says right now.

Servers use host networking, so from inside the manager's container that port is
on the Docker host, which `docker-compose.yml` maps to `host.docker.internal`.
`GAME_HOST` overrides it.

## Players list

The HTTP port only counts players, so their names and lap times come from the
server's console log. `games/acevo_log.py` (`AcEvoRoster`) rebuilds the list from it,
behind the game-agnostic `Roster` protocol in `games/base.py`.

### Following the log

The log cannot be read on request: Docker deletes it from the oldest end at the
server's log size limit, so every join or leave rotated out between two requests
would be lost. Instead `services/roster.py` keeps one thread per running server
following its log as it is written. A supervisor thread checks every 5 s which
servers are running.

Nothing is stored, in keeping with the rule that runtime state lives in Docker. A
follower starts at the container's `StartedAt` and replays the current run before it
follows, so a manager restart rebuilds every list. A server restart ends the stream
(Docker ends a follow when its container stops), and the next pass starts a fresh
roster. Rotation can therefore only lose events while the manager is down; the list
is checked against the HTTP count, and the dialog says when they disagree.

Two details worth keeping:

- `since` is passed to docker-py as a float: given a `datetime`, it truncates to
  whole seconds.
- A line the parser cannot read is logged once and skipped. Ending the follower
  instead would replay the whole run on the next pass, only to fail on the same line.

### The log size limit

Each server's cap is `log_max_mb` in its `instance.json` (default 250). The container
gets json-file `max-file: 5` and `max-size: ceil(mb / 5)m`: Docker deletes the oldest
whole file, so five files lose a fifth of the log at a time. It is fixed at create
time, and `_stale` compares only the options the manager sets, because the daemon can
add its own `log-opts` defaults (`daemon.json`) to a container's config.

### What it reads (build 0.10.1)

| Line | Channel | Means |
|---|---|---|
| `Car [<car id>] #<n> for driver <name> [<steam id>]` | server | Joined, or respawned into a new car. |
| `Destroying Car(<n>) By ConnectionID (<name><TAB><steam id>)` | server | Left. |
| `Destroying Car(<n>) By ID (...)` | server | A respawn or a car change: **not** a leave. |
| `Start Server <name>` | server | A new run. `docker logs` keeps earlier runs of the same container. |
| `loading season ...`, `TimeAttackRemote Practice created` | gameplay | A new session: lap times reset. Also logged after `Restart Season`, which the server does when its last driver leaves. |
| `New lap carId <car id>: MM:SS.mmm` | gameplay, Info | A completed lap, cut laps included. An out-lap from the pits logs `Couldn't create lap from opensplits` instead. |
| `[Leaderboard]: lines { ... }` | gameplay, Debug | The verdict on each car's last lap. |

Drivers are keyed by Steam ID, not by car, because a respawn gives the same driver a
new car id. Lap stats outlive a disconnect, so a driver who rejoins in the same
session keeps their best lap.

The leaderboard block is protobuf text format over several lines, and only the first
has the log prefix; it ends with a blank line. Its `car_id {a, b}` is the car id as
two decimal 64-bit halves, which joined as hex give the id the other lines print.
`car_state.last_lap.flags` is 2 for a clean lap and 1 for a cut one, which the server
also leaves out of `best_personal_lap`. Every block repeats the verdict, so only the
first one after a lap counts. At gameplay Info there are no blocks: laps stay
unjudged and all of them count toward Best, which is why gameplay defaults to Debug.

`tests/fixtures/logs/` holds real captures with names, Steam IDs and car ids
replaced. Keep any new capture anonymized the same way.

### What it cannot say

Which car a driver is in. Build 0.10.1 no longer writes the `connected (true) on car`
line, and the car id in the join line is a random GUID: all 14 seen carry the UUID
version 4 and variant bits. It is stable for one player's car, even across servers,
but it is not derived from the model. No channel named the model at Debug or Trace
for a lone driver joining; whether `messages` at Debug does once a second player is
connected is untested.

## Tests

No Docker daemon, game install or Steam account is needed. The tests run against:

* `tests/fixtures/game/` -- a miniature dedicated-server install (a few cars and
  tracks, same file shapes as the real one);
* `tests/fixtures/logs/` -- anonymized server logs for the Players list parser;
* `FakeDocker` (`tests/fakes.py`) -- an in-memory daemon that fails loudly if any
  code path tries to reach a real one. Its log follows stay open while the container
  runs and end when it stops, as the daemon's do;
* `StubDockerClient` -- just enough of docker-py's client for `DockerController`'s
  own logic (creating, staleness) to run with no daemon;
* `StubGameServer` -- answers like a server's HTTP status port, for player counts;
* `tests/fake_steamcmd/steamcmd.sh` -- prompts for Steam Guard like the real thing.

| Layer | Where | What |
|---|---|---|
| Unit | `tests/test_*.py` | encoder, packfiles, mod store, log parser, roster watcher, steamcmd job, helpers |
| Routes | `tests/test_*_routes.py` | every route and error path, in-process |
| Browser | `tests/browser/` | every page in headless Chromium: clicks, swaps, streams, dialogs |
| End to end | `tests/test_steam_e2e.py` | real uvicorn + steamcmd under a pty |
| Real install | `tests/test_real_library.py` | the routes against `STEAM_LIBRARY_DIR`; skipped without it |

If Chromium will not launch for want of system libraries, install them once with
`sudo .venv/bin/playwright install-deps chromium`.
