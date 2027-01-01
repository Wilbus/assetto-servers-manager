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

# What both stages below install from: the base image's repositories and nginx's own,
# which has security fixes the day they are published. Its key is kept here rather than
# fetched, so that the site alone cannot replace both key and packages.
FROM ${BASE_IMAGE}:${BASE_TAG} AS sources
COPY --chmod=644 images/acevo-server/nginx_signing.asc /usr/share/keyrings/nginx.asc
RUN echo "deb [signed-by=/usr/share/keyrings/nginx.asc] https://nginx.org/packages/ubuntu noble nginx" \
        > /etc/apt/sources.list.d/nginx.list
# Ubuntu hands an ordinary update to some machines first: wait until all may have it,
# so that two builds agree. Security updates are not held like that.
RUN echo 'APT::Get::Never-Include-Phased-Updates "true";' > /etc/apt/apt.conf.d/90phased
# The game runs on Wine: a new one comes with a new base image, not as an update.
RUN dpkg-query -W -f '${db:Status-Abbrev} ${binary:Package}\n' 'wine*' \
        | awk '$1 == "ii" { print $2 }' | xargs apt-mark hold

# The updates there are. The three indexes are fetched again on every build, and when one
# has changed the list is made again. Only the list leaves this stage, so the image is
# rebuilt when there is something to install, and otherwise keeps its id.
FROM sources AS updates
ADD http://archive.ubuntu.com/ubuntu/dists/noble-updates/InRelease /tmp/updates
ADD http://security.ubuntu.com/ubuntu/dists/noble-security/InRelease /tmp/security
ADD https://nginx.org/packages/ubuntu/dists/noble/InRelease /tmp/nginx
RUN apt-get update \
    && { apt-get -s upgrade && apt-get -s install --no-install-recommends nginx python3; } > /tmp/plan \
    && sed -n 's/^Inst \([^ ]*\) .*(\([^ ]*\) .*/\1 \2/p' /tmp/plan | sort -u > /updates \
    && grep -q '^nginx ' /updates

FROM sources

# python3 is only needed to regenerate the launch blobs at start-up (json + zlib);
# nginx stands in front of the game's HTTP port (see status_proxy.conf).
#
# Last, no program may run as another user than the one who starts it (sudo, su, mount):
# nothing here needs that, and it is the usual way from a broken-into game to root.
COPY --from=updates /updates /opt/acevo/updates
RUN apt-get update \
    && export DEBIAN_FRONTEND=noninteractive \
    && apt-get upgrade -y -o Dpkg::Options::=--force-confold \
    && apt-get install -y --no-install-recommends nginx python3 \
    && rm -rf /var/lib/apt/lists/* \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} +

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
