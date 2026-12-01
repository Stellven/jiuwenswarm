# Delivery: software factory → lab manager → lab agent

The software factory and the lab are different machines, often run by different teams. The factory builds and checks an engine; the **lab manager** (on or next to the lab machine, for example a DGX Spark GB10) receives it, stages it and admits it; a **lab agent** (ours, or another team's such as an ifbench command adapter) runs it and reports. The factory talks only to the lab manager. It never needs a Spark login, an agent address or a path on the lab machine.

```
software factory ──release + lab package──▶ lab manager ──admitted inputs──▶ lab agent
 (x86-64 or arm64)   only missing blobs     (blob cache,     (pack view, receipt)   (measures)
                  ◀──────── lab report with the admission receipt ◀──────────────
```

One delivery is **one release** (`factory.release/1`, [schema](../../../jiuwenswarm/factory/schemas/release-1.schema.json), `jiuwenswarm/factory/release.py`): a document that names everything by digest and holds no factory path. Where the bytes come from is kept apart from what they are, so the same release can be fetched from the lab manager's cache, a registry, a mirror, or a disk carried by hand.

## The release

| Section | Holds | Checked at admission |
|---|---|---|
| `source` | Source bundle blob (`factory.lab-source/1`), repository, base commit, result tree, binary patch digest and size, dependency trees and patches, recipe name **and recipe definition digest**, extra flags, target platform | The lab's recipe of that name has the same digest; the bundle holds the named tree and base |
| `engine` | OCI platform manifest digest (and size), config digest, optional index digest and registry repository, platform (os/arch), requirements (profile, CUDA, SM), entrypoint, executable path and SHA-256; optionally the layers, so the image travels as blobs | Platform and requirements match the lab profile (`targets.PROFILES`); with layers: the manifest names the config and layers, the config names the platform, and the executable inside the layers hashes to the sealed digest. Without layers: the image is present locally by digest (`docker image inspect`) with the right architecture |
| `pack` | Ordered members with safe relative names (no root, no `..`), bytes and SHA-256; the `factory.pack-manifest/1` blob when there is one; first file; sidecars (tokenizer and others) | Every member is in the verified cache; the pack manifest lists the same files; then a read-only directory with the right names appears atomically |
| `launch` | Per arm: argv after the entrypoint (`{pack}`, `{workload}`, `{output}` name logical mounts), env, logical mounts (`pack`, `workload`, `output`, `scratch` → container targets), limits (memory, swap, GPUs, CPUs, device budget); `digest` = SHA-256 of the canonical arms | The digest matches the arms; the Spark admits zero swap only |
| `workload` | Prompt, profile and other assets by name and digest | Present in the cache |
| `contract` | Contract id and SHA-256 | Equals the package's contract digest |
| `run_record` | Digest and size of the canonical `factory.run-record/2` blob captured at sealing | Carried as a release blob by digest |
| `regenerate` | Optional recipe to rebuild a pack instead of moving it (checkpoint digest, recipe digest, tool version) | The lab manager decides whether to use it |

The release digest is the SHA-256 of the canonical JSON (sorted keys, no spaces). The lab package carries it as an additive field, `package.release = {digest, document, fetch}`; packages without it are unchanged, and so are `factory.contract/2`, `factory.lab-package/1` and `factory.lab-report/1` consumers.

Factory side (capability `lab_manager.release`, or `LabManager.release`):

```python
sealed = manager.release(task_id, source_artifact=bundle['artifact_id'],
                         pack_files=['…/tiny-00001-of-00002.gguf', '…/tiny-00002-of-00002.gguf'],   # or pack_manifest=
                         engine=dict(oci_layout='…/oci', platform='linux/arm64', profile='spark-gb10',
                                     executable=dict(path='/opt/llamacpp/llama-server', sha256='…')),
                         launch={'A': dict(argv=['-m', '{pack}/tiny-00001-of-00002.gguf'],
                                           mounts=[dict(role='pack', target='/models', readonly=True)],
                                           limits=dict(memory_bytes=96 << 30, swap_bytes=0))})
composed = manager.compose(task_id, lab_task, release=sealed['release_digest'])
manager.send(task_id, composed['package_id'], idem_key)     # returns transfer: sent_bytes, skipped, sent, seconds
```

The local paths of the pack, layout and assets stay in a private factory record (`release-sources:<digest>`); only digests leave the factory. A pack manifest written by the capped runner is trusted for its digests (each byte is verified again when it arrives), so sealing a release over hundreds of GB does not reread them.

The release's run record is a snapshot taken at seal time. Use the
[controller record commands](CONTROLLER.md#read-the-run-record) to inspect current
store evidence. In a capsule check or node verifier entry, follow the measurement
`obs_id` to the stored observation. A cached tool result can carry
`values.reused_from`, the ID of the original observation, and retains its source
artifact IDs. Read both records with `show` to trace the reused measurement.
Separately, a repeated submission of an identical current capsule check or node
verdict can return the same observation ID. These IDs identify the original
measurement or judgment.

For a reused production pack, follow the cited capped-run observation to
`values.replayed_from` for the original job ID, run ID, timestamp and duration.
The replay's `receipt_sha256` is in its request. The replay is evidence of
verification of the original pack. See the [Muse example](EXAMPLE-MUSE-2BIT.md#inputs).

## Transfer

The lab manager keeps one **verified blob cache** for every request (`blobstore.py`): `blobs/sha256/<hex>` (installed read-only, only after the whole content hashed to its name) and `blobs/partial/<hex>` (an upload or download in progress). A request's attachment `files/<sha256>` is a hard link into the same cache.

1. `send` opens the request with the package, then **asks first**: one `POST .../blobs` with every digest and size of the release. The answer lists only the missing blobs, each with the bytes already staged.
2. The factory uploads only those, **in parallel across blobs** (`$FACTORY_BLOB_PARALLEL`, default 4), in **ranged chunks** (64 MiB) that continue from the staged offset after a broken connection or a restart of either side. Both ends **hash while the bytes move**: the sender aborts if its file no longer hashes to the sealed digest; the receiver keeps the running hash of each growing blob in memory (a resumed transfer in a new process rehashes only the prefix on disk, once) and installs the blob atomically (hard link, never replace) only when it matches. A mismatch is discarded and never installed.
3. Attachments (`transfer: attach`) use the same cache: the sealed digest is known, so `HEAD .../files/<sha256>` with the factory token links an already cached blob to the new request and nothing moves.
4. The factory posts the `request` message after the upload. A lab agent waits for it before staging a release.

Quantized weights are never compressed in transit (they do not compress); a changed pack moves only its changed shards; an identical release under a new request moves no payload bytes.

### HTTP protocol (`lab_http.py`)

Bearer tokens: the factory token opens requests, posts factory messages and uploads blobs; the lab token posts lab messages. Either reads. Bind the server to a private address (Tailscale), never all interfaces; it has no TLS of its own.

| Route | Body / result |
|---|---|
| `GET /v1/health` | `{format, role}` |
| `PUT /v1/requests/<id>/package` | (factory) the sealed package, written once |
| `GET/POST /v1/requests/<id>/messages` | the thread / post one message |
| `HEAD/GET/PUT /v1/requests/<id>/files/<sha256>` | request attachments (`?size=N&offset=K` per chunk; `Range` on GET; `404` + `X-Partial-Size`) |
| `POST /v1/requests/<id>/blobs` | `{"blobs": [{sha256, size}]}` → `{"missing": [{sha256, size, partial}]}` |
| `HEAD /v1/requests/<id>/blobs/<sha256>` | `200` with `Content-Length`, or `404` with `X-Partial-Size` |
| `GET /v1/requests/<id>/blobs/<sha256>` | bytes; honours `Range: bytes=K-` |
| `PUT /v1/requests/<id>/blobs/<sha256>?size=N&offset=K` | (factory) one chunk (≤ 256 MiB); `{received, complete}`; `409` when the offset does not continue the staged bytes or the content does not match |

**Authorization stays per request.** A blob route accepts only a digest that the request's release names; any other digest is refused (`409 Blob not named by the release of this request`). The cache is shared, so a digest someone already sent is not sent again, but reading it needs a request that names it.

## Quantized packs: who does what

A quantized pack is hundreds of GB of GGUF shards. It is sent once. After that only what changed moves, and a
dropped connection costs only the bytes that were in flight.

| Step | Owner | What it does | Code |
|---|---|---|---|
| Plan the recipe | Factory (pack compiler CC, capsule checker, node verifier) | `plan_recipe` with `keep_split`: output shards follow the source shards, so a recipe that changes some layers rewrites only the shards holding them. `verify_recipe` checks the recipe against the contract-pinned target before anything converts. | `ccs/weight_pack_compiler` |
| Quantize | Factory (capped runner job) | Runs the recipe; writes the shards and a `factory.pack-manifest/1` (name, bytes, sha256 per shard). `verify_pack` checks the result. | `capped_run.py` |
| Seal | Factory | `LabManager.release(..., shard_parts=True)`: each GGUF shard is named by its whole sha256 and by two parts, the **header** (metadata and tensor table, KB to MB) and the **data** (the tensor bytes). Paths stay in the factory. | `release.py`, `pack_parts.py` |
| Negotiate | Factory asks, lab manager answers | One `POST .../blobs`: which whole shards the lab lacks. A shard the lab holds whole moves nothing. For the rest the factory asks again about their parts. | `lab_manager._push_release` |
| Send | Factory | Only the missing parts, in 64 MiB ranged chunks, hashed while sent. A shard whose tensor data did not change moves only its header part. `llama-quantize --keep-split` writes the metadata into every shard, so this matters after a change of file type or imatrix metadata. | `blobstore.push`, `lab_http` |
| Survive a drop | Both | Each part is an ordinary blob. The lab keeps the staged bytes (`blobs/partial/`); the next send continues from that offset after a broken link or a restart of either side. A part whose bytes do not hash to its name is discarded, never installed. | `blobstore.receive` |
| Reassemble | Lab manager | When every part of a shard is present it concatenates them, checks the whole sha256, and only then installs the shard (`blobs/sha256/<whole>`). A mismatch installs nothing. It also reassembles before answering a negotiation, so parts that arrived earlier are never asked for again. | `lab_mailbox.assemble_shards`, `pack_parts.assemble` |
| Keep | Lab manager | Keeps whole shards and parts across requests, pins what an admitted release uses, and collects the rest by LRU within a byte budget (`jiuwenswarm-factory cleanup`). | `blobstore`, `cleanup.py` |
| Admit and run | Lab agent (another team's adapter is fine) | `admit` sees whole shards only, verifies them and exposes the pack as a read-only directory view. It never deals with parts. | `release.admit`, `lab_agent.py` |
| Report | Lab agent → lab manager → factory | `factory.lab-report/1` with the admission receipt; the factory accepts it only for the release it sealed. | `lab_manager.report` |

**Before sending**, either side can see the cost with `pack_parts.plan(members, have, old_headers, new_headers)`.
It lists each shard as `have` (no bytes), `header` (header part only), `data` or `new`, with the bytes to send, and
reads from the headers why a shard changed: which tensors were retyped or reshaped and which metadata keys differ.

**Not the factory's job:** where the lab keeps its disks, how much cache it holds, when it evicts, which GPU runs the
pack. **Not the lab manager's job:** choosing the quantization or judging the recipe; the node verifier and the
scheduler settle that before a release exists.

Measured on synthetic two-shard packs (`tests/factory/test_pack_parts.py`, over HTTP): a re-send moves 0 bytes; a
metadata-only requant moves only the two header parts (under 5% of the pack); a part upload cut after 8 KiB resumes
and moves exactly the rest; the reassembled shards admit with `--verify`.

## Admission (lab side)

`LabAgent.admit(request_id)` (CLI: `lab-agent admit <request>`; the command stand-in does it before every run):

1. Pull the blobs this lab's cache lacks (same negotiation, bounded parallel ranged downloads, hashed while received). An agent next to the lab manager reads the manager's cache directly and moves nothing.
2. `release.admit` checks, without loading anything: release digest, schema, every blob present (and with `--verify` rehashed), recipe digest against the lab's own recipe, source tree and base, engine platform and requirements against the lab profile, the OCI manifest/config/layers and the executable inside the layers (or the local image by digest), the pack manifest against the members, the launch digest and limits.
3. On success the pack appears as a read-only directory of hard links with its file names (`views/pack-<digest>`), reused by later requests.
4. It returns the **admission receipt** (`factory.admission/1`): `admission_id`, `decision` (`admitted` or `refused`), `problems`, `request_id`, `package_id`, `contract_sha256`, `release_digest`, `image` (manifest and config digests, platform, delivery, local id), `executable_sha256`, `pack` (members digest, bytes, first, manifest digest, view), `launch_digest`, `lab`, `profile`, `transfer`, `at`.

A refusal fails the request before the lab command starts, with every missing or mismatching digest named. The command stand-in passes `{release}`, `{admission}` and `{pack}` (and `$FACTORY_LAB_RELEASE`, `$FACTORY_LAB_ADMISSION`, `$FACTORY_LAB_PACK_DIR`, `$FACTORY_LAB_INPUTS`) to the lab command, so another team's adapter needs neither the factory database nor its directories. The receipt goes into the report (`report.admission`).

The factory's `report` then requires, for a package with a release, an admission that names this request, package, contract digest and release, was `admitted`, and admitted the sealed launch digest, image digests and executable. The stored `lab_report` observation exposes `request_id`, `package_id`, `contract_sha256`, `release_digest`, `admission_id`, `admitted_image`, `admitted_executable_sha256`, `admitted_pack_sha256`, `admitted_launch_digest` and `verdict` (`pass`, `fail`, `incomplete`, or `invalid` for a rejected report).

## Engine images: one layout, small deltas

Both Spark builders (`lab_build.assemble` and `spark_engine`) stage the runtime the same way (`lab_build.stage_runtime`, `deploy/spark/Runtime.Dockerfile`):

```
pinned runtime base (digest) → layers/toolkit (CUDA/OS libraries the build linked)
→ layers/ggml (ggml libraries) → layers/engine (engine libraries) → layers/bin (executables) → config
```

Staged files carry a timestamp derived from their content (`lab_build.staged_mtime`): the same bytes make a byte-identical layer on any builder, and changed bytes always change the timestamp. (A single fixed timestamp is wrong: BuildKit syncs the build context by size and timestamp, and silently kept a changed executable of the same size in the first smoke run.) A one-line change to the server executable changes only the `bin` layer; the toolkit layer (hundreds of MB of CUDA libraries) is built and moved once. `lab_build assemble --oci DIR` also exports the image as an OCI layout into a reused directory and records the manifest, config and layer digests with their compressed sizes (`release.engine_section` reads the same layout). Pushing to a registry is optional; the OCI layout feeds the release blobs, and `release.load_oci` streams an admitted layout into `docker load` with no tar file on disk.

## Builders and targets

The builder and the target are separate. `spark_engine` builds natively on arm64, or on x86-64 with the CUDA 13 cross toolchain (`$FACTORY_CROSS_TOOLCHAIN`, `labkit/cross/aarch64-cuda13.toolchain.cmake`; dependencies by `readelf`, not `ldd`). Target GPU checks (other compute on the GPU, free memory) run only when the builder is the target (`$FACTORY_BUILD_ON_TARGET`, default: an arm64 host with `nvidia-smi`). The image check and native delivery run on the target. `lab_build` adds `llama-cpu-smoke` (llama-simple, no GPU) for any x86-64 or arm64 worker.

**Build once per key** (`build_cache.py`): `key_for(source_tree, recipe_sha256, flags, toolchain, target_platform, deps)` names a build; `record` keeps its receipt and artifact digests; `lookup` returns it again (`reused: true`) after checking the artifacts are still there, and logs the reuse. `lab_build.assemble` uses it (`<cache>/receipts`), so a second request for the same tree, recipe, flags, toolchain and target returns the existing receipt without compiling, and a changed key builds incrementally in the warm slot. Build evidence checks call `lookup`; the receipt identifies the original build.

## Factory container

`deploy/factory/` holds a multi-arch factory image (linux/amd64 and linux/arm64), a compose file with an optional local lab manager for development, and the setup for two machines ([README](../../../deploy/factory/README.md)).

The factory image carries its tools, so nothing is installed on the user's machine: Python and the factory's pinned requirements, git, CMake, Ninja, ccache, a C/C++ toolchain, the Docker CLI and buildx, Node.js 22 with npm, a headless Java 17 runtime and `tla2tools.jar` (TLA+ 1.7.4, SHA-256 pinned, `$FACTORY_TLA2TOOLS`) for the planner's TLC checks. It runs no agents: the scheduler agent and node workers run in the studio image, which carries the same tools plus the Codex CLI. The container smoke checks Java, the jar and a TLC run (step `toolchain`). `deploy/factory/Dockerfile.studio` is the JiuwenSwarm app itself (agent server, gateway with the Factory runs UI, web) on port 5175, built from `uv.lock` with hashes and `npm ci`; its git dependencies (openjiuwen, intelli-router) can be handed in as the build context `gitdeps` where gitcode.com refuses git clients.

`deploy/factory/smoke.sh` is the one-command container smoke for any branch, on either architecture: it builds the image for the host (or `--arch`), then runs the scheduler smoke, a pytest spot subset, and a **single-machine loopback delivery** (`compose.smoke.yaml`): a lab manager container and the factory container with separate volumes, talking only HTTP on a private compose network. The loopback seals a synthetic two-shard pack (2 MiB per shard by default, no model, no engine) and checks: the first send moves every blob, a re-send moves 0 bytes, one changed shard moves exactly that shard, the factory client will not send bytes that miss their digest, and the lab manager answers wrong bytes put straight on the wire with HTTP 409 and keeps the blob missing; then the lab side admits every delivered release after verifying each blob. It prints PASS/FAIL per step, exits non-zero on failure, and removes everything it created (containers, compose network and volumes, token files, its throwaway image tag; all labelled `org.jiuwenswarm.factory=1`, `org.jiuwenswarm.factory.smoke=1`) unless `--keep`. The two-machine smoke below remains the test of a real link.

## Measured

Smoke runs on 2026-11-30. Factory: a Windows x86-64 workstation (Docker Desktop, 2 vCPU, 16 GB), factory container `linux/amd64`. Lab: a DGX Spark GB10 (aarch64, CUDA 13), reached only through a Tailscale DERP relay. The lab manager (`lab-server`) was bound to the Spark's tailnet address on a free port with two token files, the lab agent (command stand-in, `--profile spark-gb10`) read the same directory, both under `systemd-run --user --scope -p MemoryMax=2G -p MemorySwapMax=0 nice -n 10`, and both were stopped afterwards. Payload: a llama.cpp source bundle (one-line diff against `9048bad8d`, 10,240 bytes), the engine image by digest (the existing r8 llama-server image), and a tiny Muse GGUF split into two shards with `llama-gguf-split` (219,979,040 + 220,667,872 bytes). No model was loaded on the Spark; the lab command reported `partial` with both tests not run, and the factory recorded each report as valid (`verdict: incomplete`).

### Two-machine delivery (factory container → lab manager → lab agent)

| Step | Payload bytes moved | Time | Result |
|---|---|---|---|
| First delivery, empty lab cache | 440,657,152 (3 blobs) | send 227 s (1.94 MB/s over the relay; plain `scp` of the same shards: 321 s, 1.37 MB/s) | Admitted; pack view read-only with both names; report valid |
| Same release, new request | **0** (3 skipped) | send 0.77 s | Admitted from the cache; report valid |
| One shard changed (one byte) | **220,667,872** (exactly that shard) | 128 s | Report valid |
| Upload killed after 50 s, lab manager restarted, sent again | **144,121,824** = 220,667,872 − 76,546,048 already staged | 77 s | Resumed at offset 76,546,048; report valid |
| A shard changed after sealing | rejected | 123 s | The sender's running hash refused it at the end (`the local file no longer hashes to …; not sent`); the server never installed it; no request was posted |
| A byte flipped in the lab cache, `lab-agent admit --verify` | – | 0.32 s for 440 MB | `refused`: `blob pack tiny-00001-of-00002.gguf b551b605…: does not match its digest`, no pack view; after restoring the byte, `admitted` |

Every lab-side step used only the package, the release and the blob cache: the lab machine had no factory store, repository or path. The stored `lab_report` carries `request_id`, `package_id`, `contract_sha256`, `release_digest`, `admission_id`, `admitted_image` (manifest digest, platform `linux/arm64`, resolved locally), `admitted_executable_sha256`, `admitted_pack_sha256`, `admitted_launch_digest` and `verdict`.

### Image layering on the Spark

`lab_build assemble` of `llama-server-cuda-sm121` (Unix Makefiles, -j8 on CPUs 12–19, 16 GB cap, no ccache on the host), twice, with a one-line change to `tools/server/main.cpp` between the builds, each exported to one reused OCI layout:

| | Build A (cold slot) | Build B (warm slot) |
|---|---|---|
| Compile | 230 s | 0.9 s |
| Image + OCI export | 6.3 s + 10.6 s | 1.1 s + 0.7 s |
| Total | 251 s | 3.5 s |

| Runtime layer | Uncompressed | Compressed | A → B |
|---|---|---|---|
| Base (16 layers, pinned digest) | about 7.6 GB | 2,542,532,128 | same |
| `toolkit` (libcudart, libcublas, libcublasLt 13) | 693 MB | 543,950,027 | same |
| `ggml` (4 libraries) | 51.5 MB | 25,730,634 | same |
| `engine` (libllama, libllama-common, libllama-server-impl, libmtmd) | 17.9 MB | 6,760,871 | same |
| `bin` (llama-server) | 86 kB | 10,778 | **changed (10,779)** |

**Bytes that differ between A and B: 10,779 (layer) + 4,116 (manifest) + 22,236 (config) = 37,131 bytes**, against 3,118,984,470 compressed bytes in the image. The current r8 images (`factory/llamacpp:muse-r8-e0-17e4594f0`, 3.14 GB of content, shown as 8.4 GB unpacked) add one 785 MB `COPY app/` layer, so any change there makes a new layer of that size. Both new images ran `llama-server --version` (`version: 1.0.0-dev (build 12493, commit 9048bad8d)`, with the host driver library mounted read-only, no GPU device, no network). The images were removed afterwards.

The first attempt also found a real defect, fixed before these numbers: with one fixed timestamp on every staged file, BuildKit's context sync (size and timestamp) kept the old executable in build B, which had the same size. Timestamps are now derived from the content, and the packaging version is part of the build key, so the faulty receipts were not reused.

### Build once per key; x86-64 CPU smoke

Inside the factory container on the x86-64 workstation (2 vCPU, -j4, Ninja, ccache): a source bundle of the same one-line llama.cpp change, assembled with `llama-cpu-smoke`:

| Step | Time |
|---|---|
| Cold build (157 compile steps) | 140 s |
| Same build key again | 0.07 s (receipt reused, logged) |
| `llama-simple` on the two-shard tiny GGUF | 18 s, 8 tokens, prints the diff's line |

### Container smoke (`deploy/factory/smoke.sh`, 2026-11-30, revision `867c37178e21` + this lane's files)

| | linux/amd64 (workstation, Docker Desktop, docker 29.9.3, 16 GB) | linux/arm64 (Spark, docker 29, `nice -n 10`) |
|---|---|---|
| Build | 46 s first, 8 s warm | 33 s first, 5 s warm |
| Scheduler smoke (5 scenarios) | 13 s, PASS | 6 s, PASS |
| pytest spot subset (7 files, 97 tests) | 27 s, PASS | 15 s, PASS |
| Loopback delivery + lab admission (2 × 2 MiB) | 13 s, PASS (loopback itself 0.6 s) | 7 s, PASS (0.44 s) |
| Whole run, warm | about 61 s | 33 s |
| Left behind (containers, images, volumes, networks by the smoke label; token dirs) | none | none |

### Factory image

| | linux/amd64 (workstation) | linux/arm64 (Spark, native, CPUs 12–19) |
|---|---|---|
| Build | 91 s cold, 13 s after a source edit | 35 s |
| `python -m jiuwenswarm.factory.cli --help` | ok | ok |
| `pytest` lab, release and store subset (75 tests) | 75 passed, 17 s | 75 passed, 15 s |

## Rerun the smoke

Lab machine (the lab manager and a command lab agent next to it; tokens are files you create):

```bash
jiuwenswarm-factory lab-server --mailbox $LAB/mailbox --host <tailnet address> --port 5175 \
    --factory-token-file factory.token --lab-token-file lab.token
jiuwenswarm-factory lab-agent --mailbox $LAB/mailbox --lab spark-lab --profile spark-gb10 --state $LAB/agent \
    serve --adapter command --command "python3 <lab command> {output} {admission} {pack}" --interval 3
```

The lab command only has to write `{output}/report.json` (for the smoke: both tests in `not_run`, outcome `partial`) and may list `{pack}`. Run both under a memory cap on a shared Spark and stop them afterwards.

Factory machine, in the factory container (`deploy/factory/smoke_delivery.py`, configured by environment only; see its docstring):

```bash
docker run --rm -v <home>:/var/lib/factory -v <checkout with a small diff>:/src -v <pack dirs>:/packs:ro \
  -v <factory.token>:/run/secrets/factory_lab_token:ro \
  -e FACTORY_LAB_MANAGER_URL=http://<lab address>:5175 -e FACTORY_LAB_TOKEN_FILE=/run/secrets/factory_lab_token \
  -e SMOKE_SOURCE=/src -e SMOKE_BASE=<base commit> -e SMOKE_ENGINE_DIGEST=<image id on the lab> \
  jiuwenswarm-factory:dev python deploy/factory/smoke_delivery.py init       # then:
  ... python deploy/factory/smoke_delivery.py send /packs/a first             # all blobs
  ... python deploy/factory/smoke_delivery.py send /packs/a second            # sent_bytes 0
  ... python deploy/factory/smoke_delivery.py send /packs/b third             # one shard changed: that shard only
  ... python deploy/factory/smoke_delivery.py report <request id>             # verdict, release and admission fields
```

A tiny pack: split any small GGUF with `llama-gguf-split --split --split-max-size 200M`; copy the directory and flip one byte of the last shard for the changed pack.

Use a throwaway `FACTORY_HOME` for this smoke; `smoke_delivery.py done` removes it afterwards (it refuses a home without the smoke's `smoke-source.json`). On the lab, stop the lab manager and agent and remove the smoke mailbox directory, or run `jiuwenswarm-factory cleanup --mailbox <dir> ...` (see `cleanup --help`).

### Live delivery smoke

On the Spark, with a real OCI layout and pack already available, run:

```bash
python -m deploy.factory.smoke_delivery live CONFIG_JSON EVIDENCE_DIR
```

The config supplies `contract`, `manifest`, `pack_root`, `layout`, `executable`,
`launch`, `workload`, `arm` and `request`. The smoke uses authenticated
loopback HTTP on port 5175. Use a fresh evidence directory for each run.
Read `release.json`, `transfer.json`, `admission.json` and
`factory-report.json` there to match the release and request through lab
admission and the measured report. The smoke exits successfully only for a
valid factory report with verdict `pass`.

## Open items

- **Cross-compiled Spark images are untested end to end.** `spark_engine` accepts an x86-64 builder with `$FACTORY_CROSS_TOOLCHAIN` (readelf dependency walk, `--platform linux/arm64` packaging), unit-tested only; no x86 host here has the CUDA 13 sbsa toolchain. `lab_build` has no cross recipe yet.
- **Engine blobs by OCI layout** (`engine.layers`, `release.oci_view`, `release.load_oci`) are unit-tested with a synthetic layout; the two-machine smoke used the engine by digest (already on the lab). Registry push and an empty-daemon pull by platform digest are not exercised.
- **Parallelism is across blobs only.** One very large shard moves as one sequential, resumable stream; splitting one blob into parallel ranges is not implemented.
- **Admission trusts the receipt-time hash** unless `--verify` (or `CommandAdapter(verify_blobs=True)`); a byte changed in the cache later is caught only by a verifying admission.
- **Source bundles with `include_base`** now pack with one thread so the same base gives the same bytes; earlier bundles may differ in bytes for the same tree and are then sent again.
- **Lab-side resource lease** (memory, GPU exclusivity) is still the lab command's job; admission checks only the declared limits (zero swap on the Spark).
- **The CUDA toolkit libraries the build links** are kept in their own stable layer rather than dropped in favour of the base image's newer copies; dropping them changes the runtime the engine measures with and needs an owner decision.
- `build_job.py` (not in this lane) pins `spark_engine.py` and `lab_lifecycle.py` by hash, but `spark_engine` now also imports `lab_build.stage_runtime`.
