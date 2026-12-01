# analysis.quant_kernel_profile checker

**Job:** Describe quantized tensor eligibility or observed kernel activity from pinned source, pack metadata and common-clock captures.

**Rules:**

1. For an inventory match source pins and matched pack identities, then recompute tensor counts and stored bytes by role and quantization type. A source-eligible kernel alone supplies no dispatch observation.
2. For a wall profile identify the captured spans by request phase, device and operation. Recompute unions and overlap on their common clock. Require verify_inventory or verify_profile for the corresponding product to reproduce it.

**Planted faults:**

- Add overlapping kernel durations as disjoint wall time. Rule 2 catches the inflated coverage.
- Present a statically eligible tensor as an observed dispatch. Rule 1 requires capture evidence for that claim.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
