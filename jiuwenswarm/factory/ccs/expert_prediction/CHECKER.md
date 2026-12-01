# factory.expert_prediction checker

**Job:** Evaluate causal expert predictions on a separated request holdout and report them against the frozen baselines.

**Rules:**

1. Identify the evaluate evidence record and source trace. Check unique request splits, training demand preceding holdout issue, the frozen k, and the recorded or synthetic origin.
2. Recompute overlap and ready-at-demand bytes from actual selected and predicted experts with their timing and phase/layer keys. Compare with the frequency and causal last-token baselines. A null completion supplies no on-time bytes.

**Planted faults:**

- Count a read completing after demand as ready. Rule 2 catches it.
- Use the first holdout request to tune the frequency baseline. Rule 1 checks the split.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reopen the trace and its observation and recompute the split, demand-time readiness and trace digest. Supported capsule checks are `evaluate` (`ready_at_demand`).
