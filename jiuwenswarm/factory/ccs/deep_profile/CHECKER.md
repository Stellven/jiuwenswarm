# factory.deep_profile checker

**Job:** Turn scoped profiling artifacts into a bounded analysis, or produce the fixed observer plan needed to collect them.

**Rules:**

1. Identify the returned analysis and its evidence record. For a plan check the proposed observer configuration and availability statements. For an analysis tie the extracted rows to the supplied stderr or CSV and preserve absent counters as unknown.
2. Reconcile ordinary prompt counters by device and prompt. Keep native stage totals separate from their subrows and retain separate Nsight kernel, API and OS-runtime intervals where they overlap.

**Planted faults:**

- Sum the prompt total and its stage rows into one attribution. Rule 2 detects double counting.
- Convert an absent read-wait measurement to zero. Rule 1 checks the source rows.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconcile the retained observation and source artifacts with the extracted profile. Supported capsule checks are `analyze` (`source_counters`), `plan` (`observer_plan`).
