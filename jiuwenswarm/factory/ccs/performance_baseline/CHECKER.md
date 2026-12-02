# engine.performance_baseline checker

**Job:** Return a bounded layout, capacity, replay or numerical baseline with provenance appropriate to the measurement.

**Rules:**

1. For inventory and replay, reconcile packed bytes, compulsory expert demands, page capacity and readiness with the actual input. Keep unknown layouts or missing evidence explicit. For an experiment specification identify the pinned slice and keep its execution status distinct.
2. For a retained-vector claim use verify_vectors to match the FP32 slice and input digests and recompute the bounded FP64 matvec against each retained output under the fixed tolerance. Keep modeled ceilings, simulations and measured executions separately identified.

**Planted faults:**

- Treat an unknown packed type as an FP16 tensor in the byte ledger. Rule 1 catches the substituted layout.
- Accept a stored parity flag attached to a different input slice. Rule 2 checks both bytes and vector values.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
