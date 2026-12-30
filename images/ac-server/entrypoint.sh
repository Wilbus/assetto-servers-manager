#!/usr/bin/env bash
# Launch one AssettoServer (original Assetto Corsa) in the foreground.
#
# The manager has written everything the server reads before it starts the
# container, so there is nothing to generate here: /config, /data/content and
# /data/system are mounted read-only. /data itself is the server's, for its log
# files, its AI line cache, plugins and the admin list. What this adds to running
# the server directly is the named pipe its output goes through.
set -euo pipefail

SERVER="${SERVER_BIN:-/app/AssettoServer}"
CONFIG_DIR="${CONFIG_DIR:-/config}"

log () { echo "[entrypoint] $*"; }

for file in server_cfg.ini entry_list.ini extra_cfg.yml; do
    [ -f "$CONFIG_DIR/$file" ] || { log "ERROR: no $file in $CONFIG_DIR"; exit 1; }
done
# The server downloads its list of track locations to this path, whatever -c says.
mkdir -p cfg

# The server keeps the lanes it has worked out in cache/, under a name made from the
# track's files alone. These settings are in there too, so without this a change of one
# would not reach the traffic. The manager writes each on a line of its own.
lanes=$(grep -oE '"(LaneWidthMeters|TwoWayTraffic|SmoothCamber)": *[^,]*' \
    "$CONFIG_DIR/extra_cfg.yml" | sort || true)
if [ "$lanes" != "$(cat cache/made-with 2>/dev/null || true)" ]; then
    rm -rf cache
    mkdir cache
    echo "$lanes" > cache/made-with
fi

server_pid=""
reader_pid=""

# Let the reader finish the server's output before the container goes: closing our
# own write end is what tells it that nothing more is coming.
drain () {
    exec 3>&-
    if [ -n "$reader_pid" ]; then
        wait "$reader_pid" 2>/dev/null || true
        reader_pid=""
    fi
}

shutdown () {
    log "received SIGTERM, shutting down"
    [ -n "$server_pid" ] && kill -TERM "$server_pid" 2>/dev/null || true
    wait "$server_pid" 2>/dev/null || true
    drain
    exit 0
}
trap shutdown TERM INT

# The server's output goes through a named pipe so that the manager can write a
# line into this log from outside: the warning before a scheduled restart, see
# DockerController.announce, which has to agree on this path. The AC EVO image
# does the same, and its entrypoint says why each part is the way it is.
output=/tmp/acevo-server-output
rm -f "$output"
mkfifo "$output"
cat < "$output" &
reader_pid=$!
# Held open for the whole run: a reader only sees EOF once every writer is gone,
# and must not finish on the manager's one line.
exec 3>"$output"

log "starting $SERVER"
# extra_cfg.yml and cm_content/ are read from the folder -c names.
"$SERVER" -c "$CONFIG_DIR/server_cfg.ini" -e "$CONFIG_DIR/entry_list.ini" \
    --plugins-from-workdir > "$output" 2>&1 3>&- &
server_pid=$!

# `wait` returns early when a signal arrives; loop so the trap runs.
while kill -0 "$server_pid" 2>/dev/null; do
    wait "$server_pid" && rc=$? || rc=$?
    [ "${rc:-0}" -le 128 ] && break
done
drain
log "server exited with status ${rc:-0}"
# It never finishes by itself, yet exits 0 when it refuses its configuration. Left
# at that, the manager would show a server that failed to start as a stopped one.
[ "${rc:-0}" -ne 0 ] || rc=1
exit "$rc"
