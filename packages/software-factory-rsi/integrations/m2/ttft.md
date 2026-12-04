# M2 TTFT measurement mapping

Run the PR04 observer against the Factory root before observing TTFT. Give the
adapter that observer workspace, the Factory root, and an explicit list of
approved development run IDs. Include IDs used as baselines or for reproduction
in the allowlist. For a relocated Factory root, such as the host mount of a
Compose volume, supply the exact original root as `originHome`. Use the
observer's recorded origin when present and its recorded Factory root
otherwise. The adapter resolves IDs for the root and individual `sched-*` homes
using those original paths.

Pass the reviewed mapping as `measurementMapping` to
`createM2ObservationAdapter({ factoryHome, observerWorkspace, developmentRunIds,
originHome, measurementMapping })`. The adapter expects
`{ "schema": "software-factory-rsi/m2-ttft-mapping/1", "measurements": [pair, ...] }`.
Each pair has `{ target_ref, measurement, baseline }`. A reference takes the shape
`{ id, sha256 }`. A pair can reuse a previously measured baseline cell. For
recurrence across runs, select the same baseline cell in every comparable pair.

Use the following fields independently for both the measurement and baseline
selectors.

| Field | Review against |
| --- | --- |
| `run_id`, `request_id`, `report_sha256`, `report_pointer` | The observer run and request receipt, the SHA-256 of the exact report bytes, and a pointer such as `/body/results/2` |
| `contract_sha256`, `test_id`, `request`, `arm`, `lab` | The sealed package and report result. Copy `lab` as the exact object including its name, kind and version if recorded |
| `lab_profile` (optional) | The lab-task constraint or contract target profile, such as `spark-gb10` |
| `hardware_ref`, `environment_ref` | The specific Spark host identity and the frozen benchmark environment, including driver, CUDA, OS, and run configuration |
| `workload_ref`, `protocol_ref`, `model_ref` | The immutable input, benchmark, and model records used for this cell |
| `boundary`, `aggregation`, `profiler_attached` | `client_send_to_first_streamed_token`, `median`, and `false` |

An operator reviews the target binding and each cell’s hardware, environment,
workload, protocol, and model references against the actual benchmark records.
The operator also verifies the client clock and that scoring had no attached
profiler. Use the same reference for a condition only when it identifies the
same pinned record. The reviewed selector binds every condition reference to
one immutable report digest and result pointer. M2 does not emit a complete
record for those conditions in every Lab report. The adapter checks the declared selectors and available Lab,
profile, setup, contract, and request metadata against the verified source. It
reads the median or raw samples from the report cell. A mapping has no effect on
the measured value and does not create evidence for missing samples.

`readRuns({ finished_only: true, visibility: 'development' })` emits scoped
signals and per-run evidence gaps. To verify a separate reproduction, call
`await adapter.readComparison(pair)` with its independently allowlisted
measurement selector. The method returns `{ run, signal, measurement, baseline,
checks, not_run, arm, report_outcome }`. Both cells require a finished PR2 trace,
valid ingested report with a matching immutable PR04 receipt, exact report
digest, and a sealed result arm with build or source identity. Both projected
cells carry the selected `result`, canonical `metric`, report and package
references, and `receipt_ref` for the observer packet. The `evidence_ref` names
the exact result pointer and report digest. The signal carries the common
conditions reference, exact baseline result reference, and measured arm
execution reference. The execution reference covers stable sealed subject
identity and launch configuration. Individual release digests remain available
as provenance.

`checks` contains only report checks explicitly assigned to the measured arm,
with a report-digest and check-pointer reference for each. `not_run` preserves
the report’s skipped tests. Confirm mandatory checks from those rows and the
applicable target profile before opening an opportunity. A passed measurement
comparison alone does not confirm a successful reproduction or mandatory
behavior.

Runs with a native RSI reproduction request are available as independent
reproduction measurements through `readComparison`. They are excluded from
recurrence measurements and baseline selection.

## Reviewed metric mapping

Use `software-factory-rsi/m2-metric-mapping/1` for an explicit metric mapping.
Keep the same pair structure and five condition references. Both selectors must
give matching `quantity`, `unit`, `boundary`, `aggregation`, and `direction`
from the approved definitions. Use `request: null` when the report cell has no
named request. Keep `profiler_attached: false` and pin the benchmark timing
window, warmup and workload configuration in `protocol_ref`.

| Quantity | Unit | Boundary | Aggregation | Direction |
| --- | --- | --- | --- | --- |
| `client_ttft_ms` | `ms` | `client_send_to_first_streamed_token` | `median` | `lower` |
| `decode_tokens_per_second` | `tokens/s` | `server_decode_after_first_token` | `median` | `higher` |
| `decode` | `tokens/s` | `client_first_to_last_streamed_token_id` | `median` | `higher` |
| `decode_ms_per_token` | `ms/token` | `server_eval_decode` | `single` | `lower` |
| `sampled_peak_memory_bytes` | `bytes` | `engine_process_group_during_measurement` | `single` | `lower` |

The MiMo paired placement protocol computes client `decode` from streamed token ID timestamps as `(n - 1) / (t_last - t_first)`. Select it only when the pinned protocol uses this boundary. When the report includes both raw sample rates and an unlabeled summary value, RSI recomputes the median and checks the value against it. Each workload keeps its own baseline. Workloads and repeated samples from one Factory run count as one run toward recurrence.

The Star DeepSeek v2 contract measures throughput over server-timed tokens
generated after the first token. The development Lab queue reports latency
from the engine's evaluation timing as one `decode_ms_per_token` value. The
adapter reads each native quantity directly and requires matching timing
semantics for recurrence, baseline and reproduction. A median uses measured
raw samples or a value reported explicitly as a median. A single result
requires the report's `statistic: "single"` and one observed value. For a
reproduced regression, headroom is the positive gap divided by the worse
value for a lower-is-better metric or by the better value for a higher-is-better
metric. The existing TTFT mapping schema remains supported.
