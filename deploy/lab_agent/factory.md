# Factory mailbox and Spark Agent

Muk's Lab Manager and the Spark Agent share one durable mailbox thread for each factory request. Both use the M2 checkout's `LabManager`, `LabAgent.admit` and HTTP mailbox. The operator binds a single approved request to one physical Spark. The Spark supervisor owns the job, hardware lock, evidence and recovery.

The current v0.4 browser test is described below. The [original mailbox walkthrough](README.md#watch-one-fresh-mailbox-run-in-a-browser) exercises the older, single synthetic model request.

## Test the lab-manager-v04 branch with the Spark Agent

Run this from the checkout containing both `jiuwenswarm/factory/lab_control` and `jiuwenswarm/lab_agent`. It uses the Manager in that checkout. The older Muk assembly script below serves the earlier mailbox compatibility tests.

To run it in a browser, activate a Python 3.12 environment containing PyYAML and jsonschema, then start the viewer from the repository root.

```bash
FACTORY_EXTENSIONS= python -B \
  -m deploy.lab_agent.serve_mailbox_demo --control --port 5175
```

In the VS Code Remote window, forward `5175` in the **Ports** tab and open its **Forwarded Address**. Click **Run end-to-end test** (or **Run again**). Expand **Manager recorded receipt** to inspect the hashes of the files stored by the Manager and **Manager verified cleanup** for the returned target state. Reloading the page shows progress from the current viewer process. Each click creates a new private directory under the run evidence path printed by the server. The server binds to loopback. The browser receives selected evidence fields, and the credential files stay in the private run directory.

For the same test in a terminal:

```bash
cd "$(git rev-parse --show-toplevel)"
demo="$(mktemp -d)/lab-control"
FACTORY_EXTENSIONS= python -B \
  -m deploy.lab_agent.control_roundtrip --fixture "$demo"
cat "$demo/summary.json"
```

The demo creates a private Git repository containing the registered probe program. `LabControl.code_ready` freezes its commit and seals the source and release. The source bundle carries a stock recipe identifier required by this Manager; the Agent runs the verified probe using a pinned prebuilt image identity. No image or engine build is part of the test. `LabControl.submit(..., spark_plan=...)` pins the trusted native Agent plan. `dispatch_next()` leases a target and sends the sealed request through the authenticated HTTP mailbox. The host authorizes the exact dispatched package before starting the Spark service.

The Agent runs one CPU infrastructure case per request. Only the Docker CLI is simulated. The Manager receives native evidence and the named v0.4 control evidence, records feedback in SQLite and requests teardown. The Agent answers using the recorded cleanup for that attempt. The Manager releases its lease after a matching answer. The separate custody receipt acknowledges storage of the report and evidence.

The first run has no prior measurement, so its control verdict is `inconclusive`. The demo saves those measured bytes as a historical baseline and dispatches the same probe again. A `screening_pass` compares the output byte count on the two runs. `exchange/control-result-1.json` and `exchange/control-result-2.json` retain the run IDs, evidence locations, feedback, custody and final target state. This exercises one unprofiled, single-candidate screening plan. Production two-host routing, a live Docker daemon, model benchmarks and paired performance acceptance each require separate verification.

### Qualify the same v0.4 requests with real Docker

After the operator approves the two CPU probes, reserve a reconciled, idle Spark and run this from the checkout as the authorized Docker service account. Set `SPARK_AGENT_CPU_TEST_IMAGE` to the approved, already installed Linux/ARM64 Python image digest or local image ID. Set `SPARK_AGENT_HOST_LOCK` to the exact `paths.lock` used by the physical Spark supervisor. The example storage parent must be private, writable and visible to Docker. An existing supervisor holding the shared lock blocks qualification. A surviving container owned by a previous qualification also blocks it.

```bash
: "${SPARK_AGENT_CPU_TEST_IMAGE:?set the approved immutable local image pin}"
: "${SPARK_AGENT_HOST_LOCK:?set the physical Spark supervisor lock path}"
probe_dir="/var/lib/jiuwenswarm-lab/v04-probe-$(date -u +%Y%m%dT%H%M%SZ)"
FACTORY_EXTENSIONS= python3 -B -m deploy.lab_agent.control_roundtrip \
  --real-docker "$probe_dir" --image "$SPARK_AGENT_CPU_TEST_IMAGE" --host-lock "$SPARK_AGENT_HOST_LOCK"
```

Use the Python environment with the Manager dependencies. The command checks daemon access and image metadata before provisioning, performs two fixed CPU requests with no GPU or image pull, rehashes the Manager's attachments and writes `summary.json` only after both attempts succeed. Look for `docker_boundary` equal to `local Docker daemon`, the two verdicts and both target states `ready`. Each request has one container with a one-CPU limit, 64 MiB of RAM and a 60-second execution budget. This command exercises loopback HTTP. The production server-to-Spark route needs its own request and receipt.

## Try the handoff on loopback

From the `jiuwenswarm` repository root, use Linux and a Python 3.12 environment with PyYAML and jsonschema. The test creates a private temporary factory store, mailbox and Spark journal. It uses a synthetic prediction and local image-inspection fixture.

```bash
FACTORY_EXTENSIONS= python -B -m unittest discover -s tests/unit_tests/lab_agent -p test_muk_integration.py
```

This uses the current checkout. It covers both model verdicts, an incorrect execution grant, cancellation, restart, lost responses, corrupted result claims and the supervisor CLI.

For compatibility with the older Muk Manager, run `PYTHON=python deploy/lab_agent/test_muk_integration.sh` from the same environment. Its packaging helper assembles the current Agent with the factory sources and schemas at `b05166d03d80e81a90c6c536c38452fec88bd74f` on `m2-muk-2`. If the clone lacks that object, fetch it with `git fetch https://github.com/Stellven/jiuwenswarm.git m2-muk-2`.

## What each side sends

M2 includes a `run_record` descriptor in the sealed release. It identifies the
factory's `run-record.json` provenance file by size and SHA-256. The Agent
counts that file in the release transfer budget and verifies the received bytes
through the existing admission path. Releases from the older pinned Muk
Manager can omit this descriptor.

1. Muk's Manager composes the task and sealed release, uploads missing blobs and posts a factory request. A blob is file content addressed by its SHA-256 digest. The task's `extensions["spark.agent-v1"]` declares the Spark attempt, policy, grant, target, one engine arm, cases, features and budgets. The factory retains its own copy of the approved native request for result verification.
2. The Spark process polls the mailbox using the lab role. Its operator supplies the original contract bytes and the same idempotency key that the Manager used in `send`. Together they bind the remote message to a specific approved request. The Agent checks the native grant, sealed launch and staged assets, uses Muk's verified release admission and checks the grant again at native submission. The lab posts `accepted` and observed progress. Reconnecting uses the same attempt in the local journal. A pending factory cancellation before admission produces a `cancelled` response. A cancellation after native admission can still return a sealed report with the native outcome.
3. The native supervisor executes its pinned plan and seals the evidence. The mailbox adapter attaches the exact native `spark-report.json`, `spark-manifest.json` and the remaining files. Each `artifact-NNNN` attachment corresponds to that position in the native manifest, which preserves the original filename. The lab posts a single `factory.lab-report/1` with the original admission receipt and attachment identities. The native polling interval can skip intermediate stage transitions. The complete local event history remains available through the Spark control API.
4. `receive_spark_report` on the factory host calls Muk's Manager to ingest the report. It checks the committed files against the full native inventory, rechecks the scores from raw evidence, and records the receipt in the task store. Only then does it send a digest-bound acknowledgement (ACK). A legitimate failed check receives the same evidence custody guarantees as a pass. The Agent records the ACK and answers it. An explicit later operator action can retire the evidence.

Two compatibility details matter. At the pinned revision, `LabManager.send` emits a `release_digest` which the request body JSON schema omits. The adapter validates the other fields against that schema and checks the original digest against both the sealed package and the actual release document. The mailbox has no dedicated custody-ACK message type. This integration uses a standard, factory-authenticated `question` with text starting `spark-agent.ack/1 ` and a standard lab `answer`. Both peers must agree on that convention and allow questions on the task.

## Operating the adapter

Use the existing provisioning and preflight in [the Spark Agent deployment guide](README.md). Provision the designated Spark and confirm that its approved images and assets are already staged. This adapter accepts one explicit single-arm, single-pass workload against a locally present, digest-pinned ARM64 image. The sealed model, tokenizer, template, case inputs, arguments, mounts and budgets must match what the native worker will actually use. Source builds, shipped OCI layers, multiple arms, custom commands, unsatisfied resource limits and profiling relaunches require a different supported execution plan. The factory owns policy thresholds and cross-arm comparisons.

For a registry image pinned by its platform manifest, a release may also name a local OCI index or an explicit platform variant. The Agent inspects the selected platform on that exact local index and checks the child manifest digest and image configuration against the approved pin. An explicit variant must appear in the local image metadata. A separately pinned executable requires its own verifier.

For M2, install the same reviewed checkout on the Manager host and Spark. Run both commands below from their respective repository roots, with PyYAML and jsonschema available to each mailbox process. This keeps the release schema, blob inventory and evidence verifier in sync. The legacy `prepare_muk_runtime.sh` assembles older schemas that predate M2's `run_record`. Credentials belong to the service account in private files. Use the factory role on the Manager and the lab role on Spark. Use the team's HTTPS endpoint or an HTTP endpoint on loopback reached through an existing SSH tunnel.

On Spark, the operator's binding JSON has exactly these fields. Replace the example values with the dispatched request and local paths. `max_release_bytes` caps unique declared input bytes, including cached objects, before Muk fetches any. Budget space for the factory release cache, separately from the Spark asset cache and output spool.

```json
{
  "request_id": "labreq-0123456789abcdef01234567",
  "mailbox": "http://127.0.0.1:8790",
  "token_file": "/etc/jiuwenswarm-lab/factory-lab-role.key",
  "contract_file": "/etc/jiuwenswarm-lab/approved-contract.json",
  "idempotency_key": "replace-with-manager-dispatch-key",
  "state_dir": "/var/lib/jiuwenswarm-lab/mailbox",
  "max_release_bytes": 67108864
}
```

Start the configured supervisor with this command when the workload and grant are approved. One supervisor owns the physical host lock. Configure the existing service with this option when using systemd.

```bash
python3 -m jiuwenswarm.lab_agent --config "$OPERATOR_CONFIG" serve --mailbox-binding "$BINDING_FILE"
```

The supplied `spark-agent.service` starts the direct control API. For a mailbox-bound deployment, use the same approved binding in the unit's `ExecStart`. A systemd drop-in for the template paths looks like this once the operator provisions `/etc/jiuwenswarm-lab/binding.json` for the assigned request:

```ini
[Service]
ExecStart=
ExecStart=/opt/jiuwenswarm/.lab-venv/bin/python -m jiuwenswarm.lab_agent --config /etc/jiuwenswarm-lab/operator.json serve --mailbox-binding /etc/jiuwenswarm-lab/binding.json
```

On the factory host, once the thread reaches `reported`, receive using the original approved native request and the existing Muk store. This command prints the ACK and can be repeated after a disconnect.

```bash
python3 -m jiuwenswarm.lab_agent.muk_receiver \
  --home "$FACTORY_HOME" --task-id "$TASK_ID" --request-id "$REQUEST_ID" \
  --native-request-file "$APPROVED_REQUEST" --mailbox "$MAILBOX_URL" --token-file "$FACTORY_TOKEN_FILE"
```

For production, Muk's dispatcher needs to provide the agreed binding, call the receiver for a reported request, and associate the receipt with its task. Multiple Spark machines need individual identities and assignment or leasing at the Manager. This version handles one explicitly bound request per supervisor configuration. HTTP handles message delivery and resumable files. SSH can encrypt access to a private listener. The native loopback API and the development receiver remain available for direct operations and offline tests.

## Persistence and operator recovery

If Spark reports completion and the Manager cannot verify the evidence manifest, the Manager records invalid, inconclusive feedback and sends the run's teardown request. The physical target stays quarantined with its original reservation. The operator can inspect the Agent journal and the target's container and scratch inventory, then call `control.reconcile_cleanup(run_id, readiness_verified=True, reason=reason)` after verifying readiness. This releases the reservation. The report remains invalid and the Manager withholds its custody receipt. An interrupted download can be retried with `control.collect(run_id)` under the existing reservation.

If the report is valid but the Agent answers teardown with a mismatched proof, `complete_cleanup(run_id)` returns `CLEANUP_NOT_ACKNOWLEDGED` and a quarantined target. The Manager stores the answer reference in `<request_id>:teardown-rejection.json`. Use the same run-specific reconciliation after checking the target. Its previously verified measurements and custody receipt remain valid.

The provisioned Agent SQLite database uses WAL, synchronous FULL, foreign keys, a 5-second busy timeout and automatic checkpoint after 256 pages. Keep the database and its WAL on a private local SSD. Opening a version 1 or 2 journal upgrades it transactionally to version 3. The transfer ledger and the record of requests closed before admission survive restarts. Existing jobs and event sequence numbers are preserved. Unrecognized schema versions require operator recovery.

`Journal.backup(new_path)` takes a SQLite online backup that includes committed WAL pages. It syncs the complete staging file and atomically publishes a new filename in the destination directory. Existing filenames cannot be overwritten. If the process is killed during backup, an incomplete staging directory named `.journal-backup-*` can remain. Inspect such a directory only with the backup process stopped. The final published name identifies the completed snapshot. For a disaster-recovery capture, quiesce admissions and the worker and record the matching evidence, cache metadata, host configuration, image IDs, journal generation and Manager high-watermarks. Copying just the SQLite file from a running service can omit committed records.

The reader can call `GET /v1/jobs/{attempt_id}/transfers` to retrieve the local transfer ledger. The Agent stores one row per requested sealed artifact. Rows include connection and closure counts, bytes written to sockets (including retransmission), highest written end offset, first and most recent start times, most recent close times and outcome. Timestamps include host UTC and monotonic nanoseconds. Monotonic timestamps support duration calculations within the same boot. Out-of-order or overlapping requests can advance the highest offset without transferring an entire file. A stream interrupted by host death leaves an unmatched start and its most recent 8 MiB byte checkpoint. In-flight writes since that checkpoint can be undercounted. The top-level receipt digest and acknowledgement timestamps identify the distinct Manager custody event. A range request at or beyond EOF returns HTTP 416 and the actual size in `Content-Range`.

Startup refuses a missing or unsupported journal. After restoring an older backup or losing the local disk, keep the worker stopped. Reconcile every request/attempt, receipt, retained manifest and exact labeled runtime object against the Manager's durable inventory. Even an empty Docker runtime cannot establish that no later attempt completed. Provision a new database only when the Manager and operator have explicitly reconciled outstanding uncertainty.

For a cancellation or rejection before admission, keep the bound Agent running while the Manager calls `finish_failure` and `complete_cleanup`. The Agent records the closed request in its journal and checks target readiness before it answers that work never started. A later delivery of that request cannot start the workload.

If the Agent reports uncertain cleanup, the Manager quarantines the physical target and retains its run reservation. Stop the Spark service, inspect the exact resource identities, and resolve any leftover objects and scratch belonging to that attempt. Then run `python3 -m jiuwenswarm.lab_agent --config "$OPERATOR_CONFIG" reconcile --generation "$GENERATION" --reason "$REASON"` on Spark. This command holds the host lock, checks live inventory, readiness and evidence, and reconciles the sealed owner's resource rows only after verifying their absence. An unsealed owner or a mismatched generation blocks release. Once Spark returns `ready`, the trusted Manager host calls `control.reconcile_cleanup(run_id, readiness_verified=True, reason=reason)` for the same held run. The original failed report and receipt retain their original bytes.

An unrelated native attempt can make Spark busy when the Manager asks about a cancelled request. Let that attempt finish before stopping the service for inspection. If the native journal is already ready, the same offline command verifies the generation, live inventory, outstanding work and cache pins without changing journal state.

Explicit retention uses `Evidence.retire(journal, attempt_id)` only after the Agent durably stores an ACK for the same valid report. A full evidence spool holds new work. The offline `Journal.record_loss(attempt_id, operator=..., reason=...)` records a named emergency loss and the manifest digest for an unacknowledged sealed attempt. It creates an auditable event, retains remaining bytes, and never grants an ACK. The operator must report the loss to the Manager and arrange any destructive emergency storage action separately.

The checked-in factory schema copies under `tests/unit_tests/lab_agent/factory_reference/` are test oracles from `Stellven/jiuwenswarm`, commit `780acb251eb90577e3285450ea38dafa3f143c9d`, directory `jiuwenswarm/factory/schemas/`. The test constructs synthetic records and validates package, task, request message, report message and report body against those original constraints. It does not issue a real factory request.
