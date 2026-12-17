# Software factory container

One image for the factory controller and core, for **linux/amd64 and linux/arm64**. It holds Python 3.12 (pinned by digest), the factory (`jiuwenswarm/factory`, `jiuwenswarm/ccv2`), its schemas, capsules, labkit and recipes, git, CMake, Ninja, ccache, a C/C++ toolchain, the Docker CLI with the buildx plugin (client only), tini, Node.js 22 with npm (JS checks, frontend builds), a headless Java 17 runtime and `tla2tools.jar` (TLA+ 1.7.4, pinned by SHA-256, at `$FACTORY_TLA2TOOLS`) for the planner's TLC checks. It runs as the non-root user `factory` (uid 10001) under `tini`, with a health check that runs the factory CLI. Heavy ML extras are opt-in (`--build-arg EXTRAS="test ml"`); the default adds only pytest. It runs no agents: the scheduler agent and node workers are JiuwenSwarm agents, so they need the full app and run in the studio image (below), which carries the native openJiuwen runtime and tool client.

| Path or variable | Use |
|---|---|
| `/var/lib/factory` (`FACTORY_HOME`) | Volume: the factory store, artifacts, task graphs |
| `/var/cache/factory` | Volume: `git` mirrors, `build` slots and build receipts (`FACTORY_LAB_BUILD_CACHE`), `ccache` (`CCACHE_DIR`), `blobs` (`FACTORY_LAB_BLOB_CACHE`) |
| `FACTORY_LAB_MANAGER_URL` | The lab manager endpoint, for example `http://<lab tailnet address>:8790`. With it set, every request goes there; the in-process lab queue is refused |
| `FACTORY_LAB_TOKEN_FILE` | The factory token, mounted as a secret file (never an environment value): `/run/secrets/factory_lab_token` in compose. The lab manager takes `--factory-token-file` and `--lab-token-file`; make each with `python -c "import secrets;print(secrets.token_hex(24))"`, keep them out of git (`deploy/factory/secrets/` is ignored and never enters the build context), readable by uid 10001 |
| `RSI_COCKPIT_READ_URL` | On a laptop, set this to the base URL of the published Factory Cockpit (for example `http://<lab-tailnet-address>:19210`) and restart `factory-cockpit`. Open **RSI** to read diagnoses and cross-run findings. The laptop uses the public read endpoint without an operator token. |
| `FACTORY_LAB_CACHE` | `/var/cache/factory/lab`: the factory's cache of files fetched from the lab manager |
| `FACTORY_BLOB_PARALLEL` | Blobs uploaded at once (default 4) |
| `DOCKER_HOST` | The Docker daemon or BuildKit builder the factory builds with; mount `/var/run/docker.sock` and add its group (`--group-add`) for a local one |
| `FACTORY_TLA2TOOLS` | `/opt/tla/tla2tools.jar`, set in the image: `java -cp "$FACTORY_TLA2TOOLS" tlc2.TLC ...` |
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
| `TLA2TOOLS_VERSION`, `TLA2TOOLS_SHA256` | the TLA+ release and the SHA-256 of its `tla2tools.jar` (1.7.4, `936a2620...0e88`); `ADD --checksum` refuses any other bytes. To bump: download the jar from two networks, compare `sha256sum`, change both |

Every image carries `org.jiuwenswarm.factory=1`, the label `jiuwenswarm-factory cleanup` (`jiuwenswarm/factory/cleanup.py`) uses to find what the factory made.

**Bumping the base.** The base images are pinned by their multi-arch index digest (`PYTHON_IMAGE`, `DOCKER_CLI_IMAGE`, `NODE_IMAGE` at the top of the Dockerfile). To move one: `docker buildx imagetools inspect python:3.12-slim-bookworm` and copy the top-level `Digest` (the index, not a per-platform manifest), replace it in the `ARG`, then run `deploy/factory/smoke.sh` on an x86-64 and an arm64 host. A one-off override needs no edit: `--build-arg PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:<digest>`.

## Run

```bash
docker run --rm jiuwenswarm-factory:dev python -m jiuwenswarm.factory.cli --help
docker run --rm jiuwenswarm-factory:dev python -m pytest -q -o addopts= --asyncio-mode=auto tests/factory/test_lab_release.py
```

## Smoke test (one command, either architecture)

```bash
sh deploy/factory/smoke.sh                 # build for this host, run toolchain + scheduler + pytest subset + loopback delivery
sh deploy/factory/smoke.sh --arch arm64    # another architecture (needs binfmt/QEMU on the host)
sh deploy/factory/smoke.sh --image jiuwenswarm-factory:dev --only scheduler,delivery   # reuse an image, pick steps
sh deploy/factory/smoke.sh --keep          # leave containers, volumes, image and tokens for inspection
```

Steps: `build` (skipped with `--image`), `toolchain` (`deploy/factory/smoke_toolchain.sh`: `java -version`, `$FACTORY_TLA2TOOLS` present, TLC model-checks a four-state spec, `node`/`npm`), `scheduler` (`scripts/factory/smoke_scheduler.py`, six scenarios, fake model), `pytest` (a spot subset of `tests/factory`: scheduler smoke, lab release, lab HTTP, parallel DAG, typed finals, scheduler dispatch, container files), `delivery` (single-machine loopback through `compose.smoke.yaml`: a lab manager and the factory in separate containers with separate volumes, a synthetic 2 x 2 MiB pack; first send, re-send 0 bytes, one-shard change, corrupt blob refused by client and by server, lab-side verified admission). It prints a PASS/FAIL summary and exits non-zero on failure. Each step container runs non-root with a read-only root filesystem, capped by `SMOKE_CPUS` (2) and `SMOKE_MEMORY` (1g); `SMOKE_SHARD_MIB` sizes the shards, `SMOKE_BUILD_ARGS` adds build flags.

Cleanup: on exit, failure, Ctrl-C or SIGTERM it runs `docker compose down -v`, removes any container of its run, its token directory and its throwaway image tag (`jiuwenswarm-factory:smoke-<arch>-<pid>`); `--keep` skips all of that. Everything carries `org.jiuwenswarm.factory=1`, `org.jiuwenswarm.factory.smoke=1` and `org.jiuwenswarm.factory.task=container-smoke`, so a leftover from a killed run is found with `docker ps -a --filter label=org.jiuwenswarm.factory.smoke=1` (likewise `images`, `volume ls`, `network ls`). The BuildKit build cache is kept on purpose (warm rebuilds); `docker builder prune` clears it. The scripts inside clean up after themselves too: their scratch directories are `factory-scratch-*` (removed in `finally`, also on SIGTERM/SIGHUP; a SIGKILL leftover is swept by `cleanup`).

On a shared machine run it niced (`nice -n 10 sh deploy/factory/smoke.sh`); the containers are capped, the build itself is not (BuildKit takes no CPU or memory cap per build), but it is light (pip installs three packages).

## Studio: the JiuwenSwarm app in a container (port 5175)

`Dockerfile.studio` (target `studio`, own allow-list `Dockerfile.studio.dockerignore`) is the full app: `jiuwenswarm-start` runs the agent server, the gateway and the web server; only the web server's port 5175 leaves the container. The gateway serves the Factory runs UI, so the factory's routes work in it.

```bash
# where gitcode.com answers git clients
docker buildx build -f deploy/factory/Dockerfile.studio --target studio -t jiuwenswarm-studio:dev --load .
# where it refuses them (the Spark gets HTTP 418): hand in checkouts of the locked commits
docker buildx build -f deploy/factory/Dockerfile.studio --target studio -t jiuwenswarm-studio:dev --load \
    --build-context gitdeps=<dir> .      # <dir>/openjiuwen (agent-core), <dir>/intelli-router (agent-protocol/intelli_router)
docker compose -f deploy/factory/compose.yaml --profile studio up -d studio     # http://127.0.0.1:5175
```

`python deploy/factory/studio_lock_git.py uv.lock specs /nonexistent` prints the repositories, commits and subdirectories to check out. Stages, in build order:

| Stage | What | Rebuilt when |
|---|---|---|
| `frontend` | `npm ci` on `package-lock.json` (npm cache mount), then `npm run build`; copies only the files vite reads (frontend, `extensions/`, `scripts/`, agent templates, `factory/ccs/atlas-names.json`) | the frontend or those files change |
| `deps` | `/opt/venv` from `uv.lock`: `uv export --frozen` then `uv pip install --require-hashes` (uv cache mount); git packages from the lock at their locked commits, without dependencies; then `deploy/factory/requirements.txt` | `uv.lock`, `STUDIO_EXTRAS` or the factory requirements change |
| `wheel` | the project wheel with the built web bundle as package data | any source change |
| `studio` | the venv (one large stable layer), then the wheel installed on top (a 136 MB layer), the entrypoint | |

Build arguments: `PYPI_INDEX_URL` and `NPM_REGISTRY` (empty: PyPI and npmjs; no mirror is baked in), `STUDIO_EXTRAS` (default `codex`: the pinned Codex App Server binary the web chat signs in with), `CODEX_VERSION` (default 0.172.0: the standalone Codex CLI for app and maintenance workflows), `UID`, `REVISION`, `SOURCE`. The entrypoint runs a non-interactive `jiuwenswarm-init` once on an empty data volume (default language `zh`; switch in the UI), then `jiuwenswarm-start`. Data lives in the `studio-data` volume (`~/.jiuwenswarm`), the Codex sign-in in `studio-codex` (`~/.jiuwenswarm/subscription/codex-home`); compose passes no keys or tokens as environment values.

Compared with `Dockerfile.claw` it drops: the Tsinghua/npmmirror mirrors, the CJK fonts (`fonts-noto-cjk`, `fonts-wqy-microhei`; the browser renders the UI, the server draws no text), NodeSource Node.js and `npm@latest` (the runtime has the pinned Node 22 image's `node` and `npm`, for the Codex CLI), the frontend `node_modules` and the source tree in the final image, `cairosvg`/`svglib`/`reportlab` (not in `pyproject.toml`), `curl`/`net-tools`/`pkg-config`. Playwright browsers were never installed. It runs from the installed wheel (package mode), as `studio` (uid 10001), under tini, with a health check on port 5175.

**What the app imports at startup** (2026-11-30, `PYTHONPROFILEIMPORTTIME=1` across all four processes, 60 s after start, no model configured): imported: `lark_oapi` (Feishu channel, the largest), `telegram`, `discord`, `slack_bolt`, `dingtalk_stream`, `google.genai`, `pandas`, `pymilvus`, `numpy`, `mcp`/`fastmcp`, `opentelemetry.sdk`, `a2ui`. Not imported: `chromadb`, `faiss`, `google.adk`, `playwright`, `transformers`, `torch`, `matplotlib`, `onnxruntime`, `sqlite_vec`, `tree_sitter`, `kubernetes`, `pyoxigraph`, `skillnet_ai`. Of those, jiuwenswarm itself imports `playwright` (share-image export, two skills), `sqlite_vec` (agent memory) and `skillnet_ai` (skill manager) lazily; `chromadb`, `faiss`, `google.adk` and `tree_sitter` are imported nowhere in `jiuwenswarm/` (some arrive through openjiuwen). Candidates for an optional extra, largest first: `playwright` (135 MB), `transformers` (98 MB, an openjiuwen dependency), `chromadb` (52 MB plus `onnxruntime` 48 MB), `faiss-cpu` (18 MB), `google-adk`. Moving them needs a `pyproject.toml`/`uv.lock` change and a check that every lazy import fails soft; this image keeps them. The biggest single item is the Codex binary (315 MB, `codex` extra).

**The factory runs in the studio.** The scheduler agent and node workers are JiuwenSwarm agents, so they run here, not in the factory image. The runtime stage therefore carries, before the dependency venv: Java 17 and the pinned `tla2tools.jar` (`$FACTORY_TLA2TOOLS`) for the planner's TLC check, the C/C++ toolchain with CMake, Ninja and ccache for node builds, and the Docker CLI with buildx (client only) for lab builds. The wheel carries the Factory run-time data. Set the role models and model API addresses as described in [Factory controller](../../docs/architecture/factory/CONTROLLER.md#live-operator-procedure). Compose forwards the non-secret settings. For a provider that requires credentials, mount the key files read-only using a Compose override and set the corresponding `FACTORY_AGENT_API_KEY_FILE` and `FACTORY_REVIEW_API_KEY_FILE` variables to their container paths. The `studio-codex` volume serves the Studio chat sign-in.

## Continuous RSI observer on the Factory PC

Enable the optional `compose.rsi.yaml` file in the **same Compose project as Studio**. If Studio was launched with a project name or an override file, use those options here too. A different project name selects different named volumes.

```sh
dc() { docker compose -f deploy/factory/compose.yaml -f deploy/factory/compose.rsi.yaml --profile studio "$@"; }
dc up --build -d rsi-observer
rsi_status() { dc exec -T rsi-observer node rsi/cli/index.js status --workspace /var/lib/rsi-observer; }
rsi_status
```

RSI can start on an empty installation. A one-shot initializer creates the scheduler directory on the existing `studio-data` volume. The long-running process mounts only that directory, read-only, at the original Studio path and persists its own SQLite journal in `rsi-observer-state`. The service has Node 24, Python, no network or GPU, and defaults to half a CPU and 512 MiB of RAM. `RSI_OBSERVER_CPUS`, `RSI_OBSERVER_MEMORY` and `RSI_OBSERVER_TMP_SIZE` control the service limits. The temporary filesystem must fit a copy of the largest active Factory SQLite index and its WAL. Keep the journal volume when restarting or recreating the service.

**Verify the producer on the installation.** Studio runs the scheduler and workers. The separate `factory` operator shell writes its own home. With Studio running, check the scheduler's resolved root and the homes where the demo actually created a database:

```sh
dc exec -T studio python -c 'from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import default_root; r=default_root(); print(r); print(*sorted(r.glob("sched-*/factory.sqlite")), sep="\n")'
```

The stock deployment uses `/home/studio/.jiuwenswarm/factory-scheduler`. Run identity includes the absolute producer home. If the installation overrides `FACTORY_SCHEDULER_ROOT` or the Studio data mount, match the observer's read-only source and producer path in the installation's Compose override before collecting evidence.

For the hardware run, configure the remote Lab Manager on the **Studio service** in the PC's installation override. The base Compose file supplies its Lab connection settings only to the operator shell. Give Studio the installation's `FACTORY_LAB_MANAGER_URL`, the `factory_lab_token` secret and `FACTORY_LAB_TOKEN_FILE=/run/secrets/factory_lab_token`. The Intel build worker also needs the configured Docker builder and the mounted CUDA cross toolchain named by `FACTORY_CROSS_TOOLCHAIN`. These settings belong to the producer. RSI needs only the scheduler volume.

**Hardware acceptance.** Start RSI first and retain its initial status. In Studio, run the configured Spark build on the Intel PC. Record the scheduler run ID, its home and the sealed release digest. Use the installation's existing Lab Manager route to send that release. On the Spark, retain the admission receipt, test outcome and report. On the PC, verify that the normal Factory report ingestion completed. The [delivery protocol](../../docs/architecture/factory/DELIVERY.md) identifies the responsible component at each step.

1. Wait for RSI status to show the run and report. Match the request ID and report artifact hash with the Factory-ingested report. Verify the admission and release digest using the existing [trace reader](../../packages/software-factory-rsi/integrations/m2/README.md). A successful read alone does not establish that the hardware test passed.
2. Run `dc restart rsi-observer`. Wait for `last_poll_at` to advance. Verify the same report still has its original record reference and processing timestamp and exactly one retained row.
3. Dispatch a later request, allow the Spark to report, and verify the new request has its own receipt. In a quiet demo the processed count advances by one. On a busy PC, count by run and request instead. Set `RUN_ID` and `REQUEST_ID` from the actual Factory records:

```sh
dc exec -T rsi-observer python3 - "$RUN_ID" "$REQUEST_ID" <<'PY'
import sqlite3, sys
db = sqlite3.connect("file:/var/lib/rsi-observer/observer.sqlite?mode=ro", uri=True)
for row in db.execute("SELECT id, sha256, processed_at FROM reports WHERE run_id=? AND request_id=?", sys.argv[1:]):
    print(*row)
PY
```

Keep the Lab's machine identity with each report. If a second Spark is added, its measurements belong to that machine's environment.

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
| `codex` target (history: removed, agents run in the studio image) | 58 s build, 1.77 GB on disk, 461 MB content, `codex-cli 0.172.0` | not built |
| Scheduler smoke (5 scenarios) | 13 s | 6 s |
| pytest spot subset (97 tests) | 27 s | 15 s |
| Loopback delivery + admission | 13 s (transfers 0.6 s) | 7 s (0.44 s) |
| Whole warm run | about 61 s | 33 s |
| After Java + TLA+ + Node in the base (revision `7bda97e5d`+) | not measured | build 45 s without layer cache / 5 s warm; 1.42 GB on disk, 352 MB content; `codex` target (history) 25 s, 2.05 GB / 534 MB; smoke toolchain 1 s, scheduler 6 s, pytest 15 s, delivery 7 s, all PASS |
| Studio image (`Dockerfile.studio`) | not measured | 100 s without layer cache (uv and npm download caches warm), 5 s warm, 15 s after a Python edit; 2.87 GB on disk, 676 MB content (venv layer 1.8 GB, app wheel layer 136 MB); all four services up and port 5175 answering 3 s after start, about 0.9 GiB resident |
| Objects left with the smoke label afterwards | 0 containers, 0 images, 0 volumes, 0 networks | same |

Disk usage of the default image: the C/C++ toolchain (`/usr/lib/gcc` about 100 MB, `/usr/bin` about 110 MB), the Docker CLI and buildx (about 90 MB), Python packages 28 MB. The toolchain is there for CPU builds in the factory; a slimmer controller-only image would drop it.
