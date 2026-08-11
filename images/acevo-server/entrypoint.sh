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

log "generating launch arguments from $CONFIG"
mapfile -t GAME_ARGS < <(python3 /opt/acevo/acevo_args.py -c "$CONFIG" --argv)
[ "${#GAME_ARGS[@]}" -eq 4 ] || { log "ERROR: expected 4 launch args, got ${#GAME_ARGS[@]}"; exit 1; }

# `docker stop` sends SIGTERM to this script, not to the Windows process. Tearing
# down the wineserver is what actually stops the game; without this the container
# waits out the full stop timeout and gets SIGKILLed.
game_pid=""
shutdown () {
    log "received SIGTERM, shutting down"
    [ -n "$game_pid" ] && kill -TERM "$game_pid" 2>/dev/null || true
    wineserver -k 2>/dev/null || true
    wait "$game_pid" 2>/dev/null || true
    exit 0
}
trap shutdown TERM INT

cd "$GAME_DIR"
log "starting $EXE"
wine "$GAME_DIR/$EXE" "${GAME_ARGS[@]}" 2>&1 &
game_pid=$!

# `wait` on its own swallows signals until the child exits; loop so the trap runs.
while kill -0 "$game_pid" 2>/dev/null; do
    wait "$game_pid" && rc=$? || rc=$?
    # wait returns >128 when interrupted by a signal rather than child exit
    [ "${rc:-0}" -le 128 ] && break
done
log "server exited with status ${rc:-0}"
exit "${rc:-0}"
