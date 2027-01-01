#!/usr/bin/env bash
# Build the images this project owns.
#
# The Wine base comes from the published upstream image by default, so this repo
# builds on a clean checkout with no external checkout required. To build the base
# yourself from scottyhardy/docker-wine's repo instead:
#
#     WINE_CONTEXT=/path/to/docker-wine ./build.sh
#
# The Assetto Corsa server is the published AssettoServer, pinned, on Microsoft's .NET
# image. To try another release, with the .NET and the Ubuntu it is made for:
#
#     AC_BASE_TAG=0.0.55-pre50 AC_DOTNET=11.0 AC_UBUNTU=resolute ./build.sh
set -euo pipefail

cd "$(dirname "$0")"

BASE_IMAGE="${BASE_IMAGE:-scottyhardy/docker-wine}"
BASE_TAG="${BASE_TAG:-latest}"
AC_BASE_TAG="${AC_BASE_TAG:-0.0.54}"
AC_DOTNET="${AC_DOTNET:-10.0}"
AC_UBUNTU="${AC_UBUNTU:-noble}"

# Docker otherwise attaches a record of each build, which gives an unchanged image a
# new id -- and the manager recreates a server, clearing its log, when that changes.
export BUILDX_NO_DEFAULT_ATTESTATIONS=1

if [ -n "${WINE_CONTEXT:-}" ]; then
    if [ ! -d "$WINE_CONTEXT" ]; then
        echo "ERROR: WINE_CONTEXT=$WINE_CONTEXT is not a directory" >&2
        exit 1
    fi
    echo "==> docker-wine:latest (from $WINE_CONTEXT)"
    docker build -t docker-wine:latest "$WINE_CONTEXT"
    BASE_IMAGE="docker-wine"
    BASE_TAG="latest"
fi

echo "==> acevo-server:latest (base: ${BASE_IMAGE}:${BASE_TAG})"
docker build \
    --build-arg "BASE_IMAGE=${BASE_IMAGE}" \
    --build-arg "BASE_TAG=${BASE_TAG}" \
    -t acevo-server:latest -f images/acevo-server/Dockerfile .

echo "==> ac-server:latest (AssettoServer ${AC_BASE_TAG}, .NET ${AC_DOTNET})"
docker build \
    --build-arg "BASE_TAG=${AC_BASE_TAG}" \
    --build-arg "DOTNET=${AC_DOTNET}" \
    --build-arg "UBUNTU=${AC_UBUNTU}" \
    -t ac-server:latest -f images/ac-server/Dockerfile .

echo "==> acevo-manager:latest"
docker build -t acevo-manager:latest -f manager/Dockerfile .

echo
echo "Done. Next: cp .env.example .env, edit it, then: docker compose up -d"
