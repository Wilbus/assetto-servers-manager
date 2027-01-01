# Development notes

How the code works and why, for anyone changing it. Setup and day-to-day use are in
[README.md](README.md); keep this file for internals and that one for users.

The README says what to do and what the user will see. How or why it happens
(mechanisms, file layouts, flags, measurements) goes here, even when it is new
behaviour being documented for the first time.

## Git workflow

Work happens on the `dev` branch; `master` is only ever updated by the user
merging a pull request. Agents commit on `dev`, push `dev`
(`git push origin dev`), and open a PR `dev` -> `master` for the user to
review and merge -- pushing `master`/`main` directly is forbidden, and so is
merging the PR yourself. Merge PRs with a merge commit (not squash): the
long-lived `dev` branch stays a fast-forward descendant of `master` that way.
After a PR is merged, sync the local branches before the next card:
`git fetch origin && git checkout master && git reset --hard origin/master &&
git checkout dev && git rebase master`.

## Commands

```bash
scripts/test.sh                          # the whole suite, including the browser
scripts/test.sh -m "not browser"         # fast loop, no Chromium
scripts/test.sh tests/browser/test_edit_ui.py --headed --slowmo 300   # watch it
KSPKG=/path/to/mod.kspkg scripts/test.sh tests/test_kspkg.py          # a real packfile
scripts/lint.sh                          # ruff check manager shared tests

./build.sh && docker compose up -d       # rebuild both images and the manager
```

`scripts/test.sh` and `scripts/lint.sh` run pytest and ruff inside a container
built from the `test` stage of `manager/Dockerfile`: the same `python:3.12-slim`
base, system libraries and `manager/requirements.txt` as the production image,
plus the dev requirements and Playwright's Chromium, so the suite cannot drift
from the host's Python or OS -- or from what the manager ships with. The image
(`acevo-manager-test:latest`) is built on first use and rebuilt automatically
when `manager/Dockerfile`, `manager/requirements.txt` or `requirements-dev.txt`
changes (`TEST_REBUILD=1` forces one). The repository is mounted at `/work` and
the run uses the invoking user's uid, so nothing the tests write is root-owned.

An existing `KSPKG` or `STEAM_LIBRARY_DIR` is bind-mounted read-only into the
container; a path that does not exist is passed through unmounted and the
opt-in tests skip. `--headed` forwards the host display when `DISPLAY` is set.
Ruff's target stays 3.10 (`pyproject.toml`), unchanged by any of this.

## How it fits together

```
acevo-manager  (the only long-running service)
├── web GUI + REST-ish routes            :8080
├── steamcmd  (subprocess, under a pty)  → installs into the Steam library
└── Docker socket
    ├── acevo-<instance-a>   wine AssettoCorsaEVOServer.exe   9700/8081
    ├── acevo-<instance-b>   AssettoServer                    9600/8081
    └── ...                  one container per server
```

There are two games, and each is one module: `games/acevo.py` and `games/ac.py`.
`games/base.py` lists what such a module provides (`Game`), `games.GAMES` maps the key
to it, and `Instance.adapter` is the one a server uses. `instance.json` holds the key as
`game`; without one the server is AC EVO, as every server was before there were two.
Shared code goes through the adapter and does not ask which game it has. The exceptions
are the Mods page with its two services, and what only AC EVO has: the Players list and
the edit page's mode fragment. Containers are named `acevo-<id>` for both games:
renaming them would lose track of running servers.

Two rules explain most of the design. The second, the Steam library, the launch
encoder, the Debug settings, Mods internals and the Players list are about AC EVO; the
other game has [its own section](#assetto-corsa).

**Config lives on disk, runtime state lives in Docker.** Each instance is a
directory under `data/instances/<id>/`. Nothing caches which servers are running —
that is queried from the daemon by container name (`acevo-<id>`). Restarting or
crashing the manager therefore does not disturb running servers, and the UI picks
them straight back up. The list call behind this (`DockerController.statuses`) filters
by name in the daemon: with 600 stopped containers on the host, listing them all took
8 s of CPU in containerd and dockerd, every 5 s, against 0.05 s for the servers' own.
The one thing recorded rather than asked for is each
server's player-count history, since nothing else remembers yesterday's count (see
[Player count history](#player-count-history)).

**Launch arguments are regenerated at container start.** The AC EVO server takes
its whole configuration as two deflate+base64 blobs on the command line. The
container entrypoint rebuilds them from the mounted `server_launcher.json` every
time it starts, so applying a config edit is a plain `docker restart`. Only what is
fixed at create time (mounts, published ports, the log size limit, and the image itself)
needs a new container: `docker_ctl._stale` returns the reason,
`restart()` and `start()` recreate when it gives one, and the edit page shows that
reason beforehand. Recreating clears the container's log.

The manager creates *sibling* containers on the host daemon, so every bind source it
declares must be a host path: that is what `HOST_DATA_DIR` and `HOST_LIBRARY_DIR` in
`docker-compose.yml` are for.

### The Steam library

```
<library>/
├── steamcmd/                              downloaded on first use
├── steamcmd-home/                         sentry file, so Steam Guard is asked once
└── steamapps/common/
    ├── Assetto Corsa EVO Dedicated Server/        app 4564210
    └── Assetto Corsa Dedicated Server/            app 302550, for its content only
```

It is mounted read-write into the manager, which owns installs, and read-only into
every AC EVO server's container. An empty directory is a supported cold start.

### Why steamcmd runs under a pty

`Steam Guard code:` is a prompt written to steamcmd's terminal, not a command-line
flag, which is why the manager runs steamcmd as a subprocess under a pty rather
than in a spawned container. The GUI shows a code box when the prompt appears.

## Layout

| Path | What |
|---|---|
| `shared/acevo_args.py` | `server_launcher.json` → the two launch blobs. Copied into both images. |
| `shared/acevo_log_filter.py` | Drops the messages channel's routine lines between the server and its Docker log. Copied into the server image. |
| `images/acevo-server/` | AC EVO's per-server image: Wine + the launch wrapper, and nginx in front of its HTTP port. No steamcmd. |
| `images/ac-server/` | Assetto Corsa's: AssettoServer on Microsoft's .NET image + the launch wrapper. |
| `manager/app/main.py` | `create_app()`: wires settings and services into the app. |
| `manager/app/routes/` | HTTP routes, one module per page. Thin by design. |
| `manager/app/services/` | What the routes call: instance lifecycle and validation, mod handling, player counts. |
| `manager/app/services/roster.py` | Follows each running server's log to keep its Players list current. |
| `manager/app/services/avatars.py` | Looks up and caches each driver's Steam avatar for the Players list. |
| `manager/app/services/history.py` | Records each running server's player count once a minute, for the History tab. |
| `manager/app/services/settings_file.py` | The file a server's settings are exported to and imported from. |
| `manager/app/services/schedule.py` | Restarts servers whose scheduled time has come, and warns in their log first. |
| `manager/app/web.py` | Rendering, toasts, asset URLs. |
| `manager/app/games/base.py` | What a game module provides, and the types they share. |
| `manager/app/games/ac.py` | Assetto Corsa: config, edit form, validation, the files its server reads. |
| `manager/app/games/ac_content.py` | Finds Assetto Corsa cars and tracks, in an install, a mod or a zip. |
| `manager/app/games/acevo.py` | AC EVO: the server's config, edit form, validation, content, ports and player-count probe. |
| `manager/app/games/acevo_log.py` | Rebuilds who is on an AC EVO server, and their laps, from its log. |
| `manager/app/steam.py` | steamcmd provisioning, pty runner, Guard handling. |
| `manager/app/mods.py` | The mod stores: packages, uploads, hardened extraction. |
| `manager/app/games/kspkg.py` | Reads car metadata out of a packfile. |
| `manager/app/docker_ctl.py` | Container lifecycle, found by name. |
| `manager/app/templates/`, `static/` | The GUI: Jinja templates, one stylesheet, small scripts. |
| `scripts/` | The test and lint entrypoints, and the Docker runner they share. |
| `tests/` | Unit, route and browser tests; see [Tests](#tests). |

## The GUI

Server-rendered HTML: Jinja templates, [htmx](https://htmx.org) 2.0.4 for requests
that update part of a page, and [Alpine.js](https://alpinejs.dev) 3.17.6 for the
little client state there is (the car table filter, unsaved-changes flag, toasts).
Both are vendored under `static/vendor/`, so there is no build step and nothing is
fetched from a CDN -- the GUI works on a LAN with no internet access.

* Each game has its own settings page: `edit.html` holds the cards every server has
  (Instance, Scheduled restart, Save) and includes the game's `EDIT_TEMPLATE`.
* Actions (start, stop, save, upload...) post with htmx and swap only what changed;
  the result is a toast. Every form still works as a plain POST without JavaScript.
* The server list polls one endpoint every 5 s for each card's status and player
  count, swapped in out of band so the rest of the card is left alone. Polling
  pauses while the tab is hidden or an action is in flight.
* The Players dialog has two tabs, Players and History. Only the open one is on
  the page, and it re-fetches itself while it is open: the list every 5 s, the graph
  every 60 s. Closing the dialog empties it, which ends the poll. Every poll uses
  `poll_trigger()` from `components/ui.html`, so they all pause under the same
  conditions (see [The tabs](#the-tabs)).
* The Mods page is `<details>` rows, so it works without JavaScript. `app.js` keeps which
  are open in sessionStorage (`data-remember`), because each action swaps the whole list.
* Logs and steamcmd output stream over server-sent events.
* Steam avatars in the Players list come from the manager, not straight from Steam
  (see [Avatars](#avatars)), so the browser still needs nothing from the internet.
* A browser refuses a form with a number out of range, and says nothing when that field
  is hidden (in a collapsed card, behind a switch). `app.js` listens for `invalid`: it
  opens the field's `<details>`, or shows a toast.
* Static URLs carry a content hash (`app.css?v=...`) and are cached for good;
  pages themselves are `no-store`. The font URLs in `app.css` have a fixed `?v=`, as
  `asset()` does not reach into the sheet: change it when a font file changes.

### The look

"Race control": near-black and white with the emblem's red. What is not obvious from
`app.css`:

* **Red is the brand, not trouble.** `--accent` and `--brand` mark where you are and
  what has the focus; the two look alike to `--danger`, so an error always has an icon
  or a word too. Primary buttons are black or white for the same reason.
* **Colours are `light-dark()` pairs** that follow the element's `color-scheme`. The top
  bar and the sign-in page are dark in both modes by setting only that.
* **Cut corners are drawn on `::before` and `::after`**, behind the content. A
  `clip-path` on the card or button itself would cut off focus rings. Dialogs are
  clipped, having none near the edge.
* **Uppercase is CSS only**, so names keep their case in the page and for screen readers.
* **A server card is one grid** across the status block, which the poll swaps whole: there
  `.status-block` and `.status-main` are `display: contents`. The card's left edge reads
  the state off the badge with `:has()`, so a swap updates it.
* **The section menu** on the settings page is built by `app.js` from the
  `[data-collapse-key]` cards and rebuilt after a swap, so a new card needs nothing. It
  shows from 1100 px wide.
* **Fonts** are Barlow and Barlow Condensed (OFL), latin and latin-ext only, in
  `static/vendor/fonts/`. Other scripts fall back to the system's font.
* `favicon.svg` has a white tile behind the emblem; `emblem.svg` is the same without it,
  with the black half white, for dark backgrounds.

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
taken from `LOG_LEVELS`, never copied from the file. Gameplay and messages default to
Debug, because lap verdicts and car names are Debug lines (see
[Players list](#players-list)).

Changing a default must reach servers that never chose a level, which takes two
rules. The edit form stores nothing for a channel left at its default, so that
channel follows the default. Before that rule the form stored every channel, so a
stored `"default"` from then is ambiguous: `Debug.LogLevelsVersion` records which
defaults a config was saved under (none means 1), and `DEFAULT_CHANGED_IN` says
which version changed each channel's default. A stored `"default"` older than its
channel's change reads as unset. `upgrade_log_levels` rewrites a config in those
terms on every save without changing what runs. To change a default again, bump
`LOG_LEVELS_VERSION` and add the channel to `DEFAULT_CHANGED_IN`.

The edit page shows each channel at the level it runs at (`log_levels`), not the
raw value in the file, so an unknown value shows as the default it falls back to.

`acevo_args.py` is copied into both images, and `acevo_log_filter.py` into the server
image: after changing either, rerun `./build.sh` and `docker compose up -d`. Existing servers pick it up on their next Restart: a
rebuilt server image is one of `_stale`'s reasons, so each container is recreated,
and its log cleared.

An unchanged image keeps its id: `build.sh` sets `BUILDX_NO_DEFAULT_ATTESTATIONS`,
since the record Docker otherwise attaches to each build changes the id every time, and
that alone is a reason to recreate.

## Debug settings

The edit page's Debug card is the `Debug` block the manager adds to
`server_launcher.json`; everything in it is off by default.

| Setting | What it does |
|---|---|
| Crash dump for every exception | Passes `-veh_crashdumps` to the server. |
| Wine debug output | Sets `WINEDEBUG` from `WINE_DEBUG` in `acevo_args.py`: **Errors** is `err+all,fixme-all`, and the last choice adds `+timestamp` and `+seh`. |
| Keep the full messages log | Turns off the log filter (see [The log size limit](#the-log-size-limit)). |

Dumps go to `Saved Games\ACE-Server\crashdumps` inside the container, so they go
when it is removed or recreated.

## Mods internals

The user-facing flow (upload, select, restart) is in the README. Below is how the
manager finds the car ids and delivers the files.

Every file in a package is delivered, whatever its extension and however deeply the
archive nested it, so the "copy the inner folder" trap the mod guides warn about
does not apply. Modded cars are restricted like stock ones: the server advertises
the selected cars in its listing and enforces them at handshake. A package that an
instance selects but that has been deleted stops that instance from starting, since
the alternative is a server advertising content no client can load.

### Where they end up

The folder is `<Saved Games>\ACE-Server\mods`, globbed non-recursively for `*.json`
— hence the flat runtime layout (`data/instances/<id>/mods/`, hardlinks to just the
packages whose cars the instance selects). Under Wine that path is inside the prefix,
which is rebuilt with the container, so the entrypoint symlinks the `/mods` bind
mount into it after `wineboot`. Binding straight into the prefix does not work:
Docker would create `/home/wineuser/.wine` as root and break prefix creation.

```
data/
├── mods/                       the store: upload target, one dir per package
│   ├── gt3pack/                gt3pack.json + gt3pack.kspkg
│   └── driftcar/
└── instances/my-server/
    ├── server_launcher.json    selects a gt3pack car
    └── mods/                   generated: hardlinks to gt3pack only
```

A server therefore loads only the content it allows, and adding a mod does not slow
down the other instances.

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

## Assetto Corsa

Servers run [AssettoServer](https://github.com/compujuckel/AssettoServer), not Kunos'
`acServer`. Steam app 302550 is installed only for its cars and tracks. What is said
here about AssettoServer was checked against 0.0.54, in its source and by running it.

### The version

`images/ac-server/` takes the program from the published image, pinned to `0.0.54`
(December 2023), which is what upstream's `latest` points to too. `0.0.55` exists only as
pre-releases and by default requires Custom Shaders Patch 0.2.0. `AC_BASE_TAG` builds
another, with the .NET it needs in `AC_DOTNET` and `AC_UBUNTU` (see `build.sh`). Its docs
call qualifying and race experimental.

### What it runs on

The published image is as old as the release: .NET 8.0.0 on Debian 12. At the end of 2026
52 of its 92 packages had an update, 31 of them for security. .NET itself had 132 CVEs
fixed since (Microsoft's count, other platforms and the SDK included), it answers the
HTTP port that is open to the internet, and .NET 8 went out of support on 10 November
2026. So the image is built on Microsoft's `aspnet:10.0-noble`, which is supported until
November 2028 and comes with new fixes by itself.

AssettoServer's authors made 0.0.54 for .NET 8: `DOTNET_ROLL_FORWARD=Major` is what lets
it start on 10. Compared on two copies of a 128-slot server with AI traffic, without
internet, both versions:

* took about 30 s to start, and wrote the same log but for ASP.NET's notes on its keys;
* let a scripted client in with matching checksums, refused it without them, sent it the
  same traffic, and counted it in `/INFO`;
* answered every player count under resets, half-sent requests and 1,000 silent
  connections. AC EVO's port needs [a proxy](#the-proxy-in-front-of-ac-evos-http-port)
  for that, this one does not;
* took the manager's log line, stopped, started again, and exited with 1 on a
  configuration they refuse;
* loaded Steam's library and began to connect.

On .NET 10 it used half the memory (376 MB, not 731) and a little more CPU while empty (42%
of a core, not 36%, side by side).

Not covered by that, as they need the internet or the game: a Steam login, the lobby, and
Content Manager. Should one of them fail, the Dockerfile before this one, in git, is the
way back.

The build runs the program once, so that a release made for a newer .NET than the image
has fails there.

### From one document to four files

`assetto_corsa.json` is this manager's own format. `ac.config_files` writes what the
server reads from it, on every save and start, and nothing reads that back:

| File | Notes |
|---|---|
| `server_cfg.ini` | Kunos' format. Written with a byte order mark: without one the server reads it as ASCII. |
| `entry_list.ini` | One `[CAR_n]` per slot, contiguous: reading stops at the first gap. |
| `extra_cfg.yml` | AssettoServer's settings, as JSON, which is YAML too. `Extra` in the document is merged in below what the form sets; each entry of `Plugins` is a `---` document tagged with the plugin's configuration class. |
| `cm_content/content.json` | The download links. |
| `welcome.txt`, `csp_extra_options.ini` | Only when there is something in them. |

Things the server does that shaped this:

* It refuses an admin password under 8 characters, and a name ending in `x:` and a
  word, which it takes for a link to details hosted elsewhere.
* A slot's number is one byte and 255 is the server, hence `MAX_SLOTS`.
* It exits with status 0 when it refuses its configuration. The entrypoint makes that
  1, or a server that failed to start would show as one that was stopped.
* `REVERSED_GRID_RACE_POSITIONS` makes it run the race again without reversing the
  grid, so there is no field.
* It needs `EnableServerDetails` for `content.json` to be used at all, so that is
  always on.
* It reads the path in `WELCOME_MESSAGE` from its working directory (`/data`), not from
  beside `server_cfg.ini`, so the path written is the absolute one in the container.
* It picks one `[WEATHER_n]` at random when it starts. It takes a variation as the whole
  width around the base, while the form asks for so much either way: hence twice.
* A joining player gets the first free slot they may have, so a car's reserved slots
  (`GUID`) come first. Admins may have any.
* `LEGAL_TYRES` is sent with its length in one byte, hence `LEGAL_TYRES_MAX`.
* It never uses the voting, qualifying limit, grip gain or booking settings, nor locked
  entry lists, fixed setups or driver names per slot, so there are no fields for them.
* When it starts it asks ip-api.com for its public address and country, and downloads
  track locations from GitHub if it has none. Either failing is logged as an error and
  does not stop it, unless tracks without a known location are not allowed.

### AI traffic

The page's fields are stored in `Extra.AiParams` under AssettoServer's own names, so one
that was set by hand before it was on the page shows up there, and keys the page does
not have survive a save. `MaxPlayerCount` alone is kept elsewhere
(`Options.AiMaxPlayers`). The server checks `AiParams` with traffic off too, so
`_ai_params_errors` does as well. It stops on a lane width under 2.1 m
(`LANE_WIDTH_MIN`) only when it works out the lanes.

The presets (`TRAFFIC_PRESETS`) are the values of every `TrafficDensity` field. The page
fills them in and nothing stores which was picked: the picker shows the one whose values
the fields have, or Custom. *Heavy* is the *Rush Hour* preset from a track's own
traffic kit; the others keep its distances. They were set by measuring, with a scripted
client on a highway track (110 traffic slots, 120 km/h, one player) that counted the cars
around it, averaged over 90 s or more:

| Preset | Going the same way within 200 m, at 160 km/h | At 220 km/h |
|---|---|---|
| AssettoServer's default (at its 80 km/h) | 3 | - |
| Light | 8 | 7 |
| 104 cars, 20 to 50 m apart, which felt between Light and Medium | 13 | 12 |
| Medium | 18 | 18 |
| Heavy | 22 | 21 |

A client for this has to keep moving its steering or gas: after 10 s without either the
server takes the player for away and adds no more traffic.

Lanes are looked for at `LaneWidthMeters` to the side, within 2 m. That is also how
oncoming lanes are found, so two-way traffic does nothing on a track whose median is
wider: on that same track 3 m gave no oncoming cars, and 5.61 m gave 10 within 200 m,
with as many going the same way as before.

It keeps those lanes in `server/cache/`, in a file named after a hash of the track's AI
files alone. What is in it also depends on `LaneWidthMeters`, `TwoWayTraffic` and
`SmoothCamber`: on one track, 3 m and 5.61 m gave different contents under the
same name. So the entrypoint notes these three in `cache/made-with`, and empties the
folder when they differ. It is done there, not by the manager, because only a start
knows which config that run reads (a save can land while the lanes are being worked
out), and because the folder is the server's, which could put a link in it. The
entrypoint finds them with `grep`, relying on `_extra_cfg` writing one key per line;
`tests/test_ac_entrypoint.py` runs the two together.

### The folders

```
data/instances/<id>/
├── instance.json, assetto_corsa.json
├── generated/          the manager's; swapped in whole on every save and start
│   ├── cfg/                →  /config        read-only
│   ├── content/            →  /data/content  read-only
│   └── system/             →  /data/system   read-only
└── server/             →  /data           the server's: logs, cache, plugins, admins.txt
```

The container sees nothing else: not the Steam library, which holds the login's sentry
file, nor `instance.json`. It runs as `SERVER_UID`, group included: with the uid alone
Docker leaves the group at 0. Content is copied, never linked, so a server cannot
change the store.

Only what a server opens is copied: `data.acd` per car, the layout's `models*.ini` and
`surfaces.ini`, the game's own `surfaces.ini`, and with AI traffic on the layout's AI
lines. Those go in the track's own `ai` folder, the only place the server looks. All of
it is read at start and never again, so replacing the folder under a running server is
safe. Its bind mounts keep the old one until the restart, which mounts by path again.

`server/logs/` gets a file a day, kept 31 days by AssettoServer. The log size limit is
Docker's and does not cover it.

### Requiring Custom Shaders Patch

There is no setting for it. As Content Manager does, it goes in the track's name:
`csp/<version>/../<options>/../<track>`, where `<options>` is one letter, `A` plus 1 for
extended car physics, 2 for track physics and 4 for no pit crew. A game without the
patch does not find that track. The patch knows the letter from build 2000.

The server resolves that path without looking whether `csp/<version>` exists, so it reads
`content/tracks/csp/<track>`, and the files have to be there:

* `surfaces.ini` with `[SURFACE_0]` renamed to `[CSPFACE_0]`, as Content Manager packs it.
  Players' copies are compared with this one.
* the AI lines, or there is no traffic.
* not `models*.ini`: Content Manager leaves those out, so they are not compared.

The extra options reach players packed (zlib, base64) behind 32 tabs in the welcome
message. A message of more than 2039 characters, all told, crashes the game of players
with a patch older than build 1937 or none. `_welcome_length` estimates it, and
`_csp_errors` refuses one that is too long unless 1937 is required. AssettoServer adds
334 to 367 characters of its own (measured with a client that joined and unpacked the
message).

### Content

`ac_content.scan` reads `content/cars/<id>` and `content/tracks/<id>`, the same in an
install and in a stored mod. The folder name is the id a player's copy must have.
Stock content wins over a mod with the same id.

A dedicated server's install lacks what only the game shows, so anything missing is
derived or left open: a name from the id, and no pit count means no check against it.
Skin names of the stock cars come from `ac_stock_skins.json`, taken from
[Assetto Server Manager](https://github.com/JustaPenguin/assetto-server-manager) (MIT,
credited in the file). `ui_*.json` files in mods are often not valid JSON;
`parse_info` picks the fields it needs out of those too.

### The mod store

`data/mods-ac/`, apart from AC EVO's because every `.json` in that one is read as a
car. `install_zip` unpacks into a hidden folder and renames it, so a half-unpacked mod
is never listed. `ac_content.plan_zip` finds the car and track folders at any depth and
picks what is kept: the files above, the `ui_*.json` info, each skin as an empty
folder, for its name, and `preview.jpg` or `.png` of the first skin and of each layout. The size limits are on what is kept, but an unsafe path refuses
the zip wherever it is. An id can be in one package only, or the packages' names would
decide which copy a server gets.

The Mods page shows those pictures, at `/mods/picture`, and what the `ui_*.json` says
(`ac_content.details`). Both are whatever a stranger put in a zip. The description's HTML
is reduced to text, a link must be http(s), and a picture is served only if it starts as a
JPEG or PNG does, since an SVG from the manager's own origin could carry script.

Uploading a zip under the name of a package that exists adds the pictures the package
lacks, if every other file is byte for byte the same (`ac_content.add_pictures`). That is
for mods stored before pictures were kept: deleting them first would leave servers
without the mod meanwhile.

### Download links

`content.json` is the format Content Manager's own server settings write, and it reads
the result from `/api/details` on the HTTP port, which is why that port has to be
forwarded. An entry without a `url` must not be written: CM takes that for a file the
server hosts itself and offers a download that fails. Links of a mod that is
deselected stay in `assetto_corsa.json` and are only not written.

### Not used, but there

RCON (`RconPort`) and Kunos' UDP plugin protocol both can send chat, so a restart
warning in game is possible for this game. Nothing uses them yet.

## Player count probe

An Assetto Corsa server answers `GET /INFO` with a document whose `clients` is the
count, so both games share `util/status.py`. The rest of this is about AC EVO.

The AC EVO server's HTTP port (`HttpPort` in its config) answers `GET /` with a
small status document,

```
{ "clients": 3, "version": 6, "protocol": 8 }
```

and `clients` is the number of connected players. Nothing else on that port
answers -- every other path is a 404. The manager asks only servers that are
running, all at once with a one-second timeout. The count on a card stores nothing:
like container status, it is whatever the server says right now. The history
recorder asks separately, once a minute, and keeps what it gets (see
[Player count history](#player-count-history)).

Servers publish that port on the Docker host, which `docker-compose.yml` maps to
`host.docker.internal` inside the manager's container. `GAME_HOST` overrides it.

### The proxy in front of AC EVO's HTTP port

The game's HTTP code (build 0.10.1) cannot be left open to the internet by itself.
Reproduced on a server with no network access:

* A client that resets its connection before the game has accepted it breaks the port
  for good: every later request gets `Failed to accept TCP connection` until a restart.
  It took 1 to 5 tries, or 1 while another connection was being handled.
* It serves one connection at a time without a timeout, so a client that connects and
  sends nothing blocks everyone else for as long as it stays.

On three live servers this had the port down for 21 to 36 % of two weeks, showing as
`? / max`. Plain connects that close, and the manager's own polls and timeouts, do no harm.

So `HttpPort` is published to nginx inside the container (`PROXY_PORT` in
`games/acevo.py`, `status_proxy.conf` in the image), and nginx asks the game on
127.0.0.1. The game still listens on `HttpPort` itself, as that is the number it gives
its backend. With nginx in front, the same attacks and 2,691 mixed bad connections in
two minutes reached the game not once, and every poll was answered.

* The game only ever sees one fixed `GET /`: no header, argument or body of the client's
  is passed on, other paths are a 404 as they are from the game, and an answer is reused
  for a second. Nothing older is served, so a game that stops answering still shows `?`.
* It prevents a lockup but cannot end one.
* It runs as the game's user, on port 80: Docker lets any user bind low ports in a
  container, and no config can have a port under 1024.
* It is not watched: nginx's master restarts its worker, and a server whose nginx did not
  start runs on without a player count.
* Its lines go straight to the container's log as `[proxy] `, not through the server's
  pipe. `AcEvoRoster.feed()` drops them by name, as it does `[manager] `. A normal request
  logs nothing.
* **What a client sent must stay out of those lines**, and they must stay short
  (`proxy_log.sed`). A line over 4 KB is written in pieces, and with the request in it, one
  could be made so that a piece started a line of its own, without the label. Aimed at
  that, 927 of 6,735 requests got a line of their choosing into the log, and a made-up
  `Start Server` empties the Players list.

nginx comes from nginx.org's own repository, as Ubuntu's is an older release with fixes
backported. The keys its packages are signed with are in the repository
(`nginx_signing.asc`), so that whoever controls the site alone cannot replace both.
Should nginx move to a new key, the build fails on the signature: check the new one
against the fingerprints in nginx's own Docker image before replacing the file.

## Player count history

The Players dialog's History tab graphs each server's player count over time.

### Recording

`HistoryRecorder` (`services/history.py`) is a thread that starts with the manager,
as the roster watcher does. Every 60 s it takes `InstanceService.rows()`, the rows
the server list shows (one Docker list call, every running server asked in
parallel), and records each running server's count. No page needs to be open.

Nothing is recorded for a server that is stopped or did not answer, nor while the
manager is down or Docker cannot be reached. The graph shows those stretches as
gaps, never as zeros. The first sample comes one interval after the manager starts.

### Storage

The history lives in `data/player_history.sqlite3` (stdlib `sqlite3`, WAL). It is
not under `data/instances/<id>/`: that directory is mounted read-write into the
server's container, and the game should not be able to rewrite the manager's
records. There are two tables of `(instance, at, players)`, keyed on
`(instance, at)`, with no rowid:

| Table | Holds | Kept |
|---|---|---|
| `samples` | one row a minute | 90 days (`RAW_DAYS`) |
| `hourly` | each hour's peak | for good |

`compact()` runs when the recorder starts and then every hour. It moves samples
older than the cutoff into hourly peaks, merging with any peak already there and
never lowering it. The cutoff is on an hour boundary, so an hour is never split
between the tables. No view needs minute detail past 90 days: the 90-day view
already uses 6-hour steps.

A server's history costs about 3.1 MB for its 90 days of minutes, then 0.23 MB for
each year of hourly peaks. These timings were measured with five servers, each
holding 90 days of minutes and three years of peaks:

| Operation | Time |
|---|---|
| 24h, 7d, 30d view | 1, 4 and 17 ms |
| 90d view | 60 ms |
| All view | 70 ms |
| `compact()`, every hour | 65 ms (scans every server's minutes: the key leads with the instance) |
| Forgetting a server | 36 ms |

A history file that cannot be used is reported in the History tab rather than as
a 500. The recorder logs the failure once, and logs again when recording recovers.

### Forgetting

`InstanceService.delete` forgets a server's history once its directory is gone. A
delete that fails because the container will not go raises before that point, so
the server keeps both its directory and its history.

`create` forgets as well, for two reasons:
- an id is a slug of the name, so a new server can get a deleted one's id;
- a directory removed by hand never had its history forgotten.

A sample can race a delete: it is taken while the server is listed and written
after the forget. So `record` checks, under its lock, that the server's directory
still exists, and `forget` takes the same lock after the directory has gone.

### The graph

| Range | 24h | 7d | 30d | 90d | All |
|---|---|---|---|---|---|
| Step | 5 min | 30 min | 2 h | 6 h | the smallest in `ALL_BUCKETS` that keeps it to 360 steps |

Each step is the highest count recorded in it, and a step with none is a gap. Steps
are aligned to the Unix epoch, not to the window's start.

`static/js/history-chart.js` draws it in the browser from the panel's `data-chart`
(Unix seconds). The server cannot know the viewer's time zone, so drawing it there
would mean showing UTC; drawn here, every time label and tooltip is in local time.

The marks follow the dataviz skill:
- one series, so there is no legend;
- a 2 px step line over a 10% wash, broken at each gap;
- a dot on the peak;
- a crosshair that snaps to a step, moved by the pointer or by the arrow keys.

They are drawn in `--chart`, which is the accent. Both of its values (`#c62026`,
`#ff6259`) pass the skill's validator on their surface; check again if they change.

### The tabs

Each tab is one `.players-panel`, holding the shared header (`_players_head.html`)
and that tab's body, and it swaps itself `outerHTML`. A tab link swaps it for the
other tab's panel. Only the open tab is in the DOM, so only it polls. The graph's
poll also pauses while the pointer or the focus is on the chart, which would
otherwise lose a readout mid-read.

Tab and range links carry `hx-sync="closest .players-panel:replace"`. Without it, a
click that lands while the panel's own refresh is in flight is lost: the refresh
replaces the panel first, and the click's answer then has no target. When a server
does not answer, each refresh waits out the count's 1 s timeout, which made this
easy to hit; `test_a_tab_click_during_a_refresh_is_not_lost` reproduces it.

Both tabs are plain links, so they also work as pages (`/players`, `/history`)
without JavaScript. The graph itself needs JavaScript and says so in a
`<noscript>`. That line cannot be checked by a browser test: Chromium with
JavaScript disabled through Playwright still parses `<noscript>` as if scripts ran.

## Scheduled restarts

Each server can restart itself at set times, with a warning written into its log
first. The schedule is `restart_schedule` in the instance's `instance.json`:
times of day, the days they apply to, the time zone they are read in, and a
message with a lead time.

It is not in `server_launcher.json`, which is the game's file and is read by the
stock launcher too, and not in the container, which is rebuilt. It is a decision
the *manager* makes, so it sits with the manager's own settings for that server.

### Telling when one is due

`RestartScheduler` (`services/schedule.py`) is a thread like the roster watcher
and the history recorder, ticking every 15 s. It remembers nothing: whether a
restart is due is the most recent scheduled instant compared with the container's
`StartedAt`. A container that started after that instant has already been
restarted -- by the scheduler, or by someone pressing the button -- so nothing is
recorded anywhere and a manager restart cannot restart a server twice. This is
the same rule as everywhere else here: runtime state lives in Docker.

A restart happens only inside a two-minute grace window after its time, so a
manager that was down overnight skips the restart instead of doing it at
breakfast, and a stopped server is left stopped: the schedule says nothing about
starting one.

The one thing that *is* remembered is the announcement, because Docker cannot say
whether a line was written. It is kept in memory per server, so a manager restart
inside the lead window can write the line twice. A repeated log line is harmless;
a repeated restart is not, which is why the restart check does not work this way.

### Telling the players

AC EVO has no interface for this. Its HTTP port answers one path with a player
count and 404s everything else, there is no RCON and no console, `server_launcher.json`
has no message field, and the chat messages in the binary
(`MultiplayerChatMessage`, `AdminCommand`) travel from an authenticated client
over the game protocol with no server-side entry point. Connecting a fake client
would mean reimplementing the Steam handshake, so: nothing is sent to the game.

What is written instead goes into the container's log, through the named pipe the
entrypoint reads the server's output through -- which is why every run has one now,
whether or not the log filter is on. `docker exec` writes into it, and the line
comes out at the other end in `docker logs` beside the server's own output.

Three things are worth knowing about how that is done, all learned by trying:

* **It runs as the server's user, not as root.** The pipe belongs to `wineuser`,
  and the kernel refuses to let a *different* user write a file in a
  world-writable sticky directory such as `/tmp` -- the `fs.protected_fifos` and
  `fs.protected_regular` settings -- root included. Writing as root fails with
  `Permission denied` however the mode is set; writing as the owner works. The
  manager already knows that uid (`SERVER_UID`, the one it chowns instance
  directories to).
* **The entrypoint holds the pipe's write end open for the whole run**, and starts
  the server with that end closed. A reader only sees EOF once every writer is
  gone, so without this the reader could finish on the manager's one-line note
  and exit, leaving the server blocked for good opening a pipe nobody reads --
  a container that reports itself running while the server never starts.
  Reproduced exactly that way. Holding it also means the server's last lines are
  still in the pipe when it exits, so the entrypoint closes its end and waits for
  the reader before logging "server exited"; otherwise they, and that line's
  order, are lost.

  Two things about that are worth knowing, and neither is checked here. A warning
  written in the moment between the reader starting and the entrypoint opening its
  own end can still give the reader EOF; the window is one shell instruction wide.
  Closing it means holding the pipe open read-write, and that would leave the pipe
  with a reader even if the real one died, so a server whose log reader had gone
  would block on a full pipe instead of being killed by it -- which is the one
  thing the `|| cat` fallback exists to avoid.

  `drain` waits for the reader without a bound, and needs the teardown before it
  to finish: a wine helper of an exited server may still hold the write end. A
  container can only be restarted once it exits, and hanging in the drain is what
  would keep it from exiting -- so the server would be down while its card said
  it was running, whatever the restart policy.
* **The obvious shortcut does not work.** Writing to `/proc/1/fd/1`, PID 1's
  stdout, would have avoided touching the entrypoint at all: it is the pipe Docker
  collects, and it needs no image rebuild. It is denied in a server container
  because access to another process's `/proc/<pid>/fd` needs `CAP_SYS_PTRACE`,
  which Docker's default capability set does not include, and Yama's
  `ptrace_scope=1` refuses it for same-uid strangers too. Verified on both the
  alpine and the server image.

The line is prefixed `[manager] `, as the entrypoint's lines are `[entrypoint] `;
the prefix lives in `games/acevo_log.py`, which is where the reader lives. It goes
in at the server's end of the pipe, so the log filter sees it as ordinary output
and keeps it. The filter is not the only thing that could mistake it: a
leaderboard block takes every unprefixed line as part of itself, and the warning
can land in the middle of one, so `AcEvoRoster.feed()` drops it by name. Outside
a block, lines without the log prefix are ignored anyway.

It can also land in the middle of one of the server's own lines: a pipe write of
up to 4 KiB is atomic, and the server's 8 KB payloads are not, so the warning can
divide one. That costs a garbled line in the log and nothing else.

Nothing about the server reaches the shell `announce()` runs -- not even its name,
which is whatever was typed and could break the command or be expanded inside the
container -- so the one failure that would name it, a container from an older
image with no pipe, is raised in Python from the command's exit code.

`{minutes}` in the message is what is actually left, not the lead the schedule
asked for: a manager that starts inside the lead window would otherwise overstate
it. Messages are flattened to one printable line before they are stored
(`instances.one_line`), because a newline in a log line forges another one.

### Time zones

A schedule stores wall-clock times and the name of the zone they are read in, so
the same number means a different moment on every server; an empty zone is the
manager's own, `TZ` (UTC by default, set in `docker-compose.yml`). The manager
keeps one clock and converts, so two servers set to the same hour in different
zones restart an hour apart, and daylight saving needs nothing from anyone.

Server *containers* stay on UTC whatever `TZ` says: `acevo_log.py` reads their
log timestamps as UTC.

Two hours a year are awkward, and both are resolved rather than refused:

* a time inside the spring-forward gap (29 March 2026, 02:00-02:59 in Amsterdam)
  does not exist. It resolves to a real instant, which is an hour later locally;
* a time inside the fall-back hour (25 October 2026) happens twice, and the
  first is taken.

Anything else is exact on both days. `tests/test_schedule.py` pins all four
against the real 2026 dates.

One trap worth knowing: a `datetime` built with a zone from a time that does not
exist does not compare reliably -- `==` says no to an instant it names, while
`<=` says yes. Every instant computed here therefore goes back through
`astimezone(timezone.utc)` before it is kept, so every comparison the scheduler
makes is between plain UTC datetimes.

### The card

The edit page's Scheduled restart card saves with the rest of the form, behind a
`restart_present` marker so a form from elsewhere cannot clear a schedule by
omitting it. The zone field suggests IANA names from the manager's own tzdata and
re-renders a hint as it is typed (`/edit/zone-hint`), which says what the zone
resolves to or that it is not one.

Each card shows `Restarts 04:00 Europe/Amsterdam · in 5 h 12 min` in
`_status.html`, so the existing 5 s poll keeps it current and the countdown costs
no calls of its own. Only a running server shows it: the schedule says nothing
about starting one, so a stopped server's card would be counting down to
something that will not happen.

## Exporting and importing settings

`services/settings_file.py` writes one JSON document: `format`, `version`, the game's
config as it is on disk, and from `instance.json` the game, name, log size limit and
restart schedule. The id, creation date and `steam_library` stay behind, as they only
mean something on that host. A setting added to `instance.json` has to be added there
too; one added to a game's config is included by itself. Raise `VERSION` only when an
older manager would misread the file.

An import always creates a server, through `InstanceStore.create`. It is not refused for
what `preflight` finds: missing mods and used ports are normal on a new host, and the
edit page lists them. So **`place_files` runs on a config that has never passed
`validate()`**, and must neither fail on one nor trust it. Two cases in `ac.py` are there
for that: only a layout the track has is used (`../../..` as `Event.Layout` would
otherwise write outside the server's directory), and the entry list is capped (a slot
count of `1e308` would fill the memory).

What is refused is a file whose parts are of another kind than in `default_config()` (an
object, a list, text, or another value). The server list reads every config, so one such
file would take the list down for all of them.

## Server networking

Each server container is on the `acevo-servers` bridge (`<CONTAINER_PREFIX>-servers`)
with `TcpPort`, `UdpPort` and `HttpPort` published under the same numbers (AC EVO's
`HttpPort` to [a proxy](#the-proxy-in-front-of-ac-evos-http-port)), so it
cannot reach the host's localhost. Publishing is fixed at create time, so `_stale`
recreates a container whose ports differ from its config.

`ensure_network` creates that network on first use with
`com.docker.network.bridge.enable_icc=false`, which drops traffic between containers
on it. The servers therefore share a bridge with nothing else and cannot reach each
other. On the default bridge they could reach every other container on it directly,
unpublished ports included (Portainer's plain-HTTP 9000 on this host). Both are
fixed when a network is created, so a same-named network without them is refused,
not used. A container on any other network is one of `_stale`'s reasons. Neither
setting stops a server reaching the host's published ports through its gateway: the
player-count probe relies on that, by way of the published `HttpPort`.

Servers used host networking before, because with `docker run -p` the AC EVO
backend's UDP probe failed: it sent a shutdown command about 2 s after the server
registered (`Server can't be reached by UDP messages`), and the same config worked
with `--network host`. The cause was never identified. On 2026-12-13, with ports
published by the manager, a server registered, stayed up and was joined by a
player, so the failure did not recur.

## Keeping servers out of the manager

A server's request to the published GUI port reaches the manager from its own
network's gateway (Docker's userland proxy), while a LAN browser keeps its address
(seen on Docker 29.10: `172.20.0.1` and `192.168.10.x`). `BLOCK_SERVER_CLIENTS`
makes the manager answer 403 to the gateway. A request from the host to the LAN
address keeps that address, but one to `127.0.0.1`, or from another Docker
network, arrives from the gateway, so it is opt-in. Direct access to the manager container's
address from the default bridge is already refused by Docker. After a Docker
upgrade, check the source address in the manager's access log again.

## Updates in the server images

The Wine base image is rebuilt by its maintainers now and then (the one of 25 October
2026 was still the newest at the end of that year), so the packages in it fall behind:
216 had an update by then, 187 of them for security. `images/acevo-server/Dockerfile`
installs them, and nginx, whenever there are any:

* The `updates` stage fetches the repositories' indexes on every build. When one has
  changed it makes the list of what an upgrade would install, and only that list leaves
  the stage. So a build with nothing to install keeps the image's id, and no server is
  recreated for it. Checked by running the stage again (same id) and by changing one
  version in the list (new id).
* There is no version to bump, and a build needs Ubuntu's and nginx's repositories to be
  reachable.
* Wine is held: it changes only with the base image.
* Updates Ubuntu is still phasing in are left out, as which machines get those is a
  draw. Security updates are never phased.

It makes the image about 1 GB larger, as the replaced files stay in the base's layers.

Assetto Corsa's image has the same `updates` stage, for Ubuntu only. There is usually
little in it, as Microsoft rebuilds its .NET image often, and that alone gives a build a
new id. Its `apt-get update` has `--error-on=any`: otherwise a repository that cannot be
reached is only a warning, and the list would be empty as if there were no updates.

## No root in server containers

Assetto Corsa's containers run as `SERVER_UID` from the start, and the image has no setuid
or setgid programs left (`su`, `mount` and the like), so a bug in one of those is no way
to root. AC EVO's image has none either (the base's entrypoint does its work as root
before it starts the game, and needs none of them), but it needs more: the docker-wine
base adds `wineuser` to the `sudo` group with the password `wineuser`. Its containers are
created with `USER_SUDO=no`, which takes it out of the group on each start. `_stale`
recreates a container made without it.

`no-new-privileges` would also block other setuid programs, but cannot be used:
under snap Docker with AppArmor (Docker 29.10, kernel 5.15), a container with it
fails with `exec ...: operation not permitted`.

## Players list

The HTTP port only counts players, so their names, cars and lap times come from the
server's console log. `games/acevo_log.py` (`AcEvoRoster`) rebuilds the list from it.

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

Each server's cap is `log_max_mb` in its `instance.json` (default 1000). Unfiltered,
nearly all of a busy log at the default levels would be the messages channel. `ServerWorldTime` (an info
line and its debug payload) is logged four times a second per connected client:
about 5 MB an hour each, and exactly linear (8.0 clock lines a second with one
driver, 23.6 with three). Car state updates relayed between clients grow with the
number of pairs: 0.1 MB an hour of them with one driver, 2.9 with three. In total one
driver wrote 5.7 MB an hour and three wrote 22.5, measured in freeroam after their
join bursts (a join or car change logs several 8 KB payloads). An empty server writes
about 5 MB a day, plus about 140 KB per start. These are Docker's json-file sizes,
about 1.8 times the text, because each line is wrapped in JSON and the payloads'
quotes are escaped. A run's whole log is replayed through the parser on every manager
restart; the parser reads about 88 MB of text a second, so a full log takes it about
6 s.

So the entrypoint pipes the server through `shared/acevo_log_filter.py` before Docker
stores anything, unless `Debug.KeepAllMessages` is set (`acevo_args.filters_messages`,
asked with `--filters-messages`). It drops the messages channel's trace, debug and
info lines except player updates that are news: a car it has not let through for
that driver since they joined. That removes the copies sent to each client, and the
list of everyone already on that a newcomer is sent, which at 500 players (freeroam
allows that many) would be a line of about 250 KB per join. To match the Players
list it forgets a driver on their leave line and everyone on `Start Server`, matching
both loosely, since forgetting too often only keeps more. `tests/test_log_filter.py`
checks that the Players list reads the same from a filtered log as from a full one,
line by line; on the recorded three-driver log the filter took 21.1 MB an hour down
to 0.4 with no difference in the list.

The server writes into a named pipe, not a `|`, so `$!` stays the server's pid for
the shutdown trap. Should the filter die, `cat` takes over the pipe: a pipe with no
reader would kill the server on its next write. Verified in a real container:
filtering, a stop (0.3 s), a start with everything kept, a restart over the old
pipe, and the server exiting by itself.

The container gets json-file `max-file: 5` and `max-size: ceil(mb / 5)m`: Docker deletes the oldest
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
| `clientTcp: submitted command payload {"added":[...],"updated":[...],...}` | messages, Debug | A player update: `car_name`, `car_id` and `net_id_string` (the Steam ID) per player. |
| `[entrypoint] starting <exe> (WINEDEBUG=...; extra args: <flags>)` | none | The log flags this run was started with. Printed before `Start Server`. |

Drivers are keyed by Steam ID, not by car, because a respawn gives the same driver a
new car id. Lap stats outlive a disconnect, so a driver who rejoins in the same
session keeps their best lap.

The leaderboard block is protobuf text format over several lines, and only the first
has the log prefix; it ends with a blank line. Its `car_id {a, b}` is the car id as
two decimal 64-bit halves, which joined as hex give the id the other lines print; the
parser keys cars by the two halves as numbers, so how the hex is padded does not
matter. `car_state.last_lap.flags` is 2 for a clean lap and 1 for a cut one, which
the server also leaves out of `best_personal_lap`. Every block repeats the verdict,
so only the first one after a lap counts. At gameplay Info there are no blocks: laps
stay unjudged and all of them count toward Best, which is why gameplay defaults to
Debug.

`tests/fixtures/logs/` holds real captures with names, Steam IDs and car ids
replaced. Keep any new capture anonymized the same way.

### Which car a driver is in

No plain line names the model: the join line's car id is a random GUID. Only the
messages channel at Debug does, in the player update (`PlatformNetPlayerUpdate`) the
server sends its clients 5 to 20 seconds after a join, or about 3 after a car change.
Seen on 0.10.1 in freeroam and practice with one driver connected; a race weekend is
untested. `GameCarCreatedEvent`, logged just before it, also carries the mechanical
preset id, in a payload of about 8 KB; the list does not use it.

Each driver's name is kept with the car id it names, and shown only while that is
still their car: a driver who changes car shows none until the new car's update
arrives, never the old one. It goes when they leave.

Whether to tell the user why cars are missing is decided from the running server's
log, not its saved config, which only applies from the next Restart: the
entrypoint's `extra args` line gives the run's flags (`AcEvoRoster.reports_cars`). If that
line has rotated away, a messages line at Debug or Trace still shows cars are on;
with neither, the list gives no advice. The advice itself is `acevo.cars_advice`.

### Avatars

The log has each driver's Steam ID but not their avatar. The list shows
`/steam/avatars/<id>` for each `Driver.steam_id`, which
`services/avatars.py` answers. It finds the avatar's URL in one of two places, then
fetches the image the same way:

| | With `STEAM_API_KEY` | Without |
|---|---|---|
| Asks | `api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/` | `steamcommunity.com/profiles/<id>?xml=1` |
| Reads | `response.players[]`, the entry whose `steamid` is this player | `<avatarMedium>` |
| Limit | 100,000 calls a day per key | per IP and unpublished; has answered this manager 429 |
| Unknown ID | left out of `players` | an `<error>` document |

Both name the avatar of a private profile, and both give the 64 px one, which stays
sharp at 24 px on a high-DPI screen. One player per call: images load lazily and are
kept an hour, so even 500 players is about 12,000 calls a day. A refused key does
**not** fall back to the profile page, which would hide the mistake and lean on the
limit the key exists to avoid.

The manager fetches it, not the browser, for three reasons: neither answer has CORS
headers, so a browser could not read it; a browser never contacts Steam; and one with
no internet access still gets avatars if the manager has it.

An avatar is kept in memory for an hour and a failure for five minutes, so an offline
manager does not wait on Steam for every row of every refresh. The browser is told to
cache either for as long, which is what keeps the 5 s re-render from asking again.
A failure, an unknown ID or an answer from Steam that cannot be read gets
`static/avatar.svg`. Only an `https` image on `*.steamstatic.com` is fetched, and
only JPEG, PNG, GIF or WebP is served: an SVG from the manager's own origin could
carry script.

When Steam says to stop, every lookup pauses, not just that player's, so retries do
not prolong the block: a 429 from either source for its `Retry-After` in seconds
(between a minute and an hour) or else 10 minutes, and a 403 to a key for an hour.
Only the lookup's refusals count. The CDN can 403 a missing image, which says nothing
about the key. Cached avatars still show during a pause, and each pause logs one
warning.

The Web API takes the key in the query string, so no URL and no exception carrying one
is logged, `http_get`'s errors leave the URL out, and `Settings` keeps the key out of
its `repr`.

In tests, `FakeSteamWeb` (`tests/fakes.py`) stands in for Steam, Web API included, and
refuses any URL it has not been given.

## Tests

The suite runs inside `acevo-manager-test:latest` (the `test` stage of
`manager/Dockerfile`, built by `scripts/test.sh`), but the tests themselves need
neither a Docker daemon, a game install, a Steam account nor internet access.
They run against:

* `tests/fixtures/game/` -- a miniature dedicated-server install (a few cars and
  tracks, same file shapes as the real one);
* `tests/fixtures/ac_game/` -- the same for the original game, whose install lacks
  names, pit counts and skins;
* `tests/fixtures/logs/` -- anonymized server logs for the Players list parser;
* `FakeDocker` (`tests/fakes.py`) -- an in-memory daemon that fails loudly if any
  code path tries to reach a real one. Its log follows stay open while the container
  runs and end when it stops, as the daemon's do;
* `StubDockerClient` -- just enough of docker-py's client for `DockerController`'s
  own logic (creating, staleness) to run with no daemon;
* `StubGameServer` -- answers like a server's HTTP status port, for player counts;
* `FakeSteamWeb` -- Steam's profile documents, Web API and avatar CDN, for the
  Players list's avatars: offline for any player not given one, and able to
  rate-limit or refuse a key;
* `tests/fake_steamcmd/steamcmd.sh` -- prompts for Steam Guard like the real thing.

| Layer | Where | What |
|---|---|---|
| Unit | `tests/test_*.py` | encoder, packfiles, mod store, log parser, roster watcher, avatars, player history, steamcmd job, helpers |
| Routes | `tests/test_*_routes.py` | every route and error path, in-process |
| Browser | `tests/browser/` | every page in headless Chromium: clicks, swaps, streams, dialogs |
| End to end | `tests/test_steam_e2e.py` | real uvicorn + steamcmd under a pty |
| Real install | `tests/test_real_library.py` | the routes against `STEAM_LIBRARY_DIR`; skipped without it |

Chromium and its system libraries are baked into the test image (`playwright
install --with-deps chromium` at build time), so there is nothing to install on
the host. `scripts/test.sh` bind-mounts an existing `KSPKG` or
`STEAM_LIBRARY_DIR` read-only into the container at `/mnt/kspkg/...` and
`/mnt/library`; a path that does not exist is passed through unmounted, and the
opt-in tests skip.
