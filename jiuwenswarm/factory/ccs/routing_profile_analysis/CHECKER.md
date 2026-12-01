# analysis.expert_routing_profile checker

**Job:** Produce the requested expert rankings, coverage, copy comparison or modeled residency using the pinned routing and pack evidence.

**Rules:**

1. For a ranking check the layer and expert bounds, actual routed IDs, phase counts and per-expert payload from the pack. Compare the saved profile with the ranks and count table. When scoring transfer, select using the prior counts and score on subsequent observations.
2. For the claimed report reconcile its retained inputs and verify the recomputation with verify, verify_transfer, verify_copy_timing or verify_residency as applicable. Keep unknown phases and dropped events visible, and distinguish measured copies from modeled avoided uploads.

**Planted faults:**

- Change one selected expert ID while keeping the reported coverage total. Rule 1 checks the IDs.
- Report the fixed-residency estimate as observed upload suppression. Rule 2 compares the claim with the trace.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
