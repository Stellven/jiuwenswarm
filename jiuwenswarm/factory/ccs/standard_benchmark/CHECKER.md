# factory.standard_benchmark checker

**Job:** Return the scoped lifecycle or independently reconstructed result of the frozen benchmark run.

**Rules:**

1. Match the attempt receipt to the immutable benchmark inputs, arm profiles and process order. Submission or status supports only the returned lifecycle state.
2. For a result, reconcile the retained raw answer rows, per-arm process counts and measured requests after warmup with the result's correctness and timing summaries. Require engagement evidence for the selected mechanism and keep partial execution inconclusive.

**Planted faults:**

- Score a warmup as a measured request. Rule 2 catches the extra row.
- Report a complete A/B comparison after one arm stopped early. Rule 2 checks arm coverage.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconcile benchmark completion and process order with the owned attempt and hash-checked retained evidence. Supported capsule checks are `result` (`complete_arm_coverage`).
