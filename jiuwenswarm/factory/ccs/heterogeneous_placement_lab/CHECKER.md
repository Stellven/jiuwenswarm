# engine.heterogeneous_placement_lab checker

**Job:** Produce a placement plan, CPU reference result or dependency schedule for all selected experts within one shared memory capacity.

**Rules:**

1. Compare the returned decisions with the supplied selected experts and measured device costs. Recompute the shared capacity once including required live allocations and transfers. For reference execution reconcile every selected expert's weighted matvec with the result.
2. For an overlap schedule read its event timeline. Compute can start only after its required transfer and compute dependencies finish; distinguish the modeled overlap from an executed hardware observation.

**Planted faults:**

- Count the same physical pool separately as CPU and GPU memory. Rule 1 rejects the extra capacity.
- Start compute before its transfer completes. Rule 2 catches the impossible timeline.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconstruct the capsule result from its original inputs and compare the complete product. Supported capsule checks are `plan` (`capacity_ledger`), `execute_reference` (`weighted_output`), `overlap_schedule` (`transfer_dependencies`).
