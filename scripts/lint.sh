#!/usr/bin/env bash
# Run ruff inside the test container (the `test` stage of manager/Dockerfile),
# so the lint version is the one pinned in requirements-dev.txt and the check
# does not depend on what happens to be installed on the host. See
# scripts/_docker_test.sh for the image lifecycle.
#
#     scripts/lint.sh                # ruff check manager shared tests
#     scripts/lint.sh manager/app    # any paths ruff should take
set -euo pipefail

cd "$(dirname "$0")/.."
source scripts/_docker_test.sh

if [ "$#" -eq 0 ]; then
    set -- manager shared tests
fi

docker_test_run ruff check "$@"
