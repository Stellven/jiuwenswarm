# Spark Lab Agent

For an opt-in standard versus flash attention comparison in one GPU job, see [Resident decode screening](resident-decode.md).

For opt-in post-score Nsight diagnostics, see [Bluezone finalist profiling](TIER3.md).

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

### Cockpit waves on the shared Lab queue

The built-in Cockpit worker submits each admitted Bluezone wave to
`default_dispatcher()`. Configure the same absolute `FACTORY_LAB_DISPATCH_DB`
path for Cockpit and the Spark submission process on the Factory host.
The default is `lab-dispatch.sqlite` in the Factory home. Keep the database
and its adjacent lock directory on local storage shared by both processes.
The dispatcher database is separate from the Manager's device queue.

* Bluezone uses the two provisioned UUID lock files in `FACTORY_GPU_LOCK_DIR`.
  Set `FACTORY_BLUEZONE_GPU_IDS` to the two comma-separated UUIDs when the
  directory also contains other devices. They must match hardware discovery.
  A busy card leaves the whole pair waiting. The wave owner retains the
  lease through isolated builds, paired scoring and optional Nsight capture.
  Fresh seed qualification has its own paired request before planning.
* Use the queue-enabled Manager for the enrolled Spark workers. The Spark
  process calls `dispatch_next(target_profile='spark-gb10')` to submit and
  collect sealed jobs from its originating Factory store. A verified Manager
  admission releases the submission slot so both Sparks can run concurrently.
  The Manager selects the physical devices.

For a Spark submitter, configure `FACTORY_HOME` for the store that sealed the
packages, `FACTORY_LAB_MANAGER_URL` for the Manager and `FACTORY_LAB_TOKEN_FILE`
for its Factory token. Enqueue all packages before waiting. Use a stable,
unique submission key per intended run so a restart can collect the same job.
For example, the submitter can pass a sequence of key, task ID and package ID
tuples to this function.

```python
import time
from jiuwenswarm.factory.lab_dispatcher import default_dispatcher


def run_spark_jobs(campaign, wave, model, submissions):
    queue = default_dispatcher()
    jobs = [queue.enqueue(campaign, wave, "spark-gb10", model,
                          {"task_id": task, "package_id": package}, idempotency_key=key)
            for key, task, package in submissions]
    while any(job.state in {"queued", "leased", "running"} for job in jobs):
        queue.dispatch_next(target_profile="spark-gb10")
        jobs = [queue.get_job(job.job_id) for job in jobs]
        time.sleep(0.5)
    return jobs
```

Bluezone uses the same Lab Manager and Agent protocol with a co-located
Agent that can access the admitted source bundles. The default mailbox lives
under `wave-lab/mailbox` in the wave directory. For HTTP, set
`FACTORY_BLUEZONE_LAB_MAILBOX_URL` to a dedicated mailbox and provision
distinct `FACTORY_BLUEZONE_LAB_FACTORY_TOKEN_FILE` and
`FACTORY_BLUEZONE_LAB_AGENT_TOKEN_FILE`. Keep that mailbox separate from
the Scheduler custody and Spark endpoints. Host paths stay on Bluezone.

The wave result retains both the SHA-256 of the native `lab-report.json`
attachment and the Manager's report digest in `lab_dispatch`. Every measured
candidate tier requires stock measurements for the same tier, quantization
and two GPU UUIDs. Both publication and readback check this evidence. A
candidate can exit after Tier 1. A failed sibling build can leave a partial
report with a qualified finalist. A wave with no paired candidate measurements
fails and retains the verified diagnostic report, even if stock ran.

If the mailbox becomes unavailable during report collection, Cockpit releases
the GPU pair after three attempts and retries collection once through the queue.
If the outage persists, a failed job with `collection_pending` in its receipt
can be collected by calling `dispatch_wave` with the original inputs and attempt
ID. Keep the wave directory, mailbox and queue database intact. Recovery checks
the sealed package, original request and both report digests before accepting
the result. It never repeats the build or benchmark. A new campaign creates
a separate attempt. Cancellation, timeout and invalid evidence end recovery.

Managed waves can use `FACTORY_BLUEZONE_FAST_SCREEN=1` and
`FACTORY_BLUEZONE_RESIDENT=1` under the same lease. Arms with the same admitted
source can reuse a build. Each distinct launch still needs its own measurements.
The Agent retains screening and GPU time even if no candidate reaches Tier 1.
Screening alone cannot qualify a winner. Fresh and release waves keep their
original validation policy.

When the operator enables [Discord notifications](#discord-webhook-notifications-for-lab-reports),
Bluezone queues an intent after checking the Manager and native reports. The
first delivery attempt runs after GPU release. The outbox and delivery ledger
live under the wave's `wave-lab` directory. Use the same destination policy on
retry. A failed delivery leaves the verified Lab result intact.

#### Verify a real Cockpit wave

On the Bluezone PC, confirm Cockpit and its built-in worker use the candidate
revision. Use the same absolute run directory, `FACTORY_LAB_DISPATCH_DB` and
`FACTORY_GPU_LOCK_DIR` as Cockpit. Confirm that the Spark submitter uses the
same dispatcher database. The device inbox database is a separate queue.

With the local operator credentials and the fresh Bluezone build evidence
configured, the following opt-in test starts **one paid campaign** through
Cockpit. Run it once in the provisioned Python environment. It checks Factory
agent work, candidate builds, parity, the paired Lab report and the queue receipt.

```bash
BLUEZONE_LIVE_E2E=1 E2E_SHAPE=2x1x1 PYTHONPATH=. \
  python -m pytest -o addopts='' -q -s tests/factory/test_unattended_frontend_e2e_gate.py
```

If the client disconnects, check the existing campaign before starting another.
To verify a completed wave without submitting anything, set `WAVE_DIR` to its
original absolute directory on the PC and run

```bash
python -m deploy.lab_agent.verify_bluezone_wave --check-wave "$WAVE_DIR"
```

Retain the campaign, wave, job and request IDs, queue timings, both digests
and the paired stock and candidate measurements. Check Discord delivery
separately if configured. Keep credentials and private paths out of PR comments.

For a separate stock and seed qualification, the same module accepts
`--output-dir` with a new absolute directory. This uses both GPUs and
requires the certified stock and seed sources, executables, model and build
evidence consumed by `fresh_bluezone.inputs()`. Its private mailbox disables
external notifications. The seed run cannot prove that Factory agents built
and delivered a new candidate.

### Stage 1 policy and Bluezone GPU workers

Set `gate_policy` on the sealed `factory.activation-parity-prefix` contract
extension to `bit_exact` or `quality_non_inferiority`. To use a Factory
screening handoff, supply its complete `factory.lab-handoff-manifest/1` as
`handoff_manifest` and the selected delivery's exact slot-choice map as
`handoff_choices`. The Lab validates the manifest digest and uses the
selected delivery's policy. The release independently pins the actual
execution pack and settings.

An opted-in contract can declare a candidate arm by itself. Omit
`baseline_image_id` in that case. Exact parity then compares the same
candidate executable with the feature enabled and disabled. Point
`correctness.reference.arm` to the candidate arm for that internal test. When the
contract declares a baseline, the paired runner requires that stock arm
and its pinned identity. Comparative results require actual baseline
observations.

A precision or semantic change uses `quality_non_inferiority`. The Agent
checks activation, opt-out and successful generation, then can advance to
warmed screening. Output equality is unscored for that policy. The report
can include screening measurements with model quality pending. Promotion
requires the held-out evidence defined in issue #228.

### Short decode screen on Spark GB10

Use this check before reserving a benchmark slot for an exact-token llama.cpp
variant. Start with a format-2 paired `llama-server` contract, a pre-staged
stock image and a sealed candidate OCI release. Pin the pack SHA-256, stock
image ID, literal activation marker and `LLAMA_*` gate under
`factory.activation-parity-prefix`. Set `gate_policy` to `bit_exact` and
`correctness.equivalence` to `bit_exact_tokens`. Enable the gate only on
the candidate launch. Add this entry under the contract's `extensions`.

```json
{
  "factory.lab-control": {
    "decode_screen": {"version": "llama-greedy-v1", "time_budget_s": 90},
    "thresholds": {}
  }
}
```

Use two distinct request IDs in fresh then extended order. The second
prompt must preserve the first prompt's token prefix. Set temperature to
zero, pin each seed and request 16–32 tokens per prompt. Register
`candidate_activation`, `candidate_opt_out` and `greedy_token_parity` for
the candidate. A required `exact_prefix_reuse` check also runs. Unsupported
mandatory checks reject the plan. Use the mailbox command Agent on
`spark-gb10`. It runs stock, candidate and candidate with the gate disabled
as separate launches under a single command deadline.

An eligible delivery node uses the existing format-2 Lab Client operations
through `factory.lab_manager`. The following calls use the Python Manager
API for the same operations. Supply the stock and candidate image IDs from
the pinned fixture and the release's OCI configuration.

```python
subjects = {
    "baseline": {"kind": "stock", "identity": {"id": stock_image_id}},
    "candidate": {"kind": "container_image", "identity": {"id": candidate_image_id}},
}
draft = manager.draft_task(task_id, {"stock": "baseline", "variant": "candidate"},
                           subjects, purpose="fast_screening")
if draft["problems"]:
    raise ValueError(draft["problems"])
package = manager.compose(task_id, draft["lab_task"], node_id=node_id, release=release_digest)
request = manager.send(task_id, package["package_id"], idem_key)
# After the Agent reports, read the verified receipt.
receipt = manager.report(task_id, request["request_id"])
shortlisted = (receipt["state"] == "reported" and receipt["valid"]
               and receipt["report"]["verdict"] == "screening_pass")
```

Use your contract's arm IDs in place of `stock` and `variant`. Include the
candidate's `build_attempt_id` for a release sealed from a retained build.
LabControl callers use `PlanBuilder.for_decode_screen(contract)` with
`purpose="fast_screening"`, no historical baseline and a budget covering
the sealed command. The Manager verifies `activation-parity-prefix.json`
and each server log. The attachment includes the plan hash, token streams,
launch identities and elapsed nanoseconds. Stop or request diagnostics on
failure. Promotion needs an independent `acceptance_validation` request
with frozen thresholds and paired measurements.

### Three-stage Bluezone screening

Run one campaign per model pack. Stage matching Q4_K_M and Q8_0 Granite packs
from the pinned IBM revision on Bluezone with the Lab service account:

```bash
deploy/lab_agent/stage-granite-screening-models.sh "$HOME/models/granite-4.0-h-tiny"
```

The script verifies the full model digests and prints each pack manifest and
its digest. If the existing model directory contains a different revision,
choose a separate directory. Reuse the pack manifest for both stock and
candidate. Pass the exact pack and target when exporting the screening handoff.
Set `model_fully_resident=True` only after verifying residency for that pack and
target. The Scheduler and handoff then omit active `expert_offload` choices and
record `inapplicable_fully_resident`.

1. Prepare a v2 Stage 1 delivery for each single-slot choice in the sealed
   `factory.lab-handoff-manifest/1`. Embed the manifest and its exact choices
   in the Stage 1 extension. Use two 16–32-token probes with the required
   strict prefix relationship and leave the optional warmed prefix run off.
2. Use the target tokenizer to pin two disjoint performance panels. The panel
   JSON has keys `stage2a` and `stage2b`. Each value is an ordered list of
   objects with `prompt` (the exact text) and `tokens` (its rendered input
   count). Stage 2A uses three or four distinct prompts. Stage 2B uses one
   prompt at each of 512, 2,048 and 8,192 tokens. Keep the held-out text
   disjoint from the Stage 1 probes and Stage 2A. Use the same panels for
   every candidate in a pack. Identify the stock launch in `stock.json`
   with `id`, `args`, `env` and `executable_sha256`. The stocked executable
   must be available on each worker at `FACTORY_LAB_STOCK_BINARY`.
3. Generate the two performance packages for each Stage 1 package. Point
   `--runner` at the exact adapter version deployed on the workers so the
   packages pin the correct benchmark digest. Use the new adapter when
   preparing a new campaign after an upgrade. Retain old adapter bytes for
   existing request IDs as described under [compiled benchmark pins](#compiled-benchmark-pins).

   ```bash
   python -m jiuwenswarm.factory.lab_screening_wave stage1.json stock.json panels.json \
     --runner deploy/lab_agent/spark_command_adapter.py --out screening-packages
   ```

4. Submit the three v2 packages with the existing `/v1/packages/v2` API, upload
   their declared blobs and assemble them with `publish` disabled. For each
   candidate, set the same `target_id` on all three packages. Distribute
   candidates across the enrolled Bluezone GPUs. The Manager measures the
   screening interval from campaign start through Stage 2A, after preparation.
5. Submit the campaign to `POST /v1/screenings` with a Factory bearer token.
   The body contains `handoff_manifest` (the exact manifest object) and
   `deliveries` (one object per single-slot choice). Each delivery contains the
   manifest `choices` object and a `requests` object mapping `stage1`,
   `stage2a` and `stage2b` to the prepared v2 request IDs. Poll
   `GET /v1/screenings/<screening_id>` with the same token. Resubmitting the
   same plan returns the original campaign. The Manager resumes it on restart.
   If a target is removed, its current delivery keeps its request ID and
   reports `retry_error`. Re-enroll the same target ID with the original
   mailbox to resume that delivery. Other targets keep reconciling.

The Manager dispatches Stage 2A after the fast gate passes. Its warmed
stock and candidate arms run on the same physical GPU with three repeats
of 128 output tokens per prompt. The Manager prunes non-positive decode
effects and runs Stage 2B automatically for up to three non-dominated
candidates. Stage 2B uses five repeats of 256 output tokens and reports a
paired 95% confidence interval over prompt-level medians. The receipt tracks
stage report digests, elapsed screening time, and `screened_out` entries for
verified gate rejections, complete Stage 2A token parity failures, or
non-positive main effects. Each usable exclusion pins the sealed option,
source base, verified pack manifest, and target profile. Pass the receipt rows
and the independently selected next-wave pins to the Scheduler.

```python
plan_matrix_batch(
    slots,
    screened_out=receipt['screened_out'],
    screening_context=dict(base_commit=base_commit, pack_manifest_sha256=pack_sha256,
                           target_profile=target_profile),
)
```

Exclusions from older receipts without these pins remain visible in campaign
history and are ignored during option selection.
After a quality-policy delivery passes Stage 2B, the Manager runs the
[paired held-out quality gate](held-out-quality.md) using the profile pinned
at registration. The Stage 2B performance result remains available even if
quality fails or is inconclusive. Missing profiles block promotion.
A campaign with a failed or cancelled Lab request reports
`completed_with_errors` when the other requests finish.

For Bluezone, enroll a `bluezone-sm89` target against an existing worker
mailbox. Configure the worker with `FACTORY_LAB_EXECUTION_MODE=native_x86_64`,
`FACTORY_LAB_NATIVE_GPU_DEVICE` set to one physical GPU UUID, and
`FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH` set to the worker's absolute CUDA
library directory. Separate GPU workers need distinct mailboxes and
execution slots. For a compiled delivery, seal the
`llama-bluezone-native-runtime` recipe. It carries the verified amd64
executable and its companion libraries to the native CUDA 13.2 worker.
For pre-staged binaries, `FACTORY_LAB_NATIVE_BINARY` selects a
matching local candidate. A declared stock arm also needs
`FACTORY_LAB_STOCK_BINARY` with its pinned executable digest. The worker
verifies the GPU identity, observes the runtime version and checks that
llama-server offloaded layers before measuring the request.
If the Stage 1 worker's GPU or CUDA prerequisites are unavailable, the
delivery waits in `waiting_prep`. Fix the prerequisite and release the delivery
using the Lab Agent CLI.

### Asynchronous M2 mailbox

From the repository root on Bluezone, run
`python -m deploy.lab_agent.lab_loop_manager --config <sparks.json>` with the
existing gateway configuration and role-token files. The gateway publishes
`POST /v1/experiments` submissions to the same Spark mailboxes as Factory.
This endpoint requires a Factory bearer token (missing/invalid token: 401;
RSI token: 403), matching v2 package admission.
`wait: false` returns a persisted run ID immediately. Poll `GET /v1/runs/<run_id>`
for progress and results. Reuse the same `idem_key` and inputs when retrying.
With the Factory token, `GET /v1/queue` shows the published entries in each
Spark mailbox's receipt order. Use `?target_id=<target_id>` to inspect one
mailbox. The gateway identifies unavailable targets and displays their last
known pending deliveries with `stale: true`. A successful mailbox poll refreshes
that view. The operator's `lab-agent queue` command signals partial results on
standard error while keeping the pending list on standard output.
The gateway respects each sealed Lab profile. For automatic assignment across
idle workers, see [Shared GPU dispatch](#shared-gpu-dispatch).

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

### Shared GPU dispatch

To let one Manager schedule compatible native mailbox requests and compiled
v2 deliveries, add this top-level field to its existing `sparks.json` file.
Leaving it out keeps direct routing. Screening campaigns retain their fixed
worker for same-device comparisons.

```json
{
  "device_queue": {
    "enabled": true,
    "capacity": 128,
    "max_attempts": 3
  }
}
```

**Prepare the workers first.** Register one target and mailbox per GPU using
the [deployment instructions](#measurement-index-shared-vocabulary-and-n-spark-deployment).
Upgrade each mailbox, its long-running command Agent and the Factory Python
modules used by the native adapter together. Use
`bluezone-sm89` for Bluezone and `spark-gb10` for Spark. On Bluezone set
`FACTORY_LAB_NATIVE_GPU_DEVICE` to the full physical UUID from `nvidia-smi -L`
and configure the shared `FACTORY_GPU_LOCK_DIR`. The Spark worker requires
exactly one visible GPU. When a Spark has a provisioned lock directory it
also holds its GPU lock throughout command execution. Keep worker clocks
synchronized and make sure the service account can run `nvidia-smi`.

Use the Factory bearer token to check each worker's `GET /v1/health` for
a fresh `device` reading. Confirm the expected profile, UUID, UTC observation
time, available memory, busy flag and lease owner. Readings older than 20 seconds cannot
authorize assignment. The periodic command worker reports during execution
and after successful polling. A one-shot worker does not send heartbeats.

**Set eligibility when sealing the package.** A fixed Lab profile stays
binding. For a portable native workload without a profile pin, the following
`contract.document.extensions` fragment allows either class and requires
8 GiB of reported available memory.

```json
{
  "factory.lab-control": {
    "eligible_profiles": ["bluezone-sm89", "spark-gb10"],
    "min_free_vram_bytes": 8589934592
  }
}
```

If a profile is pinned, include it in any eligibility list. Adding another
profile cannot make a compiled binary portable. The Manager still checks the
team policy, target affinity, worker readiness and model requirements.

The memory floor uses `free_vram_bytes` when reported. On a verified NVIDIA
GB10 where the GPU tool returns N/A, the worker reports Linux
`MemAvailable` as `available_unified_bytes`. Cockpit labels this separately
as shared memory. This estimate can change with host load. The worker
rechecks memory before claiming and again before launching. Unknown memory
cannot satisfy a positive minimum.

**Submitting via the Factory dispatcher.** Keep the Factory dispatcher database
separate from the Manager's `dispatch-inbox/dispatch.sqlite`. Factory callers
can continue using `default_dispatcher` and polling `dispatch_next()`. Factory
chooses the highest-priority eligible job with FIFO ties. The Manager assigns
devices in admission order, subject to eligibility.

For a Spark job, the Factory backend checks the Factory-authenticated
`GET /v1/queue/<request_id>` response against the request ID and sealed package
digest. A verified sequence frees the local submission slot so later jobs can
reach other workers before the first report arrives. Factory still polls for
the report. Its `status()` lists the count under `manager_jobs` for the target.
Use the Manager or Cockpit to view physical leases. A direct mailbox without
admission receipts keeps the existing single-slot behavior. After an uncertain
send, reopen the same Factory database and continue polling with the original
Manager endpoint. Creating a new job would give it a new request identity.

For Bluezone, the local Factory runner and queued workers must see the same
provisioned UUID lock files. A queued worker waits if a local job owns the GPU
at launch. It passes the held lock to the native child, which checks it against
the provisioned file. Use the native command directly or a launcher that
preserves inherited file descriptors.

**Monitor dispatch.** On the Manager, use the Factory bearer token for
`GET /v1/queue`. Inspect `pending` for request IDs, state, attempts and the
reason for a wait. The Cockpit Lab panel separates shared pending work from
per-device queue depth and displays the owning request even if a worker goes
offline. The oldest eligible job gets the next compatible idle device. A
busy device can leave a job waiting while other devices run compatible jobs.
Queue capacity counts all nonterminal jobs, including blocked ones. On HTTP
429 (`queue_full`), respect `Retry-After` and retry with the same request ID
and unchanged payload once capacity frees up.

For `POST /v1/experiments`, specify `target_profile` as `bluezone-sm89` or
`spark-gb10` to use the queue. You can include `min_free_vram_bytes` in
the submission. Keep the same `idem_key` when retrying. Poll the run ID
until assignment. Experiments without a profile retain direct selection.

Compiled v2 intake and assembly can return `target_id: null`. Dispatch queues
the linked `agent_request_id` and can return `published: false` until the
Manager transfers the verified release and publishes to the selected worker.
Use that Agent ID in queue operations and the original delivery ID for v2
collection.

**Recover safely.** Waiting for an idle worker consumes no attempts. Each
reservation and publication retry counts toward the configured budget.
Reassignment retries wait one second, then double the delay up to 60 seconds.
If the job becomes `blocked`, correct the cause and send `POST /v1/queue/<request_id>/resume` with the Factory
token and an empty JSON object. This keeps the job's position and excludes
receivers that have already closed it before acceptance. If a publication
stays unconfirmed and reaches `publication_retry_exhausted`, the same
endpoint authorizes another attempt on the original receiver while retaining
its lease. Explicit operator holds wait for release on that receiver.

A lost publication or closure response keeps both target and UUID reserved.
Restore the original mailbox so the Manager can reconcile it. Only a receiver
that atomically closed an unclaimed request can authorize reassignment after
publication. Never clear leases or resubmit under a fresh ID to work around
an outage. Preserve `factory_home/dispatch-inbox/`, including `dispatch.sqlite`,
staged files and blobs, on local persistent storage. Allow disk space for
staged releases. Drain the queue before disabling it or replacing a mailbox.

### Compiled-engine deliveries

For **factory.lab-package/2**, upload the sealed Builder archive, receipt, and model pack manifest through the existing v2 intake. The Manager uses Docker Buildx to assemble the binaries on the recipe’s digest-pinned runtime base. It can export directly to OCI or use the OCI layout included in a modern Docker image archive. The Manager host needs access to the pinned base.

Assembly retains the image and release digests. Before fresh dispatch, the Manager verifies that the target has the exact release blobs. A complete target-side model pack stays in place. The Agent admits that release and returns its report through the linked runtime request.

For an object-form contract, pin the canonical JSON SHA-256 or register the exact source snapshot on the Manager so its file SHA-256 can be verified. A sender that carries the exact UTF-8 snapshot can continue to pin its file bytes. A pack manifest may list tokenizers and sidecars alongside the model shards. The Manager and Agent verify their roles and byte identities from the same manifest.

#### Compiled benchmark pins

Each compiled Spark test runs independently. The `llama-server` benchmark pin is the SHA-256 of the deployed `spark_command_adapter.py`, and a workload pin identifies the exact UTF-8 input used by a request in the sealed contract. Spark runs the declared repeats and records samples for each request. Unavailable benchmark pins, inputs, and profilers produce a `not_run` reason for that test.

Before replacing the worker adapter, inventory the pins in queued and prepared
compiled deliveries, including unfinished screening and Tier 3 work. Let
in-flight work finish on the running worker. For any remaining package with a
single historical `llama-server` pin, retain the exact trusted adapter source
under that digest in a worker-owned directory. For instance, on the worker
before upgrade, set `adapter` to the adapter currently used to serve that pin.

```bash
retained="$HOME/.local/share/lab-loop/benchmark-adapters"
install -d -m 0700 "$retained"
digest=$(sha256sum < "$adapter")
digest=${digest%% *}
install -m 0600 "$adapter" "$retained/$digest.py"
sha256sum "$retained/$digest.py"
```

Check the printed digest against the outstanding package pins. The worker
operator can also recover the exact bytes from the trusted build revision.
Set `FACTORY_LAB_BENCHMARK_ADAPTERS` to the absolute directory in the worker's
`worker.env`. Provisioning uses `spark_benchmark_router.py` for both preflight
and execution. For a manually configured command Agent, substitute that file
in both command templates. The router checks the installed copy's digest
before starting it, and the selected adapter enforces the sealed per-test
digest. A package carrying several different benchmark version pins keeps the
current adapter's per-test behavior. Drain such work with its existing worker
before upgrade if it depends on the old adapter. Retain each file until there
are no outstanding packages or campaigns pinned to it.

### Measurement index, shared vocabulary, and N-Spark deployment

The gateway (`lab_loop_manager.py`) maintains a rebuildable SQLite measurement
index (`measurement-index.sqlite` by default, or `measurement_index_db` in
`sparks.json`) over the immutable Factory SHA-256 artifact store:

- `GET /v1/dictionary` returns the shared metric vocabulary and timing/accounting
  boundaries (`decode_rate`, `prefill_rate`, `ttft`, `server_prompt_eval_time`,
  `whole_request_latency`, `peak_memory`, etc.).
- `GET /v1/experiments` returns active (non-terminal) experiments and the
  catalog of optional diagnostic tests (all off by default: `repeat_variance`,
  `long_context_probe`, `prefill_sweep`, `nsys_profile`); when authenticated
  with a Factory bearer token, it also returns refreshed `active_deliveries`
  (preserving `/v1/queue` offline `stale: true` fallback and
  `unavailable_targets`). `GET /v1/diagnostics` returns the optional diagnostic
  catalog directly. Factory can submit a standalone diagnostic requested by RSI
  via `POST /v1/experiments` with a Factory bearer token, `diagnostic_tests`
  (and optional `diagnostic_params`) without modifying Factory's standard
  contracts. This also satisfies PR #124's authenticated admission requirement.
- `GET /v1/measurements` queries cross-run measurements by `metric`,
  `measurement_status` (`measured`/`simulated`/`missing`), `timing_source`,
  `boundary`, `aggregation`, `hardware` (or alias `physical_device_id`),
  `target_id`, `model`, `memory_pool`, `release_digest`, `task_id`, `run_id`,
  and `limit`, returning each row's `report_sha256` and `report_pointer`.
  The indexed `hardware` column uses the stable physical-device ID from the
  report attachment (e.g., `gn100-730a/spark-gb10`), while the Lab routing name
  (e.g., `tpc-spark-001`) stays in `target_id`.
- `POST /v1/measurements/rebuild` deterministically rebuilds the SQLite index from
  the Factory store (`factory_home`).

In `spark_command_adapter.py`:
- A versioned JSON attachment `measurement-record.json`
  (`factory.lab-measurement-record/1`) is emitted per run with run-level context
  (`model`, `hardware`, `physical_device_id`, `environment`, `protocol`,
  `baseline`, `outcome`) and per-measurement `timing_source`, `boundary`,
  `aggregation`, `sample_count`, `measurement_status`, and `report_pointer`.
- Simulated failures emit `measurement_status: "simulated"` with `value: null`
  (no `0` / `9999` placeholder numbers) and place the measure test in `not_run`.
- Native model setup failures record `requested_model`, leave the observed
  model unset, and distinguish skipped checks from executed smoke failures.
- When `stream: true` is present in the contract (`factory.lab-loop`,
  `workload.requests[*].params`, or `workload.params`), the runner sends a true
  SSE streaming request and timestamps request start, the first nonempty
  streamed token, and response completion, publishing client TTFT
  (`timing_source: client_stream_first_token`), total request duration
  (`timing_source: client_request_wall_clock`), and server prompt-evaluation
  time (`timing_source: server_timings.prompt_ms`) as distinct measurements in
  both `measurement-record.json` and the SQLite index.
- Execution is scoped to the request IDs selected by `lab_task.tests`; all
  workload requests are used only when the tests do not select request IDs.
  Prompt precedence is `prompts_by_request`, then the `factory.lab-loop`
  override, then request parameters, then defaults. Missing streamed content
  leaves client TTFT unavailable, including in the human-readable summary.
- Optional standalone diagnostic tests (`repeat_variance`, `long_context_probe`,
  `prefill_sweep`, `nsys_profile`) emit structured evidence in
  `diagnostics.json` (`factory.lab-diagnostics/1`) and index their summary
  metrics under `workload=diagnostic:<id>`.
- A failed optional profiler setup, launch, or cleanup preserves the completed
  baseline report. Nsight captures use a unique prefix per invocation and
  require a nonempty capture plus a successful or expected shutdown exit;
  an earlier capture cannot make a failed invocation appear successful.
- `peak_memory` is measured from the container's cgroup v2 (`memory.peak`,
  fallback `memory.current` / `docker stats`) and emitted with accounting boundary
  `container_cgroup_memory_peak` and `memory_pool: null` so queries filtering
  `memory_pool=gpu` never conflate container cgroup memory.

Before publishing a change to this path, run the focused regression suites and
the real-engine acceptance test on Linux with existing engine/model assets:

```bash
FACTORY_LAB_E2E_LLAMA_SERVER=/path/to/llama-server \
FACTORY_LAB_E2E_MODEL=/path/to/small-model.gguf \
python -m pytest -q -s -o addopts= --noconftest \
  tests/factory/test_lab_rsi_live_e2e.py
```

The opt-in test runs CPU inference through the HTTP gateway, HTTP mailbox,
unchanged command Agent, report store, and SQLite index. It checks a one-prompt
12-token streaming run, bounded standalone diagnostics, physical-device
queries, and persistence after Manager restart and index rebuild. It records
asset hashes and `live-e2e-result.json` in the test directory. If Nsight is
absent, the result explicitly records `unavailable`; this does not qualify GPU
profiling or Spark/OCI deployment. Without the two asset variables this test
is skipped, so an ordinary unit-test pass alone is not real-engine acceptance.

When testing an integration tree that also contains PR #124, add
`FACTORY_LAB_E2E_DISCORD=1`. The same real-engine test then verifies background
notifications for both reports, their request IDs, stored report hashes,
metrics and Markdown attachments, plus deduplication after Manager restart,
recollection and CLI delivery. It uses an ephemeral local webhook fixture and
sends no messages to Discord. This flag requires PR #124's notification code
and test fixture; PR #120's normal acceptance has no dependency on that PR.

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

For separate Bluezone GPU workers under one account, use a distinct target ID,
instance name and explicit unused mailbox port for each worker. Provisioning
uses `ss` to verify the systemd mailbox process owns the port and checks its
authenticated health response before reporting readiness. Stop both units
while idle before changing the service definitions, including the mailbox
address, port or target ID. For example:

```bash
FACTORY_LAB_INSTANCE=bluezone-gpu0 FACTORY_LAB_PROFILE=bluezone-sm89 \
  deploy/lab_agent/deploy-spark-node.sh bluezone-gpu0 127.0.0.1 15176 "$PWD"
FACTORY_LAB_INSTANCE=bluezone-gpu1 FACTORY_LAB_PROFILE=bluezone-sm89 \
  deploy/lab_agent/deploy-spark-node.sh bluezone-gpu1 127.0.0.1 15177 "$PWD"
```

Each pair of `lab-loop-mailbox@INSTANCE.service` and
`lab-loop-agent@INSTANCE.service` units has its own state under
`~/.local/state/lab-loop/instances/INSTANCE/`. Set the GPU and CUDA worker
settings above in `~/.config/lab-loop/instances/INSTANCE/worker.env` before
enrolling that worker. The worker's physical GPU UUID applies to Stage 1 and
ordinary native CUDA deliveries. Set `FACTORY_GPU_LOCK_DIR` to the shared
lock directory used by the Bluezone Cockpit executor and every Bluezone Lab
worker. Provision a regular `<GPU-uuid>.lock` file for each physical GPU and
give all worker service accounts read access to the files and search access
to the directory. Keep the directory and files stable while workers are active.
Legacy Bluezone workers also need access to the lock for each visible GPU.
Live IFBench and SOL workloads on Bluezone require a lease-aware launcher;
the standard worker accepts report-only IFBench bundles on this path.

In `sparks.json`, add a `targets` entry
for each worker with its `target_id`, `team_id`, `profile: bluezone-sm89`,
`enabled: true`, `mailbox_url` and absolute `factory_token_file`,
`lab_token_file` and `rsi_token_file` paths from that instance's config
directory. Choose a mailbox address reachable from the Manager. Named workers
use their own HTTP mailbox by default and can also use their own `mailbox/`
state directory via `FACTORY_LAB_WORKER_MAILBOX`.

For each verified staged pack, set `capabilities.models.<model-id>` on the
target or advertise it in `/v1/health`. A live model inventory replaces the
configured inventory. Include `ready`, `readable`, and `pack_manifest_sha256`
using the lowercase SHA-256 of the exact manifest file. A shard checksum or
the member-list hash from the verification receipt identifies different bytes.
Keep the inventory in sync when replacing or removing local weights.

The Manager checks the requested profile and team policy before preferring
an available worker with that pack. With direct routing, a missing
or unreadable required pack returns HTTP 412 with `model_not_staged` or `model_not_ready`.
Direct v2 deliveries can upload weights after selecting a worker. Shared GPU
dispatch stages the weights on the Manager first. Both paths check the release
blobs and the chosen worker again before publication.

Named workers under the same Linux account share that account's filesystem
permissions. Use this setup for trusted engine deliveries. For workloads that
require credential or state isolation, run workers under separate service
accounts or sandbox their candidate processes.

- `backup NEW_PATH` produces a consistent online **journal** backup. Back up the cache index and objects, sealed spool, operator grant state and receiver separately under a consistent quiesced snapshot. Test restore in an isolated directory. Unknown or corrupt schemas fail closed.
- `evict DIGEST` operates on explicitly selected, unpinned cached assets. `retire ATTEMPT` is operator-triggered for an acknowledged result. An unacknowledged result remains retained even when disk space blocks new work. `record-loss ATTEMPT --operator NAME --reason RECORD` records an exceptional audited loss and requires independent notification to the Manager; it does not manufacture a receipt.
- On incomplete ownership, ambiguous create/start or readiness failure, inspect the attempt, exact Docker IDs and labels, scratch identity, SSD, independent GPU/port health, receipts, and cache pins. With the service stopped, `reconcile --generation N --reason RECORD` verifies live absence and records the operator's resolution of outstanding rows for the sealed owner. A remaining object, an unsealed owner, or a mismatched generation blocks release. The historical report keeps its original readiness verdict. [Manager handoff after recovery](factory.md#persistence-and-operator-recovery)
- Timestamps on journal/outbox and transfer records include UTC and process-host monotonic clocks. Compare monotonic timestamps within one boot. Measurement windows refer to each adapter's phase. The reported event includes wall time from admission through sealing and any overrun of the requested total. Storage flushes and safety cleanup can outlast a deadline. The Agent preserves the evidence and records the overrun. The unprofiled speed run precedes a separate profiler engine launch when requested. A diagnostic latency or whole-request latency is a different measurement from benchmark TTFT.
- Keep Linux Agent RSS, same-tick container RSS, cgroup memory, file cache, host MemAvailable, CUDA allocation and device-wide utilization distinct. A sample sum of RSS can include shared pages twice. Missing counters carry null values or reasons. The Linux GB10 host has unified memory. A GPU selector, ordinary container memory limit, or free-memory floor does not establish an exclusive CUDA memory quota.
- The offline memory test uses a separate actual supervisor PID, matching 10 ms sampling cadence idle/active, a real worker and an 8 MiB synthetic disk producer. It excludes workloads in containers and cache. It is a fixture overhead baseline. To qualify production overhead, repeat matched input/engine/temperature/cadence runs and compare the same phase, raw samples and independent scopes. Qualification of a profiler slowdown needs the same generated work in both runs.

### Discord webhook notifications for Lab reports

`lab_loop_manager.py` and `jiuwenswarm/factory/lab_collect.py` can automatically
post a Discord Embed card (plus an optional rendered Markdown report attachment)
whenever a `factory.lab-report/1` report is collected, including the v2 delivery
`/v1/packages/v2/{request_id}/collect` endpoint. Collection records notification
intent without making webhook calls. A separate worker sends the validated stored
report; the collection response includes a `pending` notification receipt, and
`GET /v1/runs/<run_id>` shows its current delivery status for legacy experiments.

Each notification and its Markdown report include **Test target** (model,
engine and hardware) and **Benchmarks / Test cases** (workloads, bounded settings
and recorded outcomes). These views use the sealed package and retained evidence,
distinguish requested settings from runner observations, and show unknowns
explicitly for older or incomplete reports. The new context omits raw prompts,
local paths, environment values and source code. SOL entries describe the
submitted standalone kernel and its selected workloads separately from inference.

Keep the Discord webhook URL outside Git (mode `0600` file or environment
variable):

```json
{
  "discord": {
    "enabled": true,
    "webhook_url_file": "/etc/jiuwenswarm-lab/discord-webhook.url",
    "notify_on": "all",
    "attach_markdown": true,
    "timeout_s": 10.0,
    "username": "JiuwenSwarm Lab"
  }
}
```

- `notify_on`: `"all"` (default, posts every collected report with color-coded
  PASS/FAIL/INVALID status) or `"approved"` (posts only when `valid == true` and
  `verdict == "pass"`).
- Environment fallback: `FACTORY_LAB_DISCORD_WEBHOOK_URL` or
  `FACTORY_LAB_DISCORD_WEBHOOK_FILE` (and `FACTORY_LAB_DISCORD_NOTIFY_ON`).
- Missing/unreadable webhook files or invalid optional settings disable notifications
  and log a diagnostic without echoing configuration values. Lab startup and report
  collection continue; `/v1/health` includes the notification configuration status.
- An authorized `lab_discord_intent` observation in the Factory report Store persists
  the destination/policy fingerprint **before** report ingestion. No webhook secret
  is stored in it. Workers reconcile these intents into
  `<factory_home>/discord-notification-outbox.sqlite`, including after registration
  encounters a temporary database lock. Each worker drains only its own destination,
  filter and attachment settings. The Manager and continuous collector run independent
  workers, so slow webhooks do not hold up collection. Workers recover saved reports
  and unfinished leases after restart. The collector's `--once` mode collects all
  homes first, then performs one delivery pass; remaining work stays in the outbox.
- Legacy experiment notifications require a trusted admission marker recorded by
  the Manager. Existing records without that marker are not automatically promoted
  to trusted notifications. The standalone collector checks the same persisted
  admission. Generated legacy gateway requests with no admission record remain
  ineligible; ordinary Factory-published requests retain their local authority.
  Unbound queue rows from versions before destination binding are retained but not
  automatically sent. Use the explicit CLI below with the intended destination to
  recover one; changing a worker's configuration never retargets an existing intent.
- Idempotency & fault isolation: sent receipts are persisted in
  `<factory_home>/discord-notifications.json` keyed by
  `(destination_fingerprint, task_id, agent_request_id, report_sha256)`, using the stored **envelope** digest
  from the artifact metadata in every entrypoint. Manager, collector, and operator CLI
  share this ledger and serialize concurrent sends. Rendering, ledger, and delivery
  errors return redacted failure receipts without invalidating the collected report.
  A crash after Discord accepts a message but before its receipt is saved may still
  cause a duplicate on retry; successful saved receipts survive restarts.
- Failed background sends remain pending and retry with backoff from 2 seconds up
  to 5 minutes, with bounded network attempts. To retry a stored report explicitly,
  use `python3 -m jiuwenswarm.factory.lab_discord --home FACTORY_HOME
  --task-id TASK --request-id AGENT_REQUEST --webhook-file PRIVATE_FILE`. Use
  `--force` only for an intentional resend of a previously successful notification.
- One-shot connectivity check:
  `python3 -m jiuwenswarm.factory.lab_discord --webhook-file /etc/jiuwenswarm-lab/discord-webhook.url --test-message "Lab webhook connected"`
