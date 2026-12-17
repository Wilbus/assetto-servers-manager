# The web GUI and control plane.
#
# Build context is the PROJECT ROOT so shared/acevo_args.py can be copied in:
#     docker build -t acevo-manager:latest -f manager/Dockerfile .
#
# Three stages:
#   runtime  the production base: OS packages and the manager's requirements
#   test     runtime plus pytest, ruff and Playwright's Chromium -- what
#            scripts/test.sh and scripts/lint.sh run in
#   manager  the production image; the FINAL stage, because that is what
#            `docker build` and `docker compose build` pick, so building
#            acevo-manager:latest never touches `test`
FROM python:3.12-slim AS runtime

# steamcmd is a 32-bit binary. Only its runtime deps are baked in here; the
# binaries themselves are downloaded into the Steam library at first use, so the
# self-update it performs on every run persists.
RUN dpkg --add-architecture i386 \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        lib32gcc-s1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

COPY manager/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ---------------------------------------------------------------------------
# The test image: the production base plus the test tooling, so the suite runs
# on exactly the Python, system libraries and runtime requirements the manager
# ships with. Built by scripts/_docker_test.sh, never by ./build.sh.
# ---------------------------------------------------------------------------
FROM runtime AS test

# Chromium goes to /ms-playwright, made world-readable below so the image can
# run as any uid (scripts/test.sh passes the invoking user's). PYTHONPATH is
# deliberately NOT set here: pytest takes its import path from pyproject.toml
# (pythonpath = ["manager", "shared", "tests"]) with the repo mounted at /work.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# requirements-dev.txt pulls in manager/requirements.txt through a relative -r,
# so both files go in keeping that layout and are installed in one pass.
# libatomic1 comes first because Playwright's own Node driver needs it to run
# at all -- without it, `playwright install --with-deps` cannot even start to
# install the browser's dependencies.
COPY manager/requirements.txt /tmp/reqs/manager/requirements.txt
COPY requirements-dev.txt /tmp/reqs/requirements-dev.txt
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r /tmp/reqs/requirements-dev.txt \
    && rm -rf /tmp/reqs \
    && python -m playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /work

# ---------------------------------------------------------------------------
# The production image. Must stay the final stage (see above).
# ---------------------------------------------------------------------------
FROM runtime AS manager

COPY manager/app ./app
# Same encoder the server containers use; imported here for validation and preview.
COPY shared/acevo_args.py ./acevo_args.py

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/srv \
    DATA_DIR=/data \
    LIBRARY_DIR=/library

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"

# The app is built by a factory, so nothing runs at import time.
CMD ["uvicorn", "--factory", "app.main:create_app", "--host", "0.0.0.0", "--port", "8080"]
