# engine.expert_cache_lab checker

**Job:** Validate a bounded expert trace or produce its byte-limited cache replay or causal prediction analysis.

**Rules:**

1. Use the result for the supplied trace. Reconcile event order, stable per-expert byte sizes and request boundaries. For replay, hits plus misses must equal demands and resident bytes must stay within the selected capacity at every event.
2. For prediction inspect a complete request/token/layer group at a time. Predictions precede observation of the group. In frozen request holdout, evaluation labels must never update the learned tables.

**Planted faults:**

- Let the first expert in a group predict the second expert in that same group. Rule 2 detects within-group leakage.
- Report more resident bytes than the replay budget. Rule 1 and verification.py catch the offending event.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconstruct the capsule result from its original inputs and compare the complete product. Supported capsule checks are `replay` (`capacity_and_trace`), `predict` (`causal_prediction`), `validate` (`trace_identity`).
