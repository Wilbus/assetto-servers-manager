#!/usr/bin/env bash
# Launch one Assetto Corsa EVO dedicated server in the foreground.
#
# The launch arguments are regenerated from /config/server_launcher.json on every
# start, which is what lets the manager apply a config edit with a plain `docker
# restart` instead of recreating the container.
set -euo pipefail

CONFIG="${CONFIG:-/config/server_launcher.json}"
GAME_DIR="${GAME_DIR:?GAME_DIR must point at the installed dedicated server}"
EXE="${GAME_EXE:-AssettoCorsaEVOServer.exe}"

log () { echo "[entrypoint] $*"; }

[ -f "$CONFIG" ] || { log "ERROR: no config at $CONFIG"; exit 1; }
[ -f "$GAME_DIR/$EXE" ] || { log "ERROR: $EXE not found in $GAME_DIR"; exit 1; }

# The server is headless: no Xvfb, no xrdp, no X server of any kind. If someone
# re-enables Xvfb, wait for its socket -- the upstream docker-wine entrypoint
# starts it with `nohup ... &` and execs immediately, so it races.
if [ "${USE_XVFB:-no}" = "yes" ]; then
    socket="/tmp/.X11-unix/X${DISPLAY#:}"
    for _ in $(seq 1 50); do
        [ -S "$socket" ] && break
        sleep 0.1
    done
    [ -S "$socket" ] || log "WARNING: $socket never appeared, starting anyway"
fi

# On a container's first start the WINEPREFIX does not exist yet, and launching
# the game immediately races wineboot's background prefix creation: the server
# loads its config, then hangs and eventually crashes. Build the prefix first and
# wait for wineserver to go idle before starting anything real.
if [ ! -d "${WINEPREFIX}/drive_c" ]; then
    log "initialising wine prefix at ${WINEPREFIX} (first start, takes a moment)"
    wineboot --init >/dev/null 2>&1 || true
    wineserver -w
    log "wine prefix ready"
fi

# Modded cars live in the wine prefix, which is rebuilt whenever the container is,
# so the manager bind-mounts this instance's mod set at /mods and we link it in.
#
# The folder is <Saved Games>\ACE-Server\mods: ServerLauncher.dll builds that path
# from the SavedGames known folder, and the server exe confirms the same root by
# writing its crash dumps to Saved Games\ACE-Server\crashdumps. Observed loading
# from here -- a malformed .kspkg in this folder aborts the server with "Couldn't
# read file table from packfile", which is the game telling us it read the mount.
#
# After wineboot, never before: the directories have to be created as this user,
# and a bind mount straight into the prefix would have Docker create it as root.
MODS_DIR="${WINEPREFIX}/drive_c/users/${USER:-wineuser}/Saved Games/ACE-Server/mods"
if [ -d /mods ]; then
    mkdir -p "$(dirname "$MODS_DIR")"
    ln -sfn /mods "$MODS_DIR"
    log "linked $MODS_DIR -> /mods ($(find /mods -type f | wc -l) file(s))"
else
    log "no /mods mount; modded cars will not be available"
fi

log "generating launch arguments from $CONFIG"
mapfile -t GAME_ARGS < <(python3 /opt/acevo/acevo_args.py -c "$CONFIG" --game-dir "$GAME_DIR" --argv)
[ "${#GAME_ARGS[@]}" -ge 4 ] || { log "ERROR: expected at least 4 launch args, got ${#GAME_ARGS[@]}"; exit 1; }

# `docker stop` sends SIGTERM to this script, not to the Windows process. Tearing
# down the wineserver is what actually stops the game; without this the container
# waits out the full stop timeout and gets SIGKILLed.
game_pid=""
reader_pid=""

# Let the reader finish the server's output before the container goes. Closing our
# own write end is what tells it there is nothing more coming, and waiting for it
# is what keeps the server's last lines out of the void -- and keeps "server
# exited" from printing ahead of them.
#
# The reader only sees EOF once every writer of the pipe is gone, so whatever is
# called before this must have let go of the write end. shutdown() does; so does
# the wineserver teardown below, for a server that exited by itself.
drain () {
    exec 3>&-
    if [ -n "$reader_pid" ]; then
        wait "$reader_pid" 2>/dev/null
        reader_pid=""
    fi
}

shutdown () {
    log "received SIGTERM, shutting down"
    [ -n "$game_pid" ] && kill -TERM "$game_pid" 2>/dev/null || true
    wineserver -k 2>/dev/null || true
    wait "$game_pid" 2>/dev/null || true
    drain
    exit 0
}
trap shutdown TERM INT

# The image silences wine (-all); the instance's Debug settings can turn it up.
WINEDEBUG="$(python3 /opt/acevo/acevo_args.py -c "$CONFIG" --wine-debug)"
export WINEDEBUG

# Docker publishes the config's HttpPort to this proxy, not to the game: see
# status_proxy.conf. Its lines go straight to the container's log, not through the
# server's pipe, so nothing here can hold that open. Should it not start, the server
# still does: only the player count is lost. nginx logs a bad request as it came, so
# what is not printable is replaced before it can reach a terminal.
http_port="$(python3 /opt/acevo/acevo_args.py -c "$CONFIG" --http-port)"
proxy_conf=/tmp/acevo-status-proxy.conf
sed "s/@GAME_HTTP_PORT@/$http_port/" /opt/acevo/status_proxy.conf > "$proxy_conf"
nginx -e stderr -c "$proxy_conf" -g 'daemon off;' \
    > >(LC_ALL=C sed -u 's/[^[:print:]]/?/g; s/^/[proxy] /') 2>&1 &

cd "$GAME_DIR"
# The manager's Players list reads this line for the run's log flags.
log "starting $EXE (WINEDEBUG=$WINEDEBUG; extra args: ${GAME_ARGS[*]:4})"

# The server's output always goes through a named pipe, whether or not the log
# filter is on. That is what lets the manager write a line into this server's log
# from outside it -- the warning before a scheduled restart, see
# DockerController.announce -- and it is a `|` with one difference that matters
# here: $! stays the server's pid for the trap below.
#
# Something must always be reading the pipe. With nothing reading it, the
# server's next write would kill it, so the filter is followed by `cat` should it
# ever fail, and the unfiltered case reads through `cat` itself.
output=/tmp/acevo-server-output
rm -f "$output"
mkfifo "$output"
if [ "$(python3 /opt/acevo/acevo_args.py -c "$CONFIG" --filters-messages)" = yes ]; then
    # At Debug the messages channel's routine traffic is nearly all of a busy
    # server's log, and grows faster than the number of drivers, so it is dropped
    # here, before Docker stores it (see acevo_log_filter.py).
    log "dropping the messages channel's routine lines (Debug: Keep the full messages log)"
    { python3 /opt/acevo/acevo_log_filter.py || cat; } < "$output" &
else
    cat < "$output" &
fi
reader_pid=$!

# This script holds the pipe's write end open for the whole run, and the server
# is started with that end closed so nothing it spawns inherits it. A reader only
# sees EOF once every writer is gone, and without this the reader could finish on
# the manager's one-line note -- or on the first byte of anything -- and exit,
# leaving the server blocked for good opening a pipe nobody reads while the
# container still reports itself running.
exec 3>"$output"

wine "$GAME_DIR/$EXE" "${GAME_ARGS[@]}" > "$output" 2>&1 3>&- &
game_pid=$!

# `wait` on its own swallows signals until the child exits; loop so the trap runs.
while kill -0 "$game_pid" 2>/dev/null; do
    wait "$game_pid" && rc=$? || rc=$?
    # wait returns >128 when interrupted by a signal rather than child exit
    [ "${rc:-0}" -le 128 ] && break
done
# The server is gone, but a wine helper of its may still hold the pipe's write
# end, and the reader would wait for it for as long as the container lives. A
# container can only be restarted once it exits, and hanging here is what would
# keep it from exiting: the server would be down while its card said it was running,
# whatever the restart policy. Tearing the wineserver down is what shutdown()
# does for a stop; this is the same for an exit that came on its own.
wineserver -k 2>/dev/null || true
drain
log "server exited with status ${rc:-0}"
exit "${rc:-0}"
