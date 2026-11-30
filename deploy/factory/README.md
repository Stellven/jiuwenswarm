# Software factory container

One image for the factory controller and core, for **linux/amd64 and linux/arm64**. It holds Python 3.12 (pinned by digest), the factory (`jiuwenswarm/factory`, `jiuwenswarm/ccv2`), its schemas, capsules, labkit and recipes, git, CMake, Ninja, ccache, a C/C++ toolchain, the Docker CLI with the buildx plugin (client only) and tini. It runs as the non-root user `factory` (uid 10001). Heavy ML extras are opt-in (`--build-arg EXTRAS="test ml"`); the default adds only pytest.

| Path or variable | Use |
|---|---|
| `/var/lib/factory` (`FACTORY_HOME`) | Volume: the factory store, artifacts, task graphs |
| `/var/cache/factory` | Volume: `git` mirrors, `build` slots and build receipts (`FACTORY_LAB_BUILD_CACHE`), `ccache` (`CCACHE_DIR`), `blobs` (`FACTORY_LAB_BLOB_CACHE`) |
| `FACTORY_LAB_MANAGER_URL` | The lab manager endpoint, for example `http://<lab tailnet address>:8790`. With it set, every request goes there; the in-process lab queue is refused |
| `FACTORY_LAB_TOKEN_FILE` | The factory token, mounted as a secret file (never an environment value) |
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

The build context is the repository root; `deploy/factory/Dockerfile.dockerignore` lets in only the factory, its tests and the contract inputs. The source is the last layer, so a code change rebuilds in seconds.

## Run

```bash
docker run --rm jiuwenswarm-factory:dev python -m jiuwenswarm.factory.cli --help
docker run --rm jiuwenswarm-factory:dev python -m pytest -q -o addopts= --asyncio-mode=auto tests/factory/test_lab_release.py
```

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
