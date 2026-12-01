# engine.expert_weight_residency_builder capsule checker

**Job:** Produce a capacity-bounded expert warm-set plan and preserve the lease semantics of the supplied residency component when integrated.

**Rules:**

1. Reconcile the plan's reserved bytes with unique allocations, alternative context reservations, fallback and I/O limits. Infeasible plans retain that status. For a feasible plan reproduce its warm keys and manifest digest from the training demand and packed inventory.
2. For a native integration claim require the CPU fixture to exercise the current header: simultaneous same-key requests share one fill, an active lease prevents eviction, and failed or cancelled fills release their reservations.

**Planted faults:**

- Include evaluation demand when ranking warm keys. Rule 1 recomputes them from the training requests.
- Evict a page while a reader still holds its lease. Rule 2 exercises that case in test-residency.cpp.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconstruct the capsule result from its original inputs and compare the complete product. Supported capsule checks are `plan` (`training_manifest`).

**Checker-agent rules.** Plan reconstruction is a mechanical capsule check. For an engine code claim,
run the CPU fixture on the current candidate header and verify the active lease and released
reservation counters. For a gating change require stock behavior with admission disabled, and
observe that an ineligible plan hands demand back to stock.
