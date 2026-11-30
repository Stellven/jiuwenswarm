# Software factory container

One image for the factory controller and core, for **linux/amd64 and linux/arm64**. It holds Python 3.12 (pinned by digest), the factory (`jiuwenswarm/factory`, `jiuwenswarm/ccv2`), its schemas, capsules, labkit and recipes, git, CMake, Ninja, ccache, a C/C++ toolchain, the Docker CLI with the buildx plugin (client only) and tini. It runs as the non-root user `factory` (uid 10001) under `tini`, with a health check that runs the factory CLI. Heavy ML extras are opt-in (`--build-arg EXTRAS="test ml"`); the default adds only pytest. Agents (scheduler, workers) need the Codex CLI: build the `codex` target for them (below); the factory core and the smoke tests do not.

| Path or variable | Use |
|---|---|
| `/var/lib/factory` (`FACTORY_HOME`) | Volume: the factory store, artifacts, task graphs |
| `/var/cache/factory` | Volume: `git` mirrors, `build` slots and build receipts (`FACTORY_LAB_BUILD_CACHE`), `ccache` (`CCACHE_DIR`), `blobs` (`FACTORY_LAB_BLOB_CACHE`) |
| `FACTORY_LAB_MANAGER_URL` | The lab manager endpoint, for example `http://<lab tailnet address>:8790`. With it set, every request goes there; the in-process lab queue is refused |
| `FACTORY_LAB_TOKEN_FILE` | The factory token, mounted as a secret file (never an environment value): `/run/secrets/factory_lab_token` in compose. The lab manager takes `--factory-token-file` and `--lab-token-file`; make each with `python -c "import secrets;print(secrets.token_hex(24))"`, keep them out of git (`deploy/factory/secrets/` is ignored and never enters the build context), readable by uid 10001 |
| `FACTORY_LAB_CACHE` | `/var/cache/factory/lab`: the factory's cache of files fetched from the lab manager |
| `FACTORY_BLOB_PARALLEL` | Blobs uploaded at once (default 4) |
| `DOCKER_HOST` | The Docker daemon or BuildKit builder the factory builds with; mount `/var/run/docker.sock` and add its group (`--group-add`) for a local one |
| `FACTORY_CROSS_TOOLCHAIN` | On x86-64: the CUDA 13 cross toolchain file for Spark builds (`labkit/cross`); the toolchain itself is mounted |

## Build

```bash
# this machine's architecture
docker buildx build -f deploy/factory/Dockerfile -t jiuwenswarm-factory:dev --load .
# both architectures, pushed to a registry (one OCI index)
docker buildx build --platform linux/amd64,linux/arm64 -f deploy/factory/Dockerfile -t <registry>/jiuwenswarm-factory:<tag> --push .
```

The build context is the repository root; `deploy/factory/Dockerfile.dockerignore` is an allow-list: the factory, the agent request schema it writes turns in (`jiuwenswarm/common/schema` and two stdlib modules), its tests, the smoke scripts and the contract inputs. That is about 16 MB of a 613 MB checkout. The source is the last layer, so a code change rebuilds in seconds; pip downloads sit in a BuildKit cache mount (not in the image) and apt lists likewise.

Build arguments and targets:

| | |
|---|---|
| `REVISION`, `SOURCE` | OCI labels `org.opencontainers.image.revision` / `.source`, for example `--build-arg REVISION=$(git rev-parse HEAD)` |
| `EXTRAS` | `test` (default), `test ml` adds numpy and safetensors |
| `UID` | the `factory` user id (10001) |
| `--target codex` | adds Node.js 22 and the Codex CLI (`CODEX_VERSION`, default 0.172.0) for agent runs; about 1.8 GB on disk instead of 0.9 GB |

Every image carries `org.jiuwenswarm.factory=1`, the label `jiuwenswarm-factory cleanup` (`jiuwenswarm/factory/cleanup.py`) uses to find what the factory made.

**Bumping the base.** The base images are pinned by their multi-arch index digest (`PYTHON_IMAGE`, `DOCKER_CLI_IMAGE`, `NODE_IMAGE` at the top of the Dockerfile). To move one: `docker buildx imagetools inspect python:3.12-slim-bookworm` and copy the top-level `Digest` (the index, not a per-platform manifest), replace it in the `ARG`, then run `deploy/factory/smoke.sh` on an x86-64 and an arm64 host. A one-off override needs no edit: `--build-arg PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:<digest>`.

## Run

```bash
docker run --rm jiuwenswarm-factory:dev python -m jiuwenswarm.factory.cli --help
docker run --rm jiuwenswarm-factory:dev python -m pytest -q -o addopts= --asyncio-mode=auto tests/factory/test_lab_release.py
```

## Smoke test (one command, either architecture)

```bash
sh deploy/factory/smoke.sh                 # build for this host, run scheduler + pytest subset + loopback delivery
sh deploy/factory/smoke.sh --arch arm64    # another architecture (needs binfmt/QEMU on the host)
sh deploy/factory/smoke.sh --image jiuwenswarm-factory:dev --only scheduler,delivery   # reuse an image, pick steps
sh deploy/factory/smoke.sh --keep          # leave containers, volumes, image and tokens for inspection
```

Steps: `build` (skipped with `--image`), `scheduler` (`scripts/factory/smoke_scheduler.py`, five scenarios, fake model), `pytest` (a spot subset of `tests/factory`: scheduler smoke, lab release, lab HTTP, parallel DAG, typed finals, scheduler dispatch, container files), `delivery` (single-machine loopback through `compose.smoke.yaml`: a lab manager and the factory in separate containers with separate volumes, a synthetic 2 × 2 MiB pack; first send, re-send 0 bytes, one-shard change, corrupt blob refused by client and by server, lab-side verified admission). It prints a PASS/FAIL summary and exits non-zero on failure. Each step container runs non-root with a read-only root filesystem, capped by `SMOKE_CPUS` (2) and `SMOKE_MEMORY` (1g); `SMOKE_SHARD_MIB` sizes the shards, `SMOKE_BUILD_ARGS` adds build flags.

Cleanup: on exit, failure, Ctrl-C or SIGTERM it runs `docker compose down -v`, removes any container of its run, its token directory and its throwaway image tag (`jiuwenswarm-factory:smoke-<arch>-<pid>`); `--keep` skips all of that. Everything carries `org.jiuwenswarm.factory=1`, `org.jiuwenswarm.factory.smoke=1` and `org.jiuwenswarm.factory.task=container-smoke`, so a leftover from a killed run is found with `docker ps -a --filter label=org.jiuwenswarm.factory.smoke=1` (likewise `images`, `volume ls`, `network ls`). The BuildKit build cache is kept on purpose (warm rebuilds); `docker builder prune` clears it. The scripts inside clean up after themselves too: their scratch directories are `factory-scratch-*` (removed in `finally`, also on SIGTERM/SIGHUP; a SIGKILL leftover is swept by `cleanup`).

On a shared machine run it niced (`nice -n 10 sh deploy/factory/smoke.sh`); the containers are capped, the build itself is not (BuildKit takes no CPU or memory cap per build), but it is light (pip installs three packages).

## Two machines: factory here, lab manager on the lab

On the **lab machine** (for example the Spark), run the lab manager bound to its private address, and a lab agent next to it that reads the same directory:

```bash
python -c "import secrets;print(secrets.token_hex(24))" > factory.token     # give this one to the factory
python -c "import secrets;print(secrets.token_hex(24))" > lab.token
jiuwenswarm-factory lab-server --mailbox /srv/lab/mailbox --host <tailnet address> --port 8790 \
    --factory-token-file factory.token --lab-token-file lab.token
jiuwenswarm-factory lab-agent --mailbox /srv/lab/mailbox --lab spark-lab --profile spark-gb10 --state /srv/lab/agent \
    serve --adapter command --command "<lab command> {package} {output} {admission} {pack}"
```

The lab manager's blob cache (`/srv/lab/mailbox/blobs`) is shared by every request; admitted packs appear read-only under `blobs/views/`. Mount them read-only into the engine container.

On the **factory machine** (x86-64 or arm64):

```bash
docker run -d --name factory \
  -v factory-home:/var/lib/factory -v factory-cache:/var/cache/factory \
  -v $PWD/factory.token:/run/secrets/factory_lab_token:ro \
  -e FACTORY_LAB_MANAGER_URL=http://<lab tailnet address>:8790 \
  -e FACTORY_LAB_TOKEN_FILE=/run/secrets/factory_lab_token \
  jiuwenswarm-factory:dev sleep infinity
```

The factory reaches only the lab manager. See `docs/architecture/factory/DELIVERY.md` for the release, the transfer protocol and admission.

## One machine (development)

`compose.yaml` runs the factory and, with `--profile lab`, a local lab manager and command lab agent. Put the two token files under `deploy/factory/secrets/` (ignored by git) and set `LAB_COMMAND`:

```bash
docker compose -f deploy/factory/compose.yaml --profile lab up -d
docker compose -f deploy/factory/compose.yaml exec factory python -m jiuwenswarm.factory.cli --help
```

## Measured

2026-11-30, `deploy/factory/smoke.sh`, revision `867c37178e21` plus this change.

| | linux/amd64 | linux/arm64 |
|---|---|---|
| Host | Windows x86-64 workstation, Docker Desktop (docker 29.9.3), 16 GB | DGX Spark GB10, docker 29, shared, `nice -n 10` |
| Build context | about 16 MB | same |
| Build, first / warm (source unchanged) | 46 s / 8 s | 33 s / 5 s |
| Image | 904 MiB on disk | 937 MB on disk, 226 MB content (compressed); source layer 15 MB |
| `codex` target | 58 s build, 1.77 GB on disk, 461 MB content, `codex-cli 0.172.0` | not built |
| Scheduler smoke (5 scenarios) | 13 s | 6 s |
| pytest spot subset (97 tests) | 27 s | 15 s |
| Loopback delivery + admission | 13 s (transfers 0.6 s) | 7 s (0.44 s) |
| Whole warm run | about 61 s | 33 s |
| Objects left with the smoke label afterwards | 0 containers, 0 images, 0 volumes, 0 networks | same |

Disk usage of the default image: the C/C++ toolchain (`/usr/lib/gcc` about 100 MB, `/usr/bin` about 110 MB), the Docker CLI and buildx (about 90 MB), Python packages 28 MB. The toolchain is there for CPU builds in the factory; a slimmer controller-only image would drop it.
