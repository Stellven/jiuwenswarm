# Docker executor on one Spark

The host Agent uses the local Unix Docker socket and the standard library. Only the workload images contain evaluator and profiler dependencies. The operator controls the daemon, images and cache. Access to Docker is a host-level privilege; this is a trusted host service. A workstation or Manager reaches the Agent's typed control interface. Workload containers get neither that interface's credentials nor the Docker socket.

See [qualification.md](qualification.md) for the observed host inventory, image build recipe, asset provenance and the separately approved small-model qualification procedure.

## Qualify the Agent, Docker and mailbox together

For the working-tree v0.4 Manager, follow [the v0.4 real-Docker qualification](factory.md#qualify-the-same-v04-requests-with-real-docker). The wrapper described below uses the pinned Muk Manager for compatibility. Both real-Docker commands default to the template's shared Spark lock at `/var/lib/jiuwenswarm-lab/locks/spark-gb10.lock`. Supply `--host-lock` if the deployed operator profile uses a different physical lock.

The `infrastructure-probe` operator profile enables one registered CPU workload, `docker-probe/1`. Each grant binds an exact request. The wrapper starts the host Agent with `serve --mailbox-binding`, starts a private loopback Muk Manager and mailbox, dispatches two separate attempts and checks both receipts. Each attempt has one container and one fresh workspace. The daemons use ephemeral ports. The fixed Python program uppercases the staged bytes, creates its scratch marker exclusively, writes one file and emits stdout and stderr.

For an offline demonstration, the following commands use the real HTTP mailbox and a simulated Docker CLI. The fixture writes the two result summaries under `exchange/result-1.json` and `exchange/result-2.json`, each labelled with its Docker boundary. Run them from the repository root with a Python environment that includes the factory dependencies.

```bash
PYTHON=python3 deploy/lab_agent/test_muk_integration.sh --all
fixture_dir="$(mktemp -d)/cpu-probe"
PYTHON=python3 deploy/lab_agent/run_docker_probe.sh --fixture "$fixture_dir"
```

From the checkout root, inspect Docker as the **same service identity and in the same service environment** that will run the Agent. The template uses `spark-lab`. The *docker-access* command reads the invoking process's groups, socket metadata, daemon version and image inventory. An unreachable daemon yields null API and image fields. The command prints a diagnostic document even when access fails. Check its fields.

```bash
python3 -B -m jiuwenswarm.lab_agent docker-access
systemctl show spark-agent.service -p LoadState -p User -p MainPID
```

The real run requires an authorized, unprivileged host service identity with access to the local Unix Docker socket, a local approved Linux/ARM64 image containing `python3` with its standard library and no declared Docker volumes, and a private writable directory visible at the same path to the daemon. With the supplied systemd hardening, use storage under `/var/lib/jiuwenswarm-lab`. Use the exact repository digest or full local image ID from the operator. The host interpreter must have the pinned factory's Python dependencies (including `jsonschema` and `PyYAML`), and the checkout must contain the pinned factory Git object named by `prepare_muk_runtime.sh`. These commands assume that the operator has exported the approved pin and that the parent state directory already exists and is writable by the service.

```bash
: "${SPARK_AGENT_CPU_TEST_IMAGE:?set the approved local immutable image pin}"
python3 -B -m jiuwenswarm.lab_agent docker-access --image "$SPARK_AGENT_CPU_TEST_IMAGE"
probe_root="/var/lib/jiuwenswarm-lab/cpu-probe-$(date -u +%Y%m%dT%H%M%SZ)"
PYTHON=python3 deploy/lab_agent/run_docker_probe.sh "$probe_root" "$SPARK_AGENT_CPU_TEST_IMAGE"
```

The wrapper provisions an isolated instance, using `init` and `stage` before service startup. Keep the evidence directory. Each `result-N.json` identifies the request, attempt, full container ID, output SHA-256, cleanup state and Manager receipt. The native journal is under `spark/journal/`. The raw container write survives in `spark/spool-docker-output/g<generation>-<attempt>/output.txt`; the supervisor captures a bounded copy into `spark/spool/<attempt>/probe/docker-probe/output.txt`. Only that attempt’s scratch and output directory and a single read-only input file are mounted. The sealed spool, journal, credentials and Docker socket stay on the host. Keep the raw copy under the site's evidence-retention policy. Cleanup removes the recorded container and disposable scratch. A cleanup uncertainty quarantines the worker. The receiver verifies the stored report and attachments and the Agent records a matching custody receipt in its journal. A lost upload or receipt can be retried from disk.

The example sets one CPU, 64 MiB RAM, 16 PIDs, a 64 KiB per-file size limit and a bounded local Docker log. It uses `runc`, no network, no GPU, no image pull, a read-only root filesystem and a 60-second total execution budget per attempt. Read `probe-runtime.json` for inspected controls, `container-exit.json` for status before removal and `resources.jsonl` for the host/cgroup sample. An unavailable container sample has a reason. The separate in-process resource record covers the probe Python process. These values do not measure engine speed or GPU memory.

## Model benchmark execution

An exact request binds one arm, its engine build and digest, GGUF manifest, tokenizer, chat template, cases and budgets. The operator profile binds the local RepoDigests of client, engine and optional diagnostic images, an immutable llama.cpp source revision, exact local driver, GPU index/name, fixed model entry filename, and Docker resource settings. An image must identify Linux/ARM64 and have no declared volume. The selected GB10 must show no compute processes and 0% sampled utilization at approved execution preflight. Missing/ambiguous device identity, usage or post-run health prevents a ready result. File-cache state and large unified-memory residency can persist after cleanup.

A user-defined internal Docker network connects the client to the run's engine by its generated container name. Ports stay private on that network. Every container uses a read-only root filesystem, no added Linux capabilities, no-new-privileges, a fixed host service UID/GID, CPU and RAM limits, bounded PIDs and a rotating bounded log. Configure a non-root service user with read access to verified staged assets. The local runtime needs recursive read-only bind support. No binds are writable. The client uses runc and has no GPU device. The engine and diagnostic container receive exactly one NVIDIA device. Device selection and the host memory-availability floor do not cap device memory allocations.

The scratch budget is split six ways among the active engine and client. Each has capped tmpfs for /tmp, /work and /dev/shm. Run a preflight during image qualification to ensure the tool outputs fit the per-mount and container RAM limits. Engine and client images require /bin/sleep, /bin/sh, head, tail and cat. The approved engine supplies llama-server. The diagnostic image must also supply nsys, Python 3 with sqlite3, a working storage/export combination, and sufficient writable space for both the report and its SQLite export. The regular engine is stopped and its evidence saved before the diagnostic engine starts. The service creates no named or anonymous Docker volumes, publishes no ports, and never pulls during a run.

Linux MemAvailable, free disk, GPU occupancy and control inspections provide point-in-time checks. A foreign process can start later. Coordinate with other operators to make the device exclusive for a qualification window. Docker's memory and CPU limits are **per active container**. Budget for two active containers and host overhead. The image label binds the operator's approved build attestation. Qualification must independently verify that the actual binaries and plugin compatibility match it.

## Measured work

| Case | Operation and evidence |
| --- | --- |
| smoke/1 | One unprofiled native llama-server POST to /completion using the approved raw prompt, token cap, zero temperature, seed 1234 and disabled prompt cache. response.json retains actual body, token counts and client time through the complete response. exact_text compares raw strings, preserving whitespace. |
| llama-benchy/0.4.0 | Native CLI runs on the unprofiled engine at concurrency 1, depth 0, no warmup or prompt adaptation. The selected corpus is copied from a read-only mount to the tool's native cache; its local tokenizer.json must load. Corpus offset selection uses NumPy seed 1234. The tool makes three unscored model-list requests to estimate base latency and runs the requested number of generation requests. prompts.jsonl identifies each generated context and user message, progress.jsonl records native start/end and token counts, and benchy.json contains native per-run values. Actual completion lengths may be lower than the configured ceiling. Each summary mean must match its listed samples within relative 1e-8 or absolute 1e-9. Decode needs multiple distinct token arrivals. Missing usable timing/token samples invalidate coverage. TTFT measures first content-bearing token. Prefill is the native client's estimate, not an internal CUDA counter. |
| infer-check/0.2.6 | The native TestRunner runs one supplied raw prompt 2–10 times on the unprofiled engine via /v1/completions, temperature zero. determinism.json includes the outgoing prompt, actual texts and usage, and the native scorer result. The receiver checks response cardinality, alias, input identity, generated token ceiling and fraction identical to the first response. The operator enables it only with the matching client image label. |
| nsys/1 | One final diagnostic engine starts under nsys profile. CUDA/NVTX trace collection includes engine startup, readiness and the requested smoke prediction. No CPU sampling or context switches are requested. The worker stops the named capture, transfers trace.nsys-rep, exports SQLite inside the owned engine container and requires positive CUPTI kernel activity. capture.json records count, operator-pinned profiler version and inspected container ID. The receiver checks report header, capture metadata and file manifest. The receiver does not run a second Nsight export. Diagnostic latency is labeled diagnostic_only. Any matched profiler overhead measurement requires its own approved comparison. |

The llama-server invocation binds the pinned GGUF model, fixed alias, separately pinned chat-template file, one parallel slot and an 8192-token context. The model's internal tokenizer is encoded in the GGUF. The separately pinned tokenizer is used by the benchmark client for corpus sampling. The operator must verify that the model, tokenizer and template are compatible. Raw completion smoke and repeatability cases bypass chat templating. No CPU core affinity, clocks or power controls are assumed.

## Supervisor and recovery

Journal create/start intent precedes each external Docker operation. A name includes a hash of owner, attempt and generation. Recovery checks exact IDs and matching owner, attempt, generation and name labels. A created object can be adopted for cleanup after a crash between external creation and writing its ID. An ambiguous create intent with no discoverable object quarantines the target. An already-started container never gets a second inference launch on recovery. An unknown owned object or mismatched identity also quarantines the target; unrelated workloads are preserved.

The deadline covers preflight, network/client creation and native engine readiness. Each case gets its own limit. Cleanup has a dedicated reserve and runs independently of execution success. Host evidence already streamed survives Docker cleanup. On timeout or cancellation the Agent first freezes the owned client using Docker pause (falling back to an immediate owned-client stop), because disconnecting a host-side exec does not terminate in-container inference requests. It resumes a frozen client to copy partial results only after removing every known engine. Already accepted work may run until the engine processes its stop signal. While an interrupted container is reachable, the worker requests profiler finalization, signals its exact native process in the owned container, saves bounded engine log tail and native exit status, and copies available partial benchmark files to recovered/. Container stop has a bounded grace before Docker escalates. Docker container exit code and OOM flag describe the supervisor container; the optional native-exit file describes the engine subprocess. A hard host or container crash can lose bytes still in tmpfs. Partial files and uncertain capture completion do not qualify a case. Recovery can report missing observations while preserving existing host evidence. Host storage availability, daemon timeouts and ambiguous ownership can require operator reconciliation.

The resource spool records tick-level UTC and monotonic times, Agent process RSS/CPU, per-container cgroup-v2 memory and CPU, process RSS, MemAvailable and same-tick summed RSS. Reads within a tick are sequential. Shared pages can be counted in more than one process RSS. Cgroup memory includes file-cache charges. Unsupported/process-exit samples are null, and a partial sample cannot yield a full sum. The profiled engine's cgroup includes its profiler. Approximately every five seconds the Agent attempts one device-wide utilization sample limited to one second; this includes all processes using that GPU. PSS and engine CUDA allocations are unavailable. Additional host processes, Docker daemon overhead and device allocations cannot be inferred from summed RSS. Report actual supervisor memory against the proposed 128 MiB idle and 256 MiB active targets only after measuring this deployment with a matched workload.

The collection loop limits raw copies by remaining evidence bytes and reserves 64 KiB for reporting metadata. Docker stdout/stderr are streamed in bounded chunks. Scratch and log caps can legitimately cause a failed or partial report. Evidence finalization hashes bounded data from local disk and synchronizes it; physical disk latency is outside the application’s hard timing guarantees. Control transfer applies a deadline per artifact transfer. Reconnect, verification and durable receipt latency are separate from GPU/test duration.

## Isolated tests

From the repository root run the following. The optional native package tests run if this interpreter contains the pinned client packages.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests/unit_tests/lab_agent -p test_spark_docker.py -v
```

A setup operator can separately opt in to the CPU container integration test after supplying an existing allowlisted digest-pinned local image containing /bin/sh. It inspects the image, creates one restricted CPU-only container with no network, verifies exact output and removes its inspected ID. No test implicitly builds or pulls an image.

```bash
: "${SPARK_AGENT_CPU_TEST_IMAGE:?supply an approved local RepoDigest}"
SPARK_AGENT_CPU_DOCKER_TEST=1 PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
    -s tests/unit_tests/lab_agent -p test_spark_docker.py -k disposable_cpu_image -v
```
