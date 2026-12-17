#!/usr/bin/env bash
# Shared by scripts/test.sh and scripts/lint.sh: keep the test image current,
# then run a command inside it. Sourced, not executed.
#
# The image is the `test` stage of manager/Dockerfile -- the same
# python:3.12-slim base, system libraries and manager/requirements.txt as the
# production image, plus the dev requirements and Playwright's Chromium -- so
# what the suite runs on cannot drift from the host's Python or OS, and cannot
# drift from what the manager ships with.
#
# It is rebuilt only when manager/Dockerfile, manager/requirements.txt or
# requirements-dev.txt changes: the acevo.test.deps_sha label records what the
# image was built from. TEST_REBUILD=1 forces a rebuild; TEST_IMAGE=... names
# a different image to build and run.

TEST_IMAGE="${TEST_IMAGE:-acevo-manager-test:latest}"

# Repo root, from this file's own location, so the callers work from any cwd.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"

# Extra `docker run` arguments (mounts, env) for the caller to add before
# invoking docker_test_run: the KSPKG / STEAM_LIBRARY_DIR passthrough and the
# X11 forwarding for --headed, both assembled by scripts/test.sh.
EXTRA_RUN_ARGS=()

# sha256 of everything the test image is built from.
docker_test_deps_sha() {
    cat "$REPO_ROOT/manager/Dockerfile" "$REPO_ROOT/manager/requirements.txt" \
        "$REPO_ROOT/requirements-dev.txt" | sha256sum | cut -d' ' -f1
}

# Build the test image unless it was built from exactly these inputs.
docker_test_ensure_image() {
    local want have
    want="$(docker_test_deps_sha)"
    have="$(docker image inspect -f '{{index .Config.Labels "acevo.test.deps_sha"}}' \
        "$TEST_IMAGE" 2>/dev/null || true)"
    if [ -z "${TEST_REBUILD:-}" ] && [ -n "$have" ] && [ "$have" = "$want" ]; then
        return 0
    fi
    echo "==> building $TEST_IMAGE (manager/Dockerfile, --target test)"
    docker build --target test --label "acevo.test.deps_sha=$want" \
        -t "$TEST_IMAGE" -f "$REPO_ROOT/manager/Dockerfile" "$REPO_ROOT"
}

# docker_test_run <command...>: run the command in the test image, with the
# repository mounted read-write at /work as the working directory, as the
# invoking user, so nothing the command writes is root-owned.
docker_test_run() {
    docker_test_ensure_image || return $?
    local -a tty=()
    # Only with both ends on a TTY: non-interactive and CI runs get a plain
    # stream, which is what docker expects there.
    if [ -t 0 ] && [ -t 1 ]; then
        tty=(-it)
    fi
    docker run "${tty[@]}" \
        --rm --init --shm-size=1g \
        --user "$(id -u):$(id -g)" \
        -e HOME=/tmp -e XDG_CACHE_HOME=/tmp/.cache -e XDG_CONFIG_HOME=/tmp/.config \
        ${EXTRA_RUN_ARGS[@]+"${EXTRA_RUN_ARGS[@]}"} \
        -v "$REPO_ROOT:/work" -w /work \
        "$TEST_IMAGE" "$@"
}
