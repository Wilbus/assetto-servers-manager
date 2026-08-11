# One Assetto Corsa EVO dedicated server per container.
#
# Build context is the PROJECT ROOT so that shared/acevo_args.py can be copied in:
#     docker build -t acevo-server:latest -f images/acevo-server/Dockerfile .
#
# The base is the published upstream image, so this repo builds standalone. To use
# a locally built docker-wine instead:
#     docker build --build-arg BASE_IMAGE=docker-wine ...
#
# There is deliberately no steamcmd here: installing and updating is the manager's
# job, so nothing in this image has to run steamcmd.exe under wine.
ARG BASE_IMAGE="scottyhardy/docker-wine"
ARG BASE_TAG="latest"
FROM ${BASE_IMAGE}:${BASE_TAG}

# python3 is only needed to regenerate the launch blobs at start-up (json + zlib).
RUN apt-get update \
    && DEBIAN_FRONTEND="noninteractive" apt-get install -y --no-install-recommends \
        python3 \
    && rm -rf /var/lib/apt/lists/*

ENV WINEDEBUG=-all \
    WINEPREFIX=/home/wineuser/.wine \
    DBUS_FATAL_WARNINGS=0 \
    USE_XVFB=yes \
    XVFB_SERVER=:95 \
    XVFB_SCREEN=0 \
    XVFB_RESOLUTION=320x240x8 \
    DISPLAY=:95 \
    CONFIG=/config/server_launcher.json

COPY shared/acevo_args.py /opt/acevo/acevo_args.py
COPY images/acevo-server/entrypoint.sh /opt/acevo/run.sh
RUN chmod +x /opt/acevo/run.sh

# Keep the upstream entrypoint: it creates the wineuser account and gosu's to it.
ENTRYPOINT ["/usr/bin/entrypoint"]
CMD ["/opt/acevo/run.sh"]
