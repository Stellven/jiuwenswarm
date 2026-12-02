# engine.strata_prefill_chunk checker

**Job:** Produce a profile changing only the supported native prefill chunk or a coverage analysis of the chosen prompt lengths.

**Rules:**

1. For apply identify the returned profile and change record. Compare the before and after argv, environment and limits. Only the supported positive prefill-chunk value may change, with full-six routing, fixed cache policy and drafting disabled.
2. For coverage recompute the number of chunks for each prompt length and size. A claimed boundary exercise needs at least one length with different chunk counts. A profile or coverage result establishes preparation only.

**Planted faults:**

- Change the cache budget while adjusting the chunk. Rule 1 catches the second change.
- Claim different chunk counts for a prompt that fits both configurations in one chunk. Rule 2 catches the unsupported coverage.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Recompute the chunk counts or the single-setting profile change. Supported capsule checks are `coverage` (`chunk_counts`), `apply` (`single_chunk_change`).
