#!/usr/bin/env bash
# Run the test suite inside the container built from manager/Dockerfile's test
# stage: the same python:3.12-slim base, system libraries and runtime
# requirements as the production manager, plus pytest and Playwright's
# Chromium. Nothing here depends on the host's Python or OS. See
# scripts/_docker_test.sh for the image lifecycle.
#
#     scripts/test.sh                      # everything, including browser tests
#     scripts/test.sh -m "not browser"     # fast loop: no Chromium
#     scripts/test.sh tests/browser/test_edit_ui.py --headed --slowmo 300   # watch it
#     KSPKG=/path/to/mod.kspkg scripts/test.sh tests/test_kspkg.py          # a real packfile
#
# Arguments are passed straight to pytest. An existing KSPKG or
# STEAM_LIBRARY_DIR is bind-mounted read-only into the container; a path that
# does not exist is passed through unmounted (Docker would otherwise create a
# root-owned stub on the host) and the opt-in tests skip. --headed forwards the
# host display, and only when it is set.
set -euo pipefail

cd "$(dirname "$0")/.."
source scripts/_docker_test.sh

# KSPKG: the opt-in real-packfile check in tests/test_kspkg.py. Relative paths
# resolve against the repo root.
if [ -n "${KSPKG:-}" ]; then
    if [ -f "$KSPKG" ]; then
        kspkg_dir="$(cd "$(dirname "$KSPKG")" && pwd -P)"
        kspkg_name="$(basename "$KSPKG")"
        EXTRA_RUN_ARGS+=(
            -v "$kspkg_dir/$kspkg_name:/mnt/kspkg/$kspkg_name:ro"
            -e "KSPKG=/mnt/kspkg/$kspkg_name"
        )
    else
        EXTRA_RUN_ARGS+=(-e "KSPKG=$KSPKG")
    fi
fi

# STEAM_LIBRARY_DIR: the opt-in real-install routes in
# tests/test_real_library.py. Same rules as KSPKG.
if [ -n "${STEAM_LIBRARY_DIR:-}" ]; then
    if [ -d "$STEAM_LIBRARY_DIR" ]; then
        library_dir="$(cd "$STEAM_LIBRARY_DIR" && pwd -P)"
        EXTRA_RUN_ARGS+=(
            -v "$library_dir:/mnt/library:ro"
            -e STEAM_LIBRARY_DIR=/mnt/library
        )
    else
        EXTRA_RUN_ARGS+=(-e "STEAM_LIBRARY_DIR=$STEAM_LIBRARY_DIR")
    fi
fi

# --headed: forward the host's X display and, when readable, its xauth cookie.
# Headless runs never touch the display.
if [ -n "${DISPLAY:-}" ] && [ -d /tmp/.X11-unix ]; then
    for arg in "$@"; do
        if [ "$arg" = "--headed" ]; then
            EXTRA_RUN_ARGS+=(-v /tmp/.X11-unix:/tmp/.X11-unix:ro -e "DISPLAY=$DISPLAY")
            xauth_file="${XAUTHORITY:-${HOME:-}/.Xauthority}"
            if [ -r "$xauth_file" ]; then
                EXTRA_RUN_ARGS+=(
                    -v "$xauth_file:/tmp/.Xauthority:ro"
                    -e XAUTHORITY=/tmp/.Xauthority
                )
            fi
            break
        fi
    done
fi

docker_test_run python -m pytest "$@"
