# Assetto Server Manager

A self-hosted control plane for dedicated servers of two games:

* **Assetto Corsa EVO**, whose server is Windows-only and runs here under Wine;
* the original **Assetto Corsa**, hosted with
  [AssettoServer](https://assettoserver.org).

A password-protected web GUI creates, edits, starts, stops and removes servers; each
server runs in its own container.

Working on the code? See [CLAUDE.md](CLAUDE.md) for development notes.

## Setup

```bash
cp .env.example .env      # set ADMIN_PASSWORD, SESSION_SECRET, STEAM_*, STEAM_LIBRARY_DIR
                          # (STEAM_API_KEY is optional: see Player count)
./build.sh                # builds the images
docker compose up -d
```

Then open the GUI (`http://127.0.0.1:8080` by default), and use **Steam → Install**
for each game that is not already in your library. **New server** asks which game it
is for; that cannot be changed later.

After editing a server, **Save**, then **Restart** to apply the change. Restarting
the manager does not disturb running servers. Each box on the edit page collapses
to its heading with the button in its corner, and nothing you collapse is left out
of a save.

### The Steam library

`STEAM_LIBRARY_DIR` is any host directory, on any disk, with room for the games; it
does not need to be inside this repo, and it may start out empty.

To run servers on different game builds, set `steam_library` in a server's
`data/instances/<id>/instance.json` to another library. Keep it *under*
`STEAM_LIBRARY_DIR` so the manager can still read its car and track lists.

### Steam Guard

The dedicated servers are licence-gated, so anonymous login does not work — you need
an account that owns the game (use a dedicated one, not your main).

When a Steam Guard code is needed, a code box appears on the Steam page. It is
asked once per library.

### Updating

After pulling a new version, rebuild and restart the manager:

```bash
./build.sh
docker compose up -d
```

Running servers carry on as they are. When the update changes the server image, each
one picks it up on its next **Restart**, which also clears its log.

`./build.sh` also installs the security updates for what the servers run on:

* AC EVO: Ubuntu's, and the newest stable release of the nginx in front of their HTTP port.
* Assetto Corsa: Ubuntu's, and Microsoft's for the .NET that AssettoServer runs on.

Run it now and then, and after an nginx
[security advisory](https://nginx.org/en/security_advisories.html) or a
[.NET security release](https://github.com/dotnet/announcements/labels/Security). When
there is nothing new, an image stays as it is. Otherwise each of its servers moves to it on
its next restart, scheduled ones included. To see the version a server is running:

```bash
docker exec acevo-<server id> nginx -v                 # AC EVO
docker exec acevo-<server id> dotnet --list-runtimes   # Assetto Corsa
```

## Assetto Corsa servers

A new server is ready to start if the stock content is installed: practice at Magione,
ten slots of one car and a random admin password. Its settings page has:

* **Track and weather.** *Use WeatherFX* gives rain and smooth changes, for players
  with Custom Shaders Patch. Under *More weathers to pick from*, tick others for the
  server to choose from at random each time it starts. The *vary by* fields do the
  same for temperatures and wind.
* **Sessions.** AssettoServer calls qualifying and races experimental. Practice and
  free roam are what it does best. A pit window makes every driver stop between two
  laps, or two minutes of a race by time.
* **Cars.** Give each car a number of slots. The count beside the heading compares
  the total with the track's pits, when the track says how many it has. Skins are
  handed out by themselves. Steam IDs under *Reserved for* each keep one of that
  car's slots for that player, even when the server is otherwise full.
* **Mod downloads.** Where players can get the mods this server uses; see
  [Letting players download them](#letting-players-download-them).
* **Custom Shaders Patch.** Whether players need it, and which version at least. To
  players without it, the track shows as missing. *Extra options* takes the patch's
  [server options](https://github.com/ac-custom-shaders-patch/acc-extension-config/wiki/Misc-%E2%80%93-Server-extra-options),
  such as teleport points or a pit speed limit.
* **AI traffic**, on tracks that have an AI line. Pick which cars drive as traffic in
  the Cars table, then a **Density**: *Light*, *Medium* or *Heavy*. A player never sees
  more traffic cars than traffic has slots, so give it 52 slots for *Light* and 104 for
  the other two; with fewer, the page says so. To set the number of cars and the gaps
  yourself, open *Density settings, one by one*. If the track came with an
  `extra_cfg.yml`, copy its `AiParams`: each field shows the name it has there.

  With *Two-way traffic* on but nobody coming the other way, raise the *Lane width*
  under *Fine-tuning*: 5.61 works on some highway tracks. After you change either,
  the next start can take a minute longer.

The stock cars and tracks come from **Steam → Install**. Without them, a server can
still run on mods.

Not available for this game: the list of connected drivers (the **Players** button
opens the [history](#history)), and restart warnings in the game's chat.

To be an admin in game, type `/admin` and the server's admin password in the chat.
Plugins and settings the page does not have can be added by hand, in the server's
`data/instances/<id>/assetto_corsa.json`. They are kept when you save the page:

```json
"Extra": { "EnablePlugins": ["RandomWeatherPlugin"], "MaxPing": 400 },
"Plugins": { "RandomWeatherConfiguration": { "MinWeatherDurationMinutes": 10 } }
```

`Extra` takes what AssettoServer documents for `extra_cfg.yml`, and `Plugins` each
plugin's own settings. The `AiParams` in it are the AI traffic settings from the page;
add any others there. Plugins that do not come with AssettoServer go in
`data/instances/<id>/server/plugins/`.

## Assetto Corsa mods

Upload cars and tracks on the **Mods** page, on the **Assetto Corsa** tab, then pick
them on a server's settings page and **Restart** it.

Only a `.zip` is accepted. Unpack a `.7z` or `.rar` and zip the car or track *folder*:
its name is the id that players must have too, so a zip of only what is inside it is
refused. One zip can hold several cars and tracks, at any depth. 
The page lists cars and tracks in separate sections that collapse. Click a mod to see its
specs, description, layouts and the button to delete it. Deleting removes everything that
came in the same zip, and says so first.

A mod's own picture is shown if it has one. Mods uploaded before pictures were kept have
none: upload the same zip, with the same file name, again to add them. Nothing else about
the mod changes, so servers can go on using it.

Just the few files a server reads are kept, and a picture, without the models and textures. A
mod cannot replace a stock car or track. If you delete a mod a server still uses, that
server refuses to start and names what is missing.

### Letting players download them

A server cannot send mods by itself, but it can tell Content Manager where they are:

1. Put each mod's archive somewhere players can download it: Google Drive, Mega,
   MediaFire, Dropbox, OneDrive or any direct link.
2. On the server's settings page, paste the link under **Mod downloads**. There is a
   row for each mod the server uses.
3. **Save**, then **Restart**.

A player who lacks a mod then gets an **Install missing content** button on the
server's page in Content Manager. It is always their click: nothing installs by
itself. Players who use the game's own launcher do not get the button.

With a **Version required**, players who have an older version are offered the update.
The links can be read by anyone who can reach the server, even one with a password,
so do not use a private one. The HTTP port has to be [forwarded](#which-ports-to-forward)
for any of this to work.

## AC EVO mods

Upload mods on the **Mods** page. Each one becomes a *package*, and its cars then
appear in every server's car table, tagged `mod`. Select the cars and **Restart**
the server.

A mod is normally a `.json` declaring its cars plus a `.kspkg` holding the content.
Upload the whole thing (a zip is fine); folders inside the archive do not matter.

Plenty of mods circulate as a bare `.kspkg`. **Upload one anyway**: the manager
writes the missing definition itself, and the package is tagged `auto-generated` on
the Mods page.

Each server loads only the mods whose cars it has selected, and a player picking an
unselected car is refused, as with stock cars. If you delete a package a server
still selects, that server refuses to start and names the car.

### When a mod does not work

**"Wrong car selected" when joining.** The car id does not match the one inside the
`.kspkg` (it is often *not* the mod's folder name). The Mods page flags a package
when:

* no car id could be found in the packfile, so the file name was used;
* a `.json` shipped with the mod names cars that are not in the packfile.

Correct the ids on the Mods page (comma-separated for several). For an
`auto-generated` package, **Re-read from packfile** rebuilds the definition and
keeps the car id; it is worth doing after updating the manager.

**The server dies on start with `Couldn't read file table from packfile`.** One of
its selected mods has a bad `.kspkg`. Re-upload it, or deselect its cars.

## Moving a server to another host

1. On the server's settings page, under **Instance**, press **Export**. The file has
   everything saved for that server, for either game: settings, passwords, download
   links, log size limit and restart schedule.
2. On the other host's manager, open **New server** and pick the file under **Import a
   server**.
3. Upload the mods the server uses on that host's **Mods** page. The new server's
   settings page lists what is still missing, and any port that is already in use.
4. [Forward the ports](#which-ports-to-forward) to the new host.

Importing always adds a new server, so on the same host it makes a copy. Mods, logs,
the player count history and the admin and ban lists are not in the file. A restart
schedule without a time zone follows the new manager's.

Keep the file private: anyone who has it can read the server's passwords.

## Player count

Each server card shows a live `players / max` count. A running server showing
`? / max` is either still starting or cannot be reached by the manager; if it stays
that way, set `GAME_HOST` in `.env` to the Docker host's address.

Strangers on the internet also send requests to that port. On an AC EVO server, the ones
that were refused or broke off are in its log as `[proxy]` lines, with their address.

On an AC EVO server, the card's **Players** button lists who is connected, the car
each one is in and, in sessions with lap times, their laps. Cars need the server's **messages** log level
at **Debug** (the default) or Trace; the edit page and the list warn otherwise. A car
appears 5 to 20 seconds after its driver joins, and about 3 seconds after a car
change.

### History

The Players dialog's **History** tab graphs the server's player count over the last
24 hours, 7, 30 or 90 days, or all time. Hover over the graph, or use the arrow
keys, to read the count at any point. Times are in your browser's time zone.

The manager records each running server's count once a minute, whether or not
anyone has the page open. Stretches when the server was stopped, was not answering
(`? / max` on its card) or the manager was down show as gaps in the graph.

The history is kept for as long as the server exists, minute by minute for 90 days
and then as each hour's peak, about 3 MB per server plus 0.2 MB a year. It is stored
in `data/player_history.sqlite3`, survives restarts of the manager and the server,
and is deleted with the server.

### Avatars

The manager needs internet access to show drivers' Steam avatars; without it, a
grey placeholder shows instead.

For reliable avatars, set `STEAM_API_KEY` in `.env` to a Steam Web API key, then run
`docker compose up -d`. Get one at <https://steamcommunity.com/dev/apikey>; the
domain it asks for can be anything. The account needs the Steam Guard Mobile
Authenticator and at least $5 spent in the Steam store. Treat the key like a
password: anyone holding it can read the account's trade offers.

Without a key, Steam rate-limits the lookups, and avatars may show as placeholders
for about 10 minutes at a time. A key Steam refuses is reported in the manager's log
(`docker compose logs manager`).

### Log size

Each server keeps up to **Log size limit (MB)** of log, 1000 by default, and deletes
the oldest first. Routine messages-channel traffic of AC EVO is left out to save space.

Assetto Corsa servers also write a log file a day to `data/instances/<id>/server/logs/`.
Those are kept for 31 days, whatever this limit is.

## Scheduled restarts

A server can restart itself at set times. Open its **Edit** page, tick **Restart on
a schedule** in the Scheduled restart card, and set:

| Setting | |
|---|---|
| **Restart at** | One or more 24-hour times, comma separated: `04:00, 16:30`. |
| **Time zone** | The zone those times are read in, e.g. `Europe/Amsterdam`. Leave it empty for the manager's own. Type-ahead suggests names, and the hint under the field says what the zone resolves to. |
| **Warn, minutes before** | How early to write the message. Zero writes nothing. |
| **Message** | Written to the server's log ahead of the restart. `{minutes}` becomes the minutes left. |
| **Days** | None ticked means every day. |

**Save**, then the schedule is live — no restart of the server is needed. Each
server card then counts down to its next restart, and the countdown is in the
server's own time zone.

Worth knowing:

* The manager has to be running for a restart to happen, and the server has to be
  running too: a server that is stopped is left stopped, however many times its
  time comes.
* A restart that the manager missed — because it was down, or Docker was
  unreachable — is skipped rather than done late. Within about two minutes it
  still happens.
* The time zone decides when it fires, so a server set to `Europe/Amsterdam` at
  `04:00` restarts at 03:00 UTC in winter and 02:00 UTC in summer, by itself.
* The warning goes in the server's **log**, which only someone watching the
  manager can see. Drivers do not get it in game, on either game. If your players
  need telling, tell them somewhere they do look.

## Ports

### AC EVO: the UDP port must be reachable from the internet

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

### Which ports to forward

Forward exactly the ports in each server's config; they are not remapped. An Assetto
Corsa server needs all three: TCP, UDP and HTTP, which is where Content Manager reads
the server's page and its download links. The HTTP port must differ from the TCP port.
Changing a port recreates the container, which
clears its log.

The manager rejects a config whose ports collide with another server or container.
It cannot see ports held by other programs on the host, so if a server fails to
bind, check its log.

## Debugging an AC EVO crash

Each AC EVO server's edit page has a **Debug** card. All three settings are off by default,
and a change applies with Save, then Restart.

| Setting | Effect |
|---|---|
| Crash dump for every exception | The server writes a dump for every exception, not only for crashes. |
| Wine debug output | Adds Wine's errors to the log. The last choice also traces every exception, and is very noisy. |
| Keep the full messages log | Keeps the routine messages-channel traffic. Can mean gigabytes an hour on a busy server. |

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

Game servers cannot reach the host's localhost, each other, or other containers
on this machine. They can reach your network, and anything on this host that
listens on its network address or on all interfaces, including the manager if
`MANAGER_BIND` is set that way. Their published ports are open even if `ufw` blocks
them. The game runs as an unprivileged user that cannot use `sudo`.

If `MANAGER_BIND` is your LAN address, set `BLOCK_SERVER_CLIENTS=yes` in `.env` and
run `docker compose up -d` to make the manager refuse game servers. The GUI still
works from your network, and from this machine at the LAN address, but other
containers on this machine are refused too.

Leave it off with `MANAGER_BIND=127.0.0.1`: game servers cannot reach that address,
and the block would lock you out. If you change `MANAGER_BIND` from a LAN address to
`127.0.0.1`, remove `BLOCK_SERVER_CLIENTS` from `.env` before you run
`docker compose up -d`.

`data/` holds admin passwords in each instance's config and is gitignored, as is
`.env`.
