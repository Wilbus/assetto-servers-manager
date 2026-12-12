# The web GUI and control plane.
#
# Build context is the PROJECT ROOT so shared/acevo_args.py can be copied in:
#     docker build -t acevo-manager:latest -f manager/Dockerfile .
FROM python:3.12-slim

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
