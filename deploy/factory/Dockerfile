# syntax=docker/dockerfile:1.7
# Software factory: controller + core, one image for linux/amd64 and linux/arm64.
#   docker buildx build --platform linux/amd64,linux/arm64 -f deploy/factory/Dockerfile -t <repo>/factory:<tag> .
# Heavy ML extras (capsules that import torch/numpy/safetensors) are opt-in: --build-arg EXTRAS="test ml".
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG DOCKER_CLI_IMAGE=docker:29-cli@sha256:4e60c31615e83523afbb59773b25d055c0da9edcd5f80a4c6a6eebad49de1a25

FROM ${DOCKER_CLI_IMAGE} AS docker-cli

FROM ${PYTHON_IMAGE}
ARG EXTRAS="test"
ARG UID=10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
 && apt-get update \
 && apt-get install -y --no-install-recommends git cmake ninja-build ccache build-essential tini ca-certificates binutils \
 && git config --system --add safe.directory '*'
# Docker CLI and the buildx plugin only (client); the daemon or BuildKit builder is configured outside.
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx
COPY deploy/factory/requirements*.txt /opt/factory/
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r /opt/factory/requirements.txt \
 && for extra in ${EXTRAS}; do pip install -r "/opt/factory/requirements-$extra.txt"; done
RUN useradd --uid ${UID} --create-home --shell /usr/sbin/nologin factory \
 && mkdir -p /var/lib/factory /var/cache/factory/git /var/cache/factory/build /var/cache/factory/ccache /var/cache/factory/blobs \
 && chown -R factory:factory /var/lib/factory /var/cache/factory
# Source last: an edit to the factory rebuilds only this layer.
COPY --chown=factory:factory . /opt/factory/src
ENV PYTHONPATH=/opt/factory/src \
    FACTORY_HOME=/var/lib/factory \
    FACTORY_LAB_BUILD_CACHE=/var/cache/factory/build \
    FACTORY_LAB_BLOB_CACHE=/var/cache/factory/blobs \
    CCACHE_DIR=/var/cache/factory/ccache \
    DOCKER_PREFIX=""
VOLUME ["/var/lib/factory", "/var/cache/factory"]
WORKDIR /opt/factory/src
USER factory
HEALTHCHECK --interval=60s --timeout=20s --retries=3 CMD ["python", "-m", "jiuwenswarm.factory.cli", "--help"]
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "jiuwenswarm.factory.cli", "--help"]
