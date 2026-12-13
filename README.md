# AC EVO Server Manager

A self-hosted control plane for Assetto Corsa EVO dedicated servers, which are
Windows-only and run here under Wine. A password-protected web GUI creates, edits,
starts, stops and removes servers; each server runs in its own container.

Working on the code? See [CLAUDE.md](CLAUDE.md) for development notes.

## How it fits together

```
acevo-manager  (the only long-running service)
├── web GUI                              :8080
├── steamcmd                             → installs into the Steam library
└── Docker socket
    ├── acevo-<instance-a>   wine AssettoCorsaEVOServer.exe   9700/8081
    ├── acevo-<instance-b>   wine AssettoCorsaEVOServer.exe   9701/8082
    └── ...                  one container per server
```

* Each server's config lives on disk under `data/instances/<id>/`. Restarting or
  crashing the manager does not disturb running servers, and the GUI picks them
  straight back up.
* A config edit applies with **Save**, then **Restart**. When a change needs a new
  container (the log size limit changed, the server image was rebuilt, or an older
  container lacks the mods folder or host networking), Restart recreates it, and the
  edit page says so beforehand.

## Setup

```bash
cp .env.example .env      # set ADMIN_PASSWORD, SESSION_SECRET, STEAM_*, STEAM_LIBRARY_DIR
                          # (STEAM_API_KEY is optional: see Player count)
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
└── steamapps/common/Assetto Corsa EVO Dedicated Server/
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

When steamcmd asks for a Steam Guard code, a code box appears on the Steam page.
The sentry file persists in the library, so this is asked once per library rather
than once per run.

### Updating

After pulling a new version, rebuild and restart the manager:

```bash
./build.sh
docker compose up -d
```

Existing server containers keep running the old server image until they are
recreated. Their config is on disk, so removing the container and pressing
**Start** in the GUI is safe:

```bash
docker rm -f acevo-<id>
```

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
page.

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
every other instance.

Restricting the grid works exactly as it does for stock cars: the server advertises
the selected cars in its listing and enforces them at handshake. A client picking an
unlisted car is refused whether it is modded or not.

Deleting a package that an instance still selects makes that instance refuse to
start, naming the car. That is deliberate — the alternative is a server
advertising content no client can load.

Mods are read at process start, so changes need a **Restart**. Containers created
before the mods mount existed have to be *recreated*; the edit page says so when
that applies.

### When a mod does not work

**"Wrong car selected" when joining.** A car id is the mod's *mechanical preset*,
not its content folder name, and offering the folder name gets this error. The
manager reads the preset ids out of the `.kspkg`, and one mod can declare several,
each a separately selectable car. The Mods page flags a package when:

* the packfile declares no presets, so the id fell back to the file name — very
  likely to produce this error;
* a `.json` shipped with the mod names cars that are not among the packfile's
  presets. A shipped `.json` always wins: it is checked, never regenerated.

Ids can be corrected on the Mods page (comma-separated for several), which rewrites
the definition and re-syncs every instance. **Re-read from packfile** rebuilds an
auto-generated definition, keeping the car id; it is worth doing after updating,
since newer builds read more out of a packfile.

**The server dies on start with `Couldn't read file table from packfile`.** One of
its selected mods has a bad `.kspkg`. Re-upload it, or deselect its cars.

## Player count

Each server card shows a live `players / max` count, asked of the server itself
through its HTTP port (`HttpPort` in its config).

A running server that does not answer shows `? / max`: it is still starting, or the
manager cannot reach the host. Servers use host networking, so the manager looks for
them at `host.docker.internal` (the Docker host); set `GAME_HOST` in `.env` to
override it.

The card's **Players** button lists who is connected, the car each one is in and, in
sessions with lap times, their laps. All of it is read from the server's log, and
cars need the **messages** log level at **Debug** (or Trace), which is the default.
Servers whose messages level was never changed move to Debug on their next Restart.
Any other level is allowed, but the edit page warns about it, and the Players list
says so when the running server was started without it. A change applies with Save,
then Restart. A car appears 5 to 20 seconds after its driver joins, and about 3
seconds after a car change.

Each driver's Steam avatar is shown beside their name. The manager fetches it from
Steam, so it needs internet access for that, though the browser does not. Without
it, or for a profile Steam cannot find, a grey placeholder shows instead.

For reliable avatars, set `STEAM_API_KEY` in `.env` to a Steam Web API key. Get one
at <https://steamcommunity.com/dev/apikey>; the domain it asks for can be anything.
The account needs the Steam Guard Mobile Authenticator and at least $5 spent in the
Steam store. Without a key the manager reads Steam's public profile pages, which
Steam rate-limits per IP: when it does, avatars show as placeholders and lookups pause
for about 10 minutes. A key Steam refuses is reported in the manager's log
(`docker compose logs manager`). Treat the key like a password: anyone holding it can
read the account's trade offers. A change applies with `docker compose up -d`.

At Debug the messages channel would fill the log fast, so each server drops its
routine traffic (clock updates, car state passed between drivers) before it reaches
the log, keeping only the player updates the Players list reads and anything at
warning or above. That brings three drivers from about 21 MB an hour to 0.4. An
empty server writes about 5 MB a day. Each server keeps up to **Log size limit
(MB)** of log, 1000 by default, and deletes the oldest first. A server that already
has a limit saved keeps it.

To see everything the channel logs, tick **Keep the full messages log** on the
server's Debug card (below). It is for debugging only: each driver then adds about
5 MB an hour, and car updates passed between drivers add more as the server fills
(one driver wrote 6 MB an hour, three wrote 22), so a full freeroam server could log
gigabytes an hour.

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

Server containers use the host's network, so each server binds its configured ports
directly: forward exactly those. Nothing is published through Docker, because its
NAT fails the same UDP probe even when the port is open.

The HTTP port must differ from the TCP port, since both are TCP listeners.

The manager rejects a config whose ports collide with another instance or with a
port another container publishes. It cannot see ports held by other processes on
the host, so a server that collides with one fails to bind: check its log.

## Debugging a crash

Each server's edit page has a **Debug** card. All three settings are off by default,
and a change applies with Save, then Restart.

| Setting | Effect |
|---|---|
| Crash dump for every exception | Passes `-veh_crashdumps` to the server. Dumps go to `Saved Games\ACE-Server\crashdumps` inside the container. |
| Wine debug output | Sets `WINEDEBUG`. **Errors** is `err+all,fixme-all`; the last choice adds `+seh`, which traces every exception and is very noisy. |
| Keep the full messages log | Stops dropping the messages channel's routine lines (clock updates, car state) from the log. Can mean gigabytes an hour on a busy server. |

Extra output lands in the container log (the **Logs** page). The log and dumps
survive a restart, but not the container: copy the dumps out before deleting or
recreating a server.

```bash
docker cp "acevo-<id>:/home/wineuser/.wine/drive_c/users/wineuser/Saved Games/ACE-Server/crashdumps" .
```

Expect lag and large logs with everything on, so turn it off once the crash is
caught.

## Security

The manager mounts `/var/run/docker.sock`, which is **root-equivalent on the
host**. Keep `MANAGER_BIND=127.0.0.1`, or put a reverse proxy with TLS in front.
Do not expose it to the internet on the strength of the admin password alone.

`data/` holds admin passwords in each instance's config and is gitignored, as is
`.env`.
