# Look up prior findings for a measured result

Start with a [Factory run trace](../m2/README.md). Choose a request with `report_status: "valid"`, copy the `report_pointer` from a result, and run this command from the `software-factory-rsi` directory.

```sh
npm run --silent diagnose:measurement -- --home "$FACTORY_HOME" --run-id "$RUN_ID" \
  --request-id "$REQUEST_ID" --result /body/results/0
```

This runs offline using Node 24 and Python 3.9+ with SQLite FTS5. Use `--python` to select an interpreter and `--origin-home` for a relocated Factory snapshot. The adapter resolves the report from the run on each lookup, verifies its bytes and reads the selected cell. A pending or invalid report, an unknown request, or an absent pointer fails the lookup.

The JSON output has three parts.

| Field | Contents |
| --- | --- |
| `measurement` | Factory run and task, lab request, contract, requested and admitted release digests, measured arm's subject, lab and report outcome. The result retains the reported units, value or samples, and JSON pointer. Use `report_artifact.location` and `report_artifact.sha256` to resolve the source bytes. A legacy release digest can be null. |
| `corpus` | Up to three prior findings with source URL, revision when available, SHA-256 of the captured source, locator, supporting sources, workload, limitations, and numeric measurements in their original units. The capture path is relative to the reference corpus owner's directory. The package ships the curated manifests. |
| `memory` | Up to three eligible records from an optionally supplied RSI journal. Each match includes the prior run and an immutable evidence reference. The CLI uses the public corpus only. |

For example, an M2 result reported as `client_ttft_ms` searches for `client ttft`. One matching Muse benchmark measured **2.49 seconds** for a 155-token prompt on two Spark nodes. A report cell measured in milliseconds keeps its own unit. Check the cited workload, hardware and measurement boundary before drawing a comparison. [Original benchmark](https://github.com/jlacroix82/muse-spark-open-2x-dgx-spark/blob/82268ce9d793d28f267be56024e04effbb37ee99/docs/RESULTS.md)

## Retrieval

Automatic operations diagnosis also searches this index once the request is eligible for a model call. It builds a query from the symptom or Lab question, available metric names and hardware/model context. On a repair retry it includes the original claim and latest failure. Set `RSI_CORPUS_PATH` on the orchestrator to use an independent version 1 SQLite index. Leaving it unset uses the shipped manifests.

The diagnosis prompt carries a `corpus` section alongside local `repair_history` and `memory`. Each reference includes its source, scope and limitations. The controller retains the supplied section as an immutable artifact linked to the invocation and finding. The lowest-ranked references are omitted first under a tight allowance. An empty search or unavailable index lets diagnosis proceed with local evidence.

The lookup reuses the inference corpus's SQLite FTS5 term matching, BM25 weights, title preference and three-result limit. It derives search terms from the selected metric identifier and removes standalone unit tokens. `--focus "expert placement"` prefers those terms in the titles of matching corpus findings. The output includes the query and focus so a reader can reproduce the ranking. No matches yields an empty list and the original cited measurement. Retrieval does not establish a baseline, assign a cause, or start an experiment.

By default the reader indexes the four curated JSON manifests in memory. They contain 89 records from 44 sources and 223 measurements. To use an independently maintained version 1 index, pass `--corpus /path/to/corpus.sqlite`. It opens read-only. A missing or incompatible index raises an error.

## Call from RSI

```js
import { createM2ObservationAdapter } from '../m2/index.js';

const adapter = createM2ObservationAdapter({
  factoryHome, developmentRunIds: [runId],
  // Optional: corpusPath, journal: { controller, store }
});
const packet = await adapter.lookupMeasurement({
  runId, requestId, reportPointer: '/body/results/0',
});
```

Use the RSI controller and store from the same private workspace to include retained journal evidence. The adapter reads the proposer-visible intake, verifies each record against its evidence reference, and searches development-visible `public_change_context` and `public_candidate` artifacts attributable to a different run. The source Factory UI run ID can be supplied in the content's `factory_run_id`, its `run_id`, or a run-prefixed intake ID. Unbound or conflicting origins are omitted. Factory and Lab stores stay separate from this lookup. Use an eligible corpus for held-out evaluations since public references can disclose benchmark outcomes.
