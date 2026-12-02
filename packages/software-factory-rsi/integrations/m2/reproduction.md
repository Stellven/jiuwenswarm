# Request a Lab reproduction

Run `rsi reproduce` in the trusted **Linux PC producer environment** with Node 24, Git, the M2 Factory Python package and its dependencies, access to the approved writable Factory run home, and a separate persistent RSI controller workspace. The Python subprocess uses isolated mode, so install the Factory dependencies in the selected interpreter. Configure the production Lab Manager using the existing `FACTORY_LAB_MANAGER_URL` and Factory-role credentials, for example `FACTORY_LAB_TOKEN_FILE`. The Spark runs the Lab mailbox and benchmark agent. The PR04 observer uses its existing read-only scheduler mount and private journal.

## Prepare the reproduction

1. Initialize a controller workspace, set a human budget permitting A1, and publish the Factory map with `refresh`. Start the PR04 observer and let it discover the finished development runs.
2. Use a [measurement mapping](ttft.md) and PR05 review covering the comparable source runs and baseline. The demo contract reports **decode_tokens_per_second** from server timing after the first token. Pin its `tokens/s` unit, higher-is-better direction, median aggregation and `server_decode_after_first_token` boundary. Record the warmup, output window and scoring protocol in the approved protocol reference. Other supported quantities include client TTFT, single-observation decode latency and sampled peak memory.
3. Select an independently allowlisted development run containing a Factory-sealed Lab package for the same parent execution, approved hardware, environment, arm and contract. Its tests must cover the requested metric, workload request, mandatory parent behavior and every numeric guard. Include that run ID in `development_run_ids`. RSI dispatches the benchmark through the existing Lab Manager. The Factory owns package creation and the run's terminal decision. The Lab admits the release and reports the measurements.
4. Add `lab_reproduction` to the review. Copy the three `source` fields from the reviewed primary measurement. Supply the destination's reviewed physical hardware and environment references even when they match the source. A different Spark requires its own baseline and environment. Leave the target's PR05 `reproduction` field absent when asking for a fresh test. Set `diagnosis_cost.spark_time_h` to the approved positive upper bound and reserve enough human budget for the diagnosis and follow-on session.

```json
{
  "lab_reproduction": {
    "source": {
      "run_id": "<observed source run ID>",
      "request_id": "<observed Lab request ID>",
      "report_pointer": "/body/results/0"
    },
    "scheduler_home": "sched-example",
    "task_id": "<reproduction Factory task>",
    "run_id": "<independent reproduction run ID>",
    "package_id": "<sealed labpkg-...>",
    "package_sha256": "<SHA-256 of stored Lab package artifact bytes>",
    "release_digest": "<sealed release document digest>",
    "hardware_ref": {"id": "<approved Spark identity>", "sha256": "<digest>"},
    "environment_ref": {"id": "<frozen environment>", "sha256": "<digest>"},
    "deadline": "<future UTC deadline within the budget>",
    "guards": [
      {"test_id": "timing", "metric": "client_ttft_ms", "unit": "ms", "aggregation": "median", "maximum": 200}
    ]
  }
}
```

Use a reviewed guard limit for the installation. Each optional guard selects a measured cell for the primary arm and workload request. `minimum` and `maximum` are inclusive. Use `"scheduler_home": "."` when the supplied `--home` is the Factory home itself. For a scheduler root select its immediate `sched-*` child. `--origin-home` identifies the original scheduler root when the producer namespace differs from the mounted path.

## Submit, stop and resume

Schedule reproduction work within the installation's approved Spark window. Before publishing, the producer checks the mailbox and defers while Factory work is outstanding. A benchmark already executing uses the Lab agent's normal scheduling and time limits. A declared package wall-clock limit must fit the reserved Spark time. The endpoint fingerprint and operation binding live in the RSI controller workspace. The Factory retains its native request and report records.

```sh
node rsi/cli/index.js reproduce --workspace "$RSI_STATE" \
  --home "$FACTORY_HOME" --observer-workspace "$RSI_OBSERVER_STATE" \
  --review "$REVIEW_JSON" --python "$FACTORY_PYTHON"
```

The worker polls through completion. Pass `--once` for a single submit or reconciliation step. After a restart, run the same command or resume with the journal key. The resume form reads its frozen plan from the journal. Keep the same mounted paths and producer environment.

```sh
node rsi/cli/index.js status --workspace "$RSI_STATE"
node rsi/cli/index.js reproduce --workspace "$RSI_STATE" --key "$KEY" --python "$FACTORY_PYTHON"
```

The `reproductions` status entries identify the request, current state, retained report digest when available, and final assessment. The controller journals the intent and reserves the diagnosis budget before sending. Recovery queries the original request, and an authoritative absence can permit delivery under the same key. An ambiguous or unavailable response retains the existing operation. A retry uses the original Factory task, package, Lab endpoint and key.

The controller waits for Factory ingestion, the finished reproduction run, and the PR04 receipt. It verifies the report digest, selects the unique returned primary cell, checks all numeric guards and mandatory behavior, and applies the five opportunity conditions. A failed numeric guard is recorded with its value, limit, and report pointer. `opened` identifies a retained opportunity; `no_attempt`, `needs_review`, and `invalid_report` include a reason. The independent measurement remains a Lab record and a Factory report, with references retained in the RSI journal.
