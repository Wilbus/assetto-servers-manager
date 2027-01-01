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

# The newest stable nginx in the project's own repository, which has security fixes
# the day they are published. The package list is fetched again on every build, but only
# the version leaves this stage: a new release rebuilds the image, and nothing else does.
FROM ${BASE_IMAGE}:${BASE_TAG} AS nginx-version
ADD https://nginx.org/packages/ubuntu/dists/noble/nginx/binary-amd64/Packages /tmp/packages
RUN awk '$1 == "Package:" { name = $2 } $1 == "Version:" && name == "nginx" { print $2 }' \
        /tmp/packages | sort -V | tail -n 1 > /nginx-version \
    && grep -q . /nginx-version

FROM ${BASE_IMAGE}:${BASE_TAG}

# python3 is only needed to regenerate the launch blobs at start-up (json + zlib);
# nginx stands in front of the game's HTTP port (see status_proxy.conf). The libraries
# it loads are named so that they are updated with it: the base image's are older.
COPY --from=nginx-version /nginx-version /opt/acevo/nginx-version
COPY --chmod=644 images/acevo-server/nginx_signing.asc /usr/share/keyrings/nginx.asc
RUN echo "deb [signed-by=/usr/share/keyrings/nginx.asc] https://nginx.org/packages/ubuntu noble nginx" \
        > /etc/apt/sources.list.d/nginx.list \
    && apt-get update \
    && DEBIAN_FRONTEND="noninteractive" apt-get install -y --no-install-recommends \
        "nginx=$(cat /opt/acevo/nginx-version)" \
        libc6 libcrypt1 libpcre2-8-0 libssl3t64 zlib1g \
        python3 \
    && rm -rf /var/lib/apt/lists/*

# The dedicated server is a console application: it never opens a window, so it
# needs neither an X server nor a remote desktop. Both are explicitly disabled
# rather than merely left at their defaults, and wine is pointed at the null
# display driver so it does not try to reach an X server that is not there.
ENV WINEDEBUG=-all \
    WINEPREFIX=/home/wineuser/.wine \
    DBUS_FATAL_WARNINGS=0 \
    USE_XVFB=no \
    RDP_SERVER=no \
    DISPLAY= \
    WINEDLLOVERRIDES=winex11.drv=d \
    CONFIG=/config/server_launcher.json

COPY shared/acevo_args.py /opt/acevo/acevo_args.py
COPY shared/acevo_log_filter.py /opt/acevo/acevo_log_filter.py
COPY images/acevo-server/status_proxy.conf images/acevo-server/proxy_log.sed /opt/acevo/
COPY images/acevo-server/entrypoint.sh /opt/acevo/run.sh
RUN chmod +x /opt/acevo/run.sh

# Keep the upstream entrypoint: it creates the wineuser account and gosu's to it.
ENTRYPOINT ["/usr/bin/entrypoint"]
CMD ["/opt/acevo/run.sh"]
