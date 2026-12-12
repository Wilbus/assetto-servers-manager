#!/usr/bin/env bash
# Run the test suite in a project-local virtualenv.
#
#     scripts/test.sh                      # everything, including browser tests
#     scripts/test.sh -m "not browser"     # fast loop: no Chromium
#     scripts/test.sh tests/browser -k edit --headed   # watch a browser test run
#
# Arguments are passed straight to pytest. The venv is created on first run and
# re-synced whenever requirements change. If Chromium fails to launch for want of
# system libraries, install them once with:
#     sudo .venv/bin/playwright install-deps chromium
set -euo pipefail

cd "$(dirname "$0")/.."
VENV=.venv
STAMP="$VENV/.requirements.sha"

if [ ! -x "$VENV/bin/python" ]; then
    echo "==> creating $VENV"
    python3 -m venv "$VENV"
fi

want="$(cat requirements-dev.txt manager/requirements.txt | sha256sum | cut -d' ' -f1)"
if [ "$(cat "$STAMP" 2>/dev/null)" != "$want" ]; then
    echo "==> installing dev requirements"
    "$VENV/bin/pip" install --quiet --upgrade pip
    "$VENV/bin/pip" install --quiet -r requirements-dev.txt
    echo "==> installing Chromium for Playwright"
    "$VENV/bin/python" -m playwright install chromium
    echo "$want" > "$STAMP"
fi

exec "$VENV/bin/python" -m pytest "$@"
