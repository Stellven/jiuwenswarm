# engine.memory_residency_lab checker

**Job:** Place live tensors in an aligned arena and substantiate any claimed replay or native experiment on that allocation.

**Rules:**

1. Match the plan allocations to the half-open lifetimes, dimensions and alignment. Overlapping lifetimes must have disjoint byte ranges; check the arena size against every allocated end and the peak live payload.
2. Use verify's byte-arena replay to check contents while each tensor remains live. For a native claim require the actual native touch/check result for the validated layout.

**Planted faults:**

- Alias two simultaneously live tensors to the same aligned address. Rules 1 and 2 catch the overwrite.
- Promote a Python replay receipt to a native execution claim. Rule 2 requires the native result.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
