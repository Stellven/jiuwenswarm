# Read a Factory run

Use the run ID from the M2 Factory UI and the Factory home that owns it. From the `software-factory-rsi` package directory, run the following command with Python 3.9 or later.

```sh
python3 -I -B integrations/m2/trace.py --home /srv/factory --run-id "$RUN_ID" --verify-files
```

The command prints one JSON trace. For a relocated copy of a Factory home, pass its original absolute path verbatim with `--origin-home`. M2 derives its 24-character run ID from the home path and task ID. A live home or a snapshot must include the SQLite database, any active WAL, and the referenced artifact files. The adapter copies the index and WAL into a temporary directory and checks that they stayed stable during the copy. It opens only the copy with SQLite. An active controller's status comes from its separate session state file at lookup time.

| Trace field | How to use it |
| --- | --- |
| `releases` | All sealed release documents for this factory task, including unsent releases. The release digest identifies the canonical document. The artifact SHA-256 identifies the stored bytes, including the trailing newline. |
| `requests[]` | Each dispatch has its own request ID, package, contract, subjects by arm and requested release. `admitted_release_digest` comes from a valid report's matching receipt. Admission applies to the request. Consult the arm identity and report outcome when interpreting a measurement. |
| `report` | Follow a result's JSON pointer into the verified report artifact. Results retain their metric, unit, arm, workload request and samples when supplied. Checks, skipped tests and reasons stay with the report. A report without a recorded trial ID can still cite measurements. |
| `report.trials` and `native_trials` | Queue report files carry lab attempt IDs. When the Factory also holds the same attempt under the matching request/test/arm submission key, `native_attempt_id` links to its native observation and files. Other native attempts stay scoped to their factory task. |
| `report.files` and native `evidence` | Each local file has its artifact ID, store-relative location, size, SHA-256 and verification status. Structured records are always hashed. Other files receive a size check by default or a streaming digest check with `--verify-files`. |
| `cc_requests`, `cc_factory_jobs`, `qualification_receipts`, and `checker_findings` | Follow requests, waits, qualification, terminal outcomes, and retained checker evidence for this task. A bounded fixture qualification does not certify an engine workload. |
| `planner_capsule_advice` and `cc_dispatch_bindings` | Follow a capsule offer to the replanner and any frozen scheduler dispatch that uses the same checked registration. The offer is advisory and separate from actual dispatch. |
| `cc_release_quarantines` | A reproduced native defect excluded the previous release from future task-local selections. Its fixture call and historical dispatch remain traceable. |

An unknown run ID, a broken link or a failed integrity check makes the lookup fail. A request with no ingested report has status `no_ingested_report`. An invalid report exposes the rejection and its original artifact. Legacy packages can have a null release digest. Empty lists preserve the distinction between an absent record and a recorded zero measurement.

## Use from RSI

```js
import { createM2ObservationAdapter } from './integrations/m2/index.js';

const adapter = createM2ObservationAdapter({
  factoryHome, developmentRunIds: [runId], verifyFiles: true,
});
const trace = await adapter.readTrace(runId);
const runs = await adapter.readRuns({ finished_only: true, visibility: 'development' });
```

The host supplies the development run IDs and can set `python` to a specific interpreter. `readRuns` checks the Factory outcome and returns one record per finished factory run. It exposes the evidence trace and an explicit gap for metric/baseline/environment mapping. Running the adapter alone confers no readiness or promotion authority.

Pass the run ID, request ID and a result's `report_pointer` to [`adapter.lookupMeasurement`](../diagnosis/README.md) for prior findings about the measured metric.

## Join records owned by the Lab

Pass an optional asynchronous `lookupLabTrials(key)` function to the JavaScript adapter. It can read the Lab's existing endpoint, report export, or SQLite index. RSI calls it once per traced request with a sealed release. Return an empty array for a successful lookup with no trials. Throw on a lookup failure.

```js
// key contains factory_run_id, request_id and release_digest.
// Each row comes from the Lab record and carries its independently recorded keys.
return [{
  factory_run_id, request_id, release_digest,
  lab_id, trial_id, outcome,
  evidence: [{ location, sha256 }]
}];
```

The adapter checks all three keys on each returned row and rejects duplicate trial identities within a request. `requests[].lab_trials` holds the results, including partial and failed trials. Each external evidence reference is marked `lab_reported`. The Lab resolves the location and owns access to its bytes. The bridge works with separate Lab and Factory stores and makes no assumptions about Lab table names. The Python CLI reads the Factory side only.

## Continuous observation

To follow a scheduler root or one Factory home from this package, run:

```sh
node rsi/cli/index.js observe --home "$SCHEDULER_ROOT" --workspace "$RSI_STATE"
node rsi/cli/index.js status --workspace "$RSI_STATE"   # in another shell
```

Use a dedicated writable state directory outside the source tree. The observer initializes it on first start. The default poll interval is 15 seconds. `--poll-ms` overrides the interval, and `--once` runs one bounded poll. A relocated source can supply `--origin-home` for the original root. The [Compose service](../../../../deploy/factory/README.md#continuous-rsi-observer-on-the-factory-pc) mounts the volume at its producer path.

Status distinguishes a discovered run from the run of the last processed report. `last_error` retains the most recent failure and its timestamp, including after recovery. `pending_reports` counts individual reports awaiting retry. An unreadable home can set `last_error` before the observer knows which reports it contains.

Each receipt identifies its Factory home, run, request, report artifact and digest. It records the total number of results and attachment references, with up to 64 pointers and 64 attachment references for inspection. Use the source report for the complete contents and Lab identity. An ingested report that the Factory rejected retains the status `invalid`. Observing a report does not grant it development visibility or qualification authority.

To use the receipts for opportunity assessment, supply the reviewed development scope and [client TTFT mapping](ttft.md) to the [host assessment command](../../README.md#assess-m2-development-runs).

## Verify

Run `node --test integrations/m2/adapter.test.mjs` for the RSI workflow and Lab lookup contract. Set `RSI_TEST_PYTHON` to select an interpreter. On Linux in an M2 checkout with its Factory dependencies, run `python3 -B integrations/m2/test_trace.py` for the producer compatibility tests. Both suites use temporary records.
