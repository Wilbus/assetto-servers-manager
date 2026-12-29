# One original Assetto Corsa server (AssettoServer) per container.
#
# Build context is the PROJECT ROOT, as for the AC EVO image:
#     docker build -t ac-server:latest -f images/ac-server/Dockerfile .
#
# The server itself comes from the published AssettoServer image, pinned to a
# release: newer ones change defaults (see CLAUDE.md). To try another:
#     AC_BASE_TAG=0.0.55-pre50 ./build.sh
ARG BASE_IMAGE="compujuckel/assettoserver"
ARG BASE_TAG="0.0.54"
FROM ${BASE_IMAGE}:${BASE_TAG}

# The base keeps Steam's client library in root's home, for the Steam login
# check. The server does not run as root here, so give it a home it can read.
RUN mkdir -p /home/ac \
    && cp -rL /root/.steam /home/ac/.steam \
    && chmod -R a+rwX /home/ac
ENV HOME=/home/ac

COPY images/ac-server/entrypoint.sh /opt/ac/run.sh
RUN chmod +x /opt/ac/run.sh

# The manager mounts the server's own folder here, its config at /config, and picks
# the uid.
WORKDIR /data
ENTRYPOINT ["/opt/ac/run.sh"]
