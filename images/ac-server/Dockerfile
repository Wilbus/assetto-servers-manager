# One original Assetto Corsa server (AssettoServer) per container.
#
# Build context is the PROJECT ROOT, as for the AC EVO image:
#     docker build -t ac-server:latest -f images/ac-server/Dockerfile .
#
# AssettoServer comes from its published image, pinned to a release: newer ones change
# defaults (see CLAUDE.md). Only the program is taken from there. What it runs on is
# Microsoft's current .NET image, since a published AssettoServer image never changes and
# so never gets a security fix. To try another release, with the .NET it is made for:
#     AC_BASE_TAG=0.0.55-pre50 AC_DOTNET=11.0 AC_UBUNTU=resolute ./build.sh
ARG BASE_IMAGE="compujuckel/assettoserver"
ARG BASE_TAG="0.0.54"
ARG DOTNET="10.0"
ARG UBUNTU="noble"

# Steam's client library, for the Steam login check, is in root's home there, which the
# server cannot read as it does not run as root. (Newer releases have it in /app.)
FROM ${BASE_IMAGE}:${BASE_TAG} AS assettoserver
RUN mkdir /steam && if [ -d /root/.steam ]; then cp -rL /root/.steam /steam/; fi

FROM mcr.microsoft.com/dotnet/aspnet:${DOTNET}-${UBUNTU} AS runtime
# As in the AC EVO image: wait for an update until every machine may have it.
RUN echo 'APT::Get::Never-Include-Phased-Updates "true";' > /etc/apt/apt.conf.d/90phased

# The updates there are, listed in a stage of its own so that the image is rebuilt when
# there is something to install and otherwise keeps its id. The AC EVO image does the
# same, and says how it works.
FROM runtime AS updates
ARG UBUNTU
ADD http://archive.ubuntu.com/ubuntu/dists/${UBUNTU}-updates/InRelease /tmp/updates
ADD http://security.ubuntu.com/ubuntu/dists/${UBUNTU}-security/InRelease /tmp/security
RUN apt-get update --error-on=any \
    && apt-get -s upgrade > /tmp/plan \
    && sed -n 's/^Inst \([^ ]*\) .*(\([^ ]*\) .*/\1 \2/p' /tmp/plan | sort -u > /updates

FROM runtime

# Last, no program may run as another user than the one who starts it (su, mount):
# nothing here needs that.
COPY --from=updates /updates /opt/ac/updates
RUN --mount=type=tmpfs,target=/var/lib/apt/lists \
    apt-get update --error-on=any \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y -o Dpkg::Options::=--force-confold \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} +

COPY --from=assettoserver /app /app
COPY --from=assettoserver /steam /home/ac
# 0.0.54 is made for .NET 8, which gets no more fixes: this lets it start on a newer one.
ENV HOME=/home/ac \
    DOTNET_ROLL_FORWARD=Major
# The second line stops here if the server does not run on this .NET, rather than when one
# is started.
RUN chmod a+rwx /home/ac \
    && /app/AssettoServer --help > /dev/null

COPY images/ac-server/entrypoint.sh /opt/ac/run.sh
RUN chmod +x /opt/ac/run.sh

# The manager mounts the server's own folder here, its config at /config, and picks
# the uid.
WORKDIR /data
ENTRYPOINT ["/opt/ac/run.sh"]
