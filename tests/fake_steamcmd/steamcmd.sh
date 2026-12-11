#!/bin/bash
# Fake steamcmd for tests and manual UI runs.
#
# It reproduces the behaviour the manager depends on: streamed progress output,
# a Steam Guard prompt written WITHOUT a trailing newline, one line of code read
# back from stdin, then completion. Point a Steam library's steamcmd/ directory
# at a copy of this file and SteamCmd.ensure_installed will use it instead of
# downloading the real binary.
#
# Knobs, from the environment or a fake.env file sitting next to this script
# (KEY=VALUE lines; the file is what to use when driving it over HTTP, since
# the server process's environment is fixed at launch):
#   FAKE_STEP_LINES   lines per progress batch (default 5)
#   FAKE_STEP_DELAY   seconds between lines    (default 0.05)
#   FAKE_NEEDS_GUARD  1 = prompt for a code    (default 1)
#   FAKE_EXIT         exit status              (default 0)
set -u

cd "$(dirname "$0")"
[ -f fake.env ] && . ./fake.env

STEP_LINES=${FAKE_STEP_LINES:-5}
STEP_DELAY=${FAKE_STEP_DELAY:-0.05}
NEEDS_GUARD=${FAKE_NEEDS_GUARD:-1}
EXIT=${FAKE_EXIT:-0}

batch() {
  local label=$1 i
  for ((i = 1; i <= STEP_LINES; i++)); do
    printf '%s %d/%d\n' "$label" "$i" "$STEP_LINES"
    sleep "$STEP_DELAY"
  done
}

echo "Fetching package list ........... OK"
batch "Downloading update"

if [ "$NEEDS_GUARD" = "1" ]; then
  # Mirrors steamcmd's prompt: no trailing newline, then block for the code.
  printf 'Login: Steam Guard code: '
  read -r code
  echo "Guard code accepted: $code"
fi

batch "Verifying update"
echo "Success. App is up to date."
exit "$EXIT"
