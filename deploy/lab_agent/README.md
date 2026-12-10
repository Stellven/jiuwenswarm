# Spark Lab Agent

The Agent accepts an exact, operator-authorized test plan for one engine arm on one Spark. Its persistent worker owns the execution. A caller can disconnect after submission, reconnect with the same attempt ID and retrieve the result. The Agent selects neither test policy nor baselines. The factory can deliver a sealed request through Muk's HTTP mailbox and receive its verified evidence. A direct control client and development receiver are also available.

```text
Manager or fixture client  —— authenticated /v1 over loopback or SSH forward ——> Spark Agent
       ↑                                                                         │
       │                                local SQLite journal, event sequences, asset pins
       │                                                                         ↓
verified report + receipt             disposable private network, engine + benchmark client
       ↑                                                                         │
       └———— sealed report, raw files, hashes, ranged retrieval ———— local SSD evidence spool
                 receiver commit → digest-bound ACK → eligible for explicit retirement
```

To exercise the factory route end to end, follow [the pinned Manager and HTTP mailbox walkthrough](factory.md). The diagram above shows the direct control route.

To check container creation, execution, cleanup and the Manager receipt together, use the [CPU Docker qualification](docker.md#qualify-the-agent-docker-and-mailbox-together). Its offline mode also saves both attempts for inspection.

To test the working-tree v0.4 Manager and Agent together from a browser, run the [two-request CPU probe on port 5175](factory.md#test-the-lab-manager-v04-branch-with-the-spark-agent).

## Watch one fresh mailbox run in a browser

Activate a Python 3.12 environment with PyYAML and jsonschema. From the repository root on Spark, start the single-request viewer:

```bash
PYTHON=python deploy/lab_agent/start_mailbox_demo.sh --port 5175
```

In a VS Code Remote SSH window, forward **5175** from the Ports panel and open the forwarded address. Both walkthroughs use this port, so run one viewer at a time. Click **Start a run**. The page follows one new request through the real Manager, HTTP mailbox, Agent journal, returned report and evidence receipt. Click a stage to inspect its data. Refreshing the page reconnects to the same run. Another click after completion starts a new request with its own identifiers.

The engine response and inference metrics come from a CPU fixture. A short presentation pause between actions gives the browser time to show each handoff. The start command prints the local evidence directory. The viewer binds to loopback and exits with Ctrl+C.

## Start with the executable offline demonstration

From the root of the checkout containing this change, use Linux with Python 3.12. The destination must be a **new** directory. All files the demo writes go under that directory. The printed ACK hashes depend on the run. The model output, latency, and engine lifecycle are fixtures. The HTTP server, SQLite transactions, cache, raw artifact hashes, receiver and ACK are real implementations.

```bash
python3 -B -m deploy.lab_agent.offline_demo "$(mktemp -d)/two-attempts"
python3 -B -m jiuwenswarm.lab_agent --config deploy/lab_agent/operator.template.json doctor
python3 -B -m jiuwenswarm.lab_agent --help
```

The first command prints one completed attempt and one ACK digest for each of two separate requests. Each request is submitted twice to exercise deduplication. Doctor reads configuration and permitted host facts. With the shipped operator template, readiness is false. Check the returned JSON even if the command exits successfully.

[Verification results, coverage and exact changed files](verification.md)

## Implementation inventory

| Files relative to this checkout | Responsibility |
|---|---|
| `jiuwenswarm/lab_agent/__main__.py`, `service.py` in the same package | Operator CLI, independent persistent worker, validation, admission, lifecycle, cleanup, report assembly and verification |
| `jiuwenswarm/lab_agent/policy.py`, `assets.py` | Versioned capability/plan and grant checks, manifest validation, verified local cache, active pins and explicit eviction |
| `jiuwenswarm/lab_agent/journal.py`, `evidence.py` | Local SQLite reservations and intent log, sequenced events, manifests, ranged evidence and ACK-gated retention |
| `jiuwenswarm/lab_agent/transport.py`, `client.py`, `receiver.py`, `factory_bridge.py` | Bounded role-separated loopback HTTP, client, development receipt transaction and explicit factory format bridge |
| `jiuwenswarm/lab_agent/docker_backend.py`, `adapters.py`, `gsm8k.py`, `telemetry.py` | Allowlisted Docker operations, registered tool contracts/parsers, host and cgroup measurements |
| `deploy/lab_agent/requirements.lock`, `operator.template.json`, `spark-agent.service`, `ssh-forward` | Standard-library supervisor dependency declaration, disabled operator profile, deployment templates |
| `deploy/lab_agent/Dockerfile.client`, `client-arm64-py312.lock`, `workload_client.py`, `prepare_qualification.py`, `prepare_gsm8k.py`, `qualification.md`, `docker.md` | Separate client build and approved small-model qualification preparation |
| `deploy/lab_agent/examples/`, `offline_demo.py`, `factory.md` | Golden request/asset/policy/contract/package/report/manifest/ACK, reproducible generators, synthetic transport exercise and factory integration |
| `tests/unit_tests/lab_agent/` | Lifecycle, policy, parser, recovery, transfer, memory and schema compatibility tests. `factory_reference/` contains the original four schema test oracles. |

The active branch already had a small standalone Lab Agent prototype and its unit test as local work. The deployment entry point is `python -m jiuwenswarm.lab_agent`. The native Spark protocol has explicit request, report, capability, asset and ACK versions. The factory mapping targets the original versioned formats inspected in the M2 Git ref. The optional mailbox worker and factory receiver implement the request and receipt exchange. The Manager team owns production routing, credential distribution and comparison decisions. [Factory exchange and compatibility](factory.md)

## Operator deployment sequence

These are preparation and deployment instructions. Docker access, image setup, service installation and GPU execution each require the site's normal authorization.

1. **Install the reviewed revision on the Spark.** Publish this change through your usual review process first. A fresh clone of the historical base commit alone lacks this implementation. Use the checkout containing the reviewed files at `/opt/jiuwenswarm` (or adjust the unit's working directory and executable together). In that directory:

   ```bash
   python3.12 -m venv .lab-venv
   .lab-venv/bin/python -m pip install --no-index --require-hashes -r deploy/lab_agent/requirements.lock
   .lab-venv/bin/python -m jiuwenswarm.lab_agent --config deploy/lab_agent/operator.template.json doctor
   ```

2. **Prepare images and policy.** Follow the pinned ARM64 client build instructions, fill in exact engine/client and optional profiler RepoDigests, verify labels and engine commit, and stage the permitted images in an approved setup window. Verify the NVIDIA runtime on the target. A digest proves byte identity; registry provenance and authorization are operator inputs. Give the dedicated service identity access to the local Docker socket using the site's existing privileged-service policy. Docker membership conveys powerful host access. [Build recipe, hardware evidence and limits](qualification.md)

3. **Provide trusted local configuration and durable storage.** Copy the operator template to `/etc/jiuwenswarm-lab/operator.json`. Configure the target, stable owner, fixed host-wide lock, adapter versions, limits, reservation floor, image pins, paths, and exact server-side grants. Keep source, cache, journal (including WAL), scratch and evidence on trusted persistent host paths. Use private operator/service-owned directories on local SSD, with enough room for cached inputs, transfer backlog and scratch. Provision a read-only approved source tree for staging. Fill the three role credential files with distinct cryptographically random alphanumeric values of 32–128 characters, readable by the service, with mode 0600 or 0400. Deliver client copies via the site's secret provisioning. Keep grants, credentials, source bytes and evidence outside Git.

   ```bash
   AGENT=/opt/jiuwenswarm/.lab-venv/bin/python
   CONFIG=/etc/jiuwenswarm-lab/operator.json
   "$AGENT" -m jiuwenswarm.lab_agent --config "$CONFIG" doctor
   "$AGENT" -m jiuwenswarm.lab_agent --config "$CONFIG" init --confirm-empty
   ```

   Use `init` **only on a reconciled, freshly provisioned target**. Loss of a previous journal requires recovery. With the service identity and approved staging budgets, stage each input by manifest; repeat for model, tokenizer, chat template and any required dataset. `SOURCE` is the configured source directory; the byte entries must already exist there.

   ```bash
   "$AGENT" -m jiuwenswarm.lab_agent --config "$CONFIG" stage \
     --max-bytes "$APPROVED_STAGE_BYTES" --timeout-seconds "$APPROVED_STAGE_SECONDS" "$MANIFEST"
   ```

4. **Compose and authorize a small request.** The proposal tool requires real package/contract files, four verified manifests and a populated profile. Use the exact command and settings in the qualification guide. Request approval for the resulting digest, target, limits, attempt and time window. Publish the independent grant into the operator profile **before** starting the worker. For two qualification attempts, either provision two exact reviewed grants up front or coordinate an approved policy deployment between attempts. The Agent reads its operator profile at startup. [Qualification proposal](qualification.md)

5. **Start the persistent Agent.** Install the supplied systemd template through normal service management, or run the same entry point in a supervised foreground process for qualification. Run only one worker per physical target, sharing the same stable owner/lock even across operator config upgrades. Template defaults assume remote port 8179, local SSD, and a `spark-lab` service account. Set `TimeoutStopSec` above the approved cleanup and I/O deadlines if those are changed.

   ```bash
   "$AGENT" -m jiuwenswarm.lab_agent --config "$CONFIG" serve
   ```

6. **Connect from the Manager.** From a checkout of the same reviewed version on the client, open a dedicated terminal for the tunnel. Set `SPARK_ALIAS` to the operator-provided SSH host alias and `KNOWN_HOSTS` to the file containing the independently verified host key.

   ```bash
   deploy/lab_agent/ssh-forward "$SPARK_ALIAS" "$KNOWN_HOSTS" 18179
   ```

   The helper forwards client loopback 18179 to Spark loopback 8179. An existing trusted loopback route can use 8179 directly. HTTP POST of a bounded JSON request and a committed local SQLite transaction provide one delivery protocol over the tunnel. The SSH session owns only the connection. Restrict the SSH identity to local forwarding to `127.0.0.1:8179`, disable interactive sessions, agent/X11 forwarding and reverse listening. For example, review an authorized-key restriction `restrict,port-forwarding,permitopen="127.0.0.1:8179",command="/bin/false"` along with account policy `AllowTcpForwarding local` and `PermitListen none`. The client uses `ssh -NT`. These are templates for the SSH administrator.

7. **Submit, verify and acknowledge.** In a second Manager terminal, set `REQUEST` to the original approved request JSON, `ATTEMPT` to its exact attempt ID, the three `*_KEY` variables to private role-file paths, and `RECEIVER` to the private host-persistent **development receiver** directory. Run from the reviewed repository root. The shell function routes commands over the existing tunnel.

   ```bash
   lab() { python3.12 -m jiuwenswarm.lab_agent --port 18179 --token-file "$1" "${@:2}"; }
   lab "$READER_KEY" capabilities
   lab "$CONTROL_KEY" submit "$REQUEST"
   lab "$READER_KEY" status "$ATTEMPT"
   lab "$READER_KEY" events "$ATTEMPT" --after 0
   ```

   Wait until `stage` is `reported`. If disconnected, reopen the tunnel and request status/events for the same attempt. For a new event page, pass the last delivered sequence to `--after`. Persist receiver-side events before `ack-events ATTEMPT SEQUENCE` using the receipt role. Authorized cancellation uses `lab "$CONTROL_KEY" cancel "$ATTEMPT"`. Then:

   ```bash
   lab "$READER_KEY" report "$ATTEMPT"
   lab "$READER_KEY" export "$ATTEMPT" "$RECEIVER" --request-file "$REQUEST" > "$ATTEMPT.ack.json"
   lab "$RECEIPT_KEY" ack "$ATTEMPT" "$ATTEMPT.ack.json" --receiver "$RECEIVER"
   lab "$READER_KEY" transfers "$ATTEMPT"
   lab "$READER_KEY" status "$ATTEMPT"
   lab "$READER_KEY" capabilities
   ```

   Export verifies every file against the manifest, re-scores summaries against retrieved native output, and commits the report, receipt and outgoing ACK. Repeat export/ACK with the same identities after a lost connection. Check the matching manifest/receipt digests, execution outcome, report validity, check outcome, clean termination and target readiness separately. A valid failed test can and should be recorded. A completed smoke case with no requested correctness checks carries no model acceptance decision. The receiver's objects and metadata database reside under `$RECEIVER`.

8. **Second run and rollback.** Use a second approved request with distinct request, idempotency and attempt IDs. An authorized retry of the same logical request must instead identify the predecessor in its separate grant. Repeat step 7 through the second receipt. Stop admissions and quiesce the service before upgrade or rollback. Preserve the full journal, matching cache index and bytes, evidence, config and Manager high-watermarks. Keep the previous reviewed code, environment and images. Restore a mutually compatible set under the host lock and compare both hosts' outstanding attempts before opening admission. Never downgrade an unknown journal schema, remove another worker's resources, or generate a replacement journal simply to clear a busy target.

## Operations and measurement boundaries

### Paired greedy verification on Spark

Enable the benchmark with the `factory.activation-parity-prefix` extension in
the sealed format-2 contract. Set `env_gate` to the candidate's 0/1 environment
switch, `marker` to a literal log fragment emitted by the exercised path,
`baseline_image_id` to the stock image's locally staged OCI config digest
(`sha256:…`), and `pack_sha256` to the release pack identity. The release
supplies the candidate OCI image and the pack. Give its declared baseline and
candidate arms the same launch settings, with the gate set to `1` on the
candidate. Bind the baseline arm to a `stock` subject whose `identity.id` is
the stock image digest. Bind the candidate arm to the release's
`container_image` subject. Use `-m {pack}/<entrypoint> -np 1` and a
read-only `/pack` mount.
The runner launches a third instance of the candidate image with the gate set
to `0`.

For variants that report aggregate engagement at shutdown, set
`activity_counter` to the counter name on the marker line and add
`--no-warmup` to both launches. The counter must increase after readiness.
The attachment attributes this evidence to the isolated arm and its two
requests.

Declare two `llama-server` requests in order, each with an inline `prompt`,
`temperature: 0`, an explicit `seed` and `n_predict` between 2 and 256. The
second prompt must extend the first in both text and token IDs. The protocol
uses one sequential run and starts timing after readiness. Name
`candidate_activation`, `candidate_opt_out`, `greedy_token_parity` and
`exact_prefix_reuse` in the task to surface them as report checks. The
`client_ttft_ms` metric has separate values for the fresh and extended request
IDs. Request `warm_decode_tok_s` on the extended request and
`bit_exact_parity` for the greedy pair. The evidence attachment
`activation-parity-prefix.json` binds the streams and token IDs to the release,
pack, arms and request IDs. It records typed diagnostics for missing hooks,
unsupported requests and admission mismatches. Each engine run has its own log.

For Run 2 acceptance, set `promote_warmed_on_smoke_pass: true` in the paired
extension and budget four GPU launches. A passing smoke run automatically
relaunches the admitted candidate with startup warmup and a 4096-token context.
It measures three shared-prefix pairs with slot caching enabled and at least
128 tokens of generation budget per turn. The runner erases slot 0 before each
pair and uses the native reuse counter to verify the fresh and reused requests.
The sealed report includes `smoke` and `warmed_benchmark` sections with median
client TTFT, decode rate, server prefill rate and container cgroup peak memory.
The evidence attachment includes per-request samples and the effective launch.

The stock arm keeps its sealed `--n-cpu-moe` value. The candidate arm can set
its own value or omit the flag to use dynamic expert placement, and the opt-out
arm uses the same candidate arguments. When `workload.argv` is present, it
pins the stock arguments.

### Paired native verification on x86-64 Linux

Use the `x86-64-cpu` Lab profile with the command adapter
`python -m deploy.lab_agent.spark_command_adapter {package} {output} {payloads}`.
Keep the Scheduler, Manager, Agent and staged GGUF pack on the same machine.
Compose the compiled candidate as `factory.lab-package/2` using the
`llama-cpu-runtime` assembly recipe and the paired format-2 contract. The
release carries the executable and its companion libraries in a sealed
`linux/amd64` layer. The Agent verifies and extracts that runtime for local
execution. The executables must support the host Linux ABI.

Set `FACTORY_LAB_STOCK_BINARY` to the local stock executable and put
`sha256:<stock-executable-digest>` in the paired contract's
`baseline_image_id` field. Set `FACTORY_LAB_NATIVE_BINARY` to use a local
candidate executable that matches the sealed executable SHA-256. The
`native_x86_64` value of `FACTORY_LAB_EXECUTION_MODE` also selects this path.
Use the admitted pack and omit container resource limits in the launch.

The Agent starts each instance on its own ephemeral loopback port. With
`promote_warmed_on_smoke_pass: true`, it uses the same smoke and warmed
benchmark settings described above and reports native peak RSS from
`/proc/<pid>/status` as `process_rss_hwm`. The Agent retains combined process
logs and reaps each instance after its turn.

### Asynchronous M2 mailbox

Run `lab_loop_manager.py --config <sparks.json>` on Bluezone with the existing
gateway configuration and role-token files. The gateway publishes
`POST /v1/experiments` submissions to the same Spark mailboxes as Factory.
`wait: false` returns a persisted run ID immediately. Poll `GET /v1/runs/<run_id>`
for progress and results. Reuse the same `idem_key` and inputs when retrying.
With the Factory token, `GET /v1/queue` shows the published entries in each
Spark mailbox's receipt order. Use `?target_id=<target_id>` to inspect one
mailbox. The gateway identifies unavailable targets and displays their last
known pending deliveries with `stale: true`. A successful mailbox poll refreshes
that view. The operator's `lab-agent queue` command signals partial results on
standard error while keeping the pending list on standard output.
The gateway routes Factory packages only to targets that support the sealed
Lab profile.

The command worker resumes polling after a transient mailbox outage. It can
publish already completed output after reconnecting or restarting without
running the command again.

On Spark, run the command Lab Agent with `spark_command_adapter.py {package}
{output} {payloads}` and set `--recover-command "python spark_command_adapter.py
--recover {request_id}"` using the same interpreter and absolute adapter path.
Set `--preflight-command "python spark_command_adapter.py --preflight {package}"`
to check native source requests in the worker environment before claiming them.
An unavailable model or recipe leaves the delivery in `waiting_prep` with a
reason visible in the target mailbox’s `/v1/queue`. After remediation, the Lab operator can run
`jiuwenswarm-factory lab-agent release <request_id>` with the worker's
mailbox settings. Release preserves the original receipt and queue position. The worker checks readiness
again before accepting it.

The generated `lab-loop-agent.service` reads the optional
`~/.config/lab-loop/worker.env`. For legacy packages whose source subject is
`mimo` and whose contract has no explicit model, set `FACTORY_LAB_MIMO_MODEL`
to the absolute path of the staged GGUF. Set `FACTORY_LAB_BUILD_CACHE` if the
default `~/.jiuwenswarm-factory/lab-build` should be placed on another disk.
After editing worker settings, restart the idle Agent to load them. The deploy
script accepts `FACTORY_LAB_PROFILE` for the worker identity and defaults to
`spark-gb10`. Use a profile the installed adapter and recipes support.

For new native source requests, `FACTORY_LAB_MODELS_MANIFEST` points to an
operator-managed model inventory. It resolves the sealed contract's
`subject.model.name` to a verified local pack. Use the same
`factory.pack-manifest/1` file as release pack staging. Each manifest member has
its expected relative name, bytes, and SHA-256. The inventory may be written as
follows. Paths are absolute or relative to the inventory file.

```json
{
  "schema": "factory.lab-models/1",
  "models": {
    "mimo-mxfp4": {
      "aliases": ["mimo"],
      "manifest": "mimo/pack-manifest.json",
      "entrypoint": "MiMo-MXFP4.gguf",
      "launch_args": ["--cpu-moe", "--load-mode", "mmap", "--fit", "off", "--no-warmup", "--cache-ram", "0", "-t", "8", "-tb", "8"],
      "library_paths": ["/usr/local/cuda/lib64"]
    }
  }
}
```

Run `python -m jiuwenswarm.factory.lab_source_models mimo-mxfp4 --manifest
/absolute/path/to/models.json` as the service account after staging. It verifies
all pack bytes and GGUF shards once, then writes a verification receipt next
to the inventory. Preflight checks that the configured files still match the
receipt and any file pins in the request. Reverify a pack after replacing its
files. `root` may name a separate weights directory. If omitted, files are
resolved relative to the pack manifest. An explicit model request with missing
or mismatched assets is held until the requested pack is available.

Use `POST /v1/retries` on the Lab Manager with the Factory bearer token to replay
a terminal archived delivery. Supply its `original_request_id` and reuse the same
`retry_key` when resuming the retry. The original target is the default. The
retry receipt records the destination, original sealed report digest when
available, and the preserved source digests.

For a sealed OCI release with weights, the adapter uses the admitted pack and
its declared entrypoint unless the launch supplies a model argument. Launch
arguments can refer to the container's pack mount as `{pack}`. For older
packless workloads, set `FACTORY_LAB_STOCK_MODEL` and
`FACTORY_LAB_STOCK_LLAMA_SERVER` in `worker.env` to choose the local defaults.

For opted-in source-only Factory tasks, set `constraints.lab_delivery: custody`
in the task envelope. Point Scheduler at the gateway in mailbox mode. Run
`python -m jiuwenswarm.factory.lab_collect --scheduler-root <factory-scheduler>`
with the same mailbox endpoint and Factory role token, independently of Scheduler.
For one run home, use `--home <run-home>`. The collector writes into the existing
Factory store so RSI can observe results there.

### Measurement index, shared vocabulary, and N-Spark deployment

The gateway (`lab_loop_manager.py`) maintains a rebuildable SQLite measurement
index (`measurement-index.sqlite` by default, or `measurement_index_db` in
`sparks.json`) over the immutable Factory SHA-256 artifact store:

- `GET /v1/dictionary` returns the shared metric vocabulary and timing/accounting
  boundaries (`decode_rate`, `prefill_rate`, `ttft`, `whole_request_latency`,
  `peak_memory`, etc.).
- `GET /v1/measurements` queries cross-run measurements by `metric`,
  `measurement_status` (`measured`/`simulated`/`missing`), `timing_source`,
  `boundary`, `aggregation`, `target_id`, `model`, `memory_pool`,
  `release_digest`, `task_id`, `run_id`, and `limit`, returning each row's
  `report_sha256` and `report_pointer`.
- `POST /v1/measurements/rebuild` deterministically rebuilds the SQLite index from
  the Factory store (`factory_home`).

In `spark_command_adapter.py`:
- A versioned JSON attachment `measurement-record.json`
  (`factory.lab-measurement-record/1`) is emitted per run with run-level context
  (`model`, `hardware`, `environment`, `protocol`, `baseline`, `outcome`) and
  per-measurement `timing_source`, `boundary`, `aggregation`, `sample_count`,
  `measurement_status`, and `report_pointer`.
- Simulated failures emit `measurement_status: "simulated"` with `value: null`
  (no `0` / `9999` placeholder numbers) and place the measure test in `not_run`.
- Native model setup failures record `requested_model`, leave the observed
  model unset, and distinguish skipped checks from executed smoke failures.
- `ttft_ms` distinguishes server `timings.prompt_ms` (`unified_metric: ttft`)
  from client whole-request fallback (`unified_metric: whole_request_latency`).
- `peak_memory` is measured from the container's cgroup v2 (`memory.peak`,
  fallback `memory.current` / `docker stats`) and emitted with accounting boundary
  `container_cgroup_memory_peak` and `memory_pool: null` so queries filtering
  `memory_pool=gpu` never conflate container cgroup memory.

To provision the M2 mailbox and command agent, run
`deploy/lab_agent/deploy-spark-node.sh <target_id> <bind_host> [port] [repo_dir] [python_bin]`
on the Spark and register the node in `sparks.json`. By default, the worker
connects to the provisioned HTTP listener. A colocated worker can use the
listener's mailbox directory directly by setting `FACTORY_LAB_WORKER_MAILBOX`
to `$HOME/.local/state/lab-loop/mailbox`. For a remote HTTP(S) mailbox, set
`FACTORY_LAB_WORKER_MAILBOX` to its URL and set `FACTORY_LAB_TOKEN_FILE` in
`worker.env` to the remote mailbox's Lab-role token file. The worker group
defaults to `docker`. Set `FACTORY_LAB_WORKER_GROUP` to another group or leave
it empty to use the service user's existing groups. Restart active units while
idle to load changed settings.

- `backup NEW_PATH` produces a consistent online **journal** backup. Back up the cache index and objects, sealed spool, operator grant state and receiver separately under a consistent quiesced snapshot. Test restore in an isolated directory. Unknown or corrupt schemas fail closed.
- `evict DIGEST` operates on explicitly selected, unpinned cached assets. `retire ATTEMPT` is operator-triggered for an acknowledged result. An unacknowledged result remains retained even when disk space blocks new work. `record-loss ATTEMPT --operator NAME --reason RECORD` records an exceptional audited loss and requires independent notification to the Manager; it does not manufacture a receipt.
- On incomplete ownership, ambiguous create/start or readiness failure, inspect the attempt, exact Docker IDs and labels, scratch identity, SSD, independent GPU/port health, receipts, and cache pins. With the service stopped, `reconcile --generation N --reason RECORD` verifies live absence and records the operator's resolution of outstanding rows for the sealed owner. A remaining object, an unsealed owner, or a mismatched generation blocks release. The historical report keeps its original readiness verdict. [Manager handoff after recovery](factory.md#persistence-and-operator-recovery)
- Timestamps on journal/outbox and transfer records include UTC and process-host monotonic clocks. Compare monotonic timestamps within one boot. Measurement windows refer to each adapter's phase. The reported event includes wall time from admission through sealing and any overrun of the requested total. Storage flushes and safety cleanup can outlast a deadline. The Agent preserves the evidence and records the overrun. The unprofiled speed run precedes a separate profiler engine launch when requested. A diagnostic latency or whole-request latency is a different measurement from benchmark TTFT.
- Keep Linux Agent RSS, same-tick container RSS, cgroup memory, file cache, host MemAvailable, CUDA allocation and device-wide utilization distinct. A sample sum of RSS can include shared pages twice. Missing counters carry null values or reasons. The Linux GB10 host has unified memory. A GPU selector, ordinary container memory limit, or free-memory floor does not establish an exclusive CUDA memory quota.
- The offline memory test uses a separate actual supervisor PID, matching 10 ms sampling cadence idle/active, a real worker and an 8 MiB synthetic disk producer. It excludes workloads in containers and cache. It is a fixture overhead baseline. To qualify production overhead, repeat matched input/engine/temperature/cadence runs and compare the same phase, raw samples and independent scopes. Qualification of a profiler slowdown needs the same generated work in both runs.
