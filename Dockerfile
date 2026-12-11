# Builds the stocker image: `docker build -t stocker:dev .`
#
# Works on amd64 and arm64. The base is Debian because the pinned Tailwind
# program is built for glibc. The base image and uv are pinned by digest; the
# digests are those of the multi-platform indexes, looked up on 2026-11-13.

ARG PYTHON_IMAGE=python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.9.13@sha256:f07d1bf7b1fb4b983eed2b31320e25a2a76625bdf83d5ff0208fe105d4d8d2f5

FROM ${UV_IMAGE} AS uv

# The stylesheet is the same file for every processor, so it is built on the machine
# that builds, never under emulation: the Tailwind program crashes under QEMU when an
# arm64 machine builds the amd64 image.
FROM --platform=$BUILDPLATFORM ${PYTHON_IMAGE} AS stylesheet

# curl is needed by scripts/fetch_tailwind.sh, and only in this stage.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# The Tailwind program for this machine's processor, checked against its pinned sha256.
COPY scripts/fetch_tailwind.sh scripts/fetch_tailwind.sh
RUN scripts/fetch_tailwind.sh

# The stylesheet is not in the repository: Tailwind reads the pages for the classes
# they use, and writes it.
COPY src/ src/
RUN bin/tailwindcss -i src/stocker/web/static/css/input.css \
        -o src/stocker/web/static/css/app.css --minify \
    && test -s src/stocker/web/static/css/app.css


FROM ${PYTHON_IMAGE} AS build

COPY --from=uv /uv /usr/local/bin/uv

# Use the image's own Python, and copy packages in so the virtualenv stands alone.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1

WORKDIR /app

# The dependencies first, so that a change to the source does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Then stocker itself, with the stylesheet inside.
COPY LICENSE ./
COPY src/ src/
COPY --from=stylesheet /app/src/stocker/web/static/css/app.css src/stocker/web/static/css/app.css
RUN uv sync --frozen --no-dev --no-editable


FROM ${PYTHON_IMAGE}

RUN groupadd --gid 1000 stocker \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin stocker \
    && mkdir --mode=0700 /data \
    && chown stocker:stocker /data

# What this image is, for whoever finds it in a registry or on a machine. A release
# says which version and which commit it was built from; a build told neither is "dev".
ARG VERSION=dev
ARG REVISION=
LABEL org.opencontainers.image.title="stocker" \
      org.opencontainers.image.description="A self-hosted stock dashboard with price alerts." \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/Greatdane/stocker" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

# The virtualenv holds every dependency and stocker itself, with its pages,
# stylesheet and database migrations.
COPY --from=build /app/.venv /app/.venv
COPY LICENSE THIRD_PARTY_LICENSES /app/

# Inside a container stocker has to listen on every interface for the published
# port to reach it; who can reach that port is decided where it is published.
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    STOCKER_DATA_DIR=/data \
    STOCKER_HOST=0.0.0.0

WORKDIR /app
# By number, so that a runtime can check the user is not root.
USER 1000:1000
VOLUME /data
EXPOSE 7865

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('STOCKER_PORT', '7865'), timeout=3)"]

CMD ["stocker", "serve"]
