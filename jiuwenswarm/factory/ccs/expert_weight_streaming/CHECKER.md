# engine.expert_weight_streaming_builder capsule checker

**Job:** Map routed expert IDs to original packed bytes and preserve their identity when the streaming source is integrated.

**Rules:**

1. For ranges, match the receipt's checkpoint, shard digest and tensor layout to the output spans. Recompute offsets from the expert stride, keep the selected-ID order and represent repeated demands without changing mixture weights.
2. For an integration claim reconcile the source, API, patch and residency dependency with the claimed revision. Require candidate CPU consumer evidence for actual streamed reads and output fidelity; a ranges or integration description alone proves only its reported mapping.

**Planted faults:**

- Use an unpacked float stride in a quantized tensor. Rule 1 checks each offset and length.
- Return correct bytes in sorted expert order instead of the caller's routed order. Rule 1 checks the original selection and rule 2 checks the consumer.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconstruct the capsule result from its original inputs and compare the complete product. Supported capsule checks are `ranges` (`packed_ranges`), `integration` (`integration_identity`).

**Checker-agent rules.** `packed_ranges` and `integration_identity` are the mechanical capsule
checks. For an engine code claim, use the exact candidate and compare ordered bytes against the
original checkpoint. Plant a short read, neighboring-expert payload and cancellation while a
write is outstanding. Require error propagation, intact neighboring ranges and retained leases.
Confirm disabled or ineligible streaming reads use stock without changing selected IDs or outputs.
