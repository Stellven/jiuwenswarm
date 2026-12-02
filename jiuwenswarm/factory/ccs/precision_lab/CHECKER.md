# engine.precision_lab checker

**Job:** Produce a bounded INT4 reference encoding, error analysis, calibration choice or storage estimate from the supplied tensor.

**Rules:**

1. For quantization, decode the returned packed nibbles and scales and check shape, padding and values against the decoded result. For an error report recompute finite absolute errors and distinguish exact equality from meeting the supplied approximation budget.
2. For calibration check the selected block size against the feasible candidates and storage costs. For a memory plan reconcile packed weight bytes and per-block metadata separately from the approximate KV payload.

**Planted faults:**

- Return an unused reserved nibble in a packed tensor. Rule 1 rejects the encoding.
- Mark a small nonzero error as exact because it fits the tolerance. Rule 1 recomputes both outcomes.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconstruct the capsule result from its original inputs and compare the complete product. Supported capsule checks are `quantize` (`packed_tensor`), `evaluate` (`exact_and_approximate`), `calibrate` (`calibration_cost`), `memory_plan` (`storage_bytes`).
