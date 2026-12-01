# syntax=docker/dockerfile:1.7
# Software factory: controller + core, one image for linux/amd64 and linux/arm64.
#   docker buildx build --platform linux/amd64,linux/arm64 -f deploy/factory/Dockerfile -t <repo>/factory:<tag> .
# Targets: "factory" (default, last stage) and "codex" (adds Node.js and the Codex CLI for agent runs).
# Heavy ML extras (capsules that import numpy/safetensors) are opt-in: --build-arg EXTRAS="test ml".
# Base images are pinned by index digest (multi-arch); deploy/factory/README.md "Bumping the base" says how to move them.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG DOCKER_CLI_IMAGE=docker:29-cli@sha256:4e60c31615e83523afbb59773b25d055c0da9edcd5f80a4c6a6eebad49de1a25
ARG NODE_IMAGE=node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb

FROM ${DOCKER_CLI_IMAGE} AS docker-cli
FROM ${NODE_IMAGE} AS node

FROM ${PYTHON_IMAGE} AS base
ARG EXTRAS="test"
ARG UID=10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
 && apt-get update \
 && apt-get install -y --no-install-recommends git cmake ninja-build ccache build-essential tini ca-certificates binutils \
 && git config --system --add safe.directory '*'
# Docker CLI and the buildx plugin only (client); the daemon or BuildKit builder is configured outside.
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx
COPY deploy/factory/requirements*.txt /opt/factory/
# The pip cache lives in a BuildKit cache mount: warm rebuilds download nothing, and the image holds no cache.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /opt/factory/requirements.txt \
 && for extra in ${EXTRAS}; do pip install -r "/opt/factory/requirements-$extra.txt"; done
ENV PIP_NO_CACHE_DIR=1
RUN useradd --uid ${UID} --create-home --shell /usr/sbin/nologin factory \
 && git config --system user.name factory && git config --system user.email factory@localhost \
 && mkdir -p /var/lib/factory /var/lib/lab /var/cache/factory/git /var/cache/factory/build /var/cache/factory/ccache /var/cache/factory/blobs \
 && chown -R factory:factory /var/lib/factory /var/lib/lab /var/cache/factory
ENV PYTHONPATH=/opt/factory/src \
    FACTORY_HOME=/var/lib/factory \
    FACTORY_LAB_BUILD_CACHE=/var/cache/factory/build \
    FACTORY_LAB_BLOB_CACHE=/var/cache/factory/blobs \
    FACTORY_LAB_CACHE=/var/cache/factory/lab \
    CCACHE_DIR=/var/cache/factory/ccache \
    DOCKER_PREFIX=""
VOLUME ["/var/lib/factory", "/var/cache/factory"]
WORKDIR /opt/factory/src
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "jiuwenswarm.factory.cli", "--help"]
HEALTHCHECK --interval=60s --timeout=20s --start-period=10s --retries=3 CMD ["python", "-m", "jiuwenswarm.factory.cli", "--help"]

# Agents (scheduler, workers) call the Codex CLI; the factory core and the smoke tests do not.
#   docker buildx build --target codex --build-arg CODEX_VERSION=<x.y.z> ...
FROM base AS codex
ARG CODEX_VERSION=0.172.0
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && npm install -g --no-fund --no-audit "@openai/codex@${CODEX_VERSION}" \
 && npm cache clean --force && codex --version
ARG SOURCE=""
ARG REVISION=unknown
LABEL org.opencontainers.image.title="jiuwenswarm-factory-codex" org.opencontainers.image.source="${SOURCE}" \
      org.opencontainers.image.revision="${REVISION}" org.jiuwenswarm.factory="1"
# Source last: an edit to the factory rebuilds only this layer.
COPY --chown=factory:factory . /opt/factory/src
USER factory

FROM base AS factory
# Labels after the heavy layers: a new revision rebuilds only the metadata and the source layer.
ARG SOURCE=""
ARG REVISION=unknown
LABEL org.opencontainers.image.title="jiuwenswarm-factory" \
      org.opencontainers.image.description="Software factory controller and core (jiuwenswarm.factory)" \
      org.opencontainers.image.source="${SOURCE}" org.opencontainers.image.revision="${REVISION}" \
      org.jiuwenswarm.factory="1"
COPY --chown=factory:factory . /opt/factory/src
USER factory
