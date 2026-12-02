# factory.evidence_digest_lab checker

**Job:** Return exact, bounded selections or a structural index of task-local JSON evidence with source identities.

**Rules:**

1. Require the result to identify each source artifact and its hash. Recompute the hash against the retained source and resolve each requested JSON pointer in that source.
2. For a projection compare values and types at the selected pointers and check the omitted top-level keys. For an index compare field shapes and ensure the index does not expose the source values.

**Planted faults:**

- Return the string "1" for a selected JSON number. Rule 2 detects the type change.
- Copy an older artifact hash onto an otherwise identical projection. Rule 1 catches it.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reopen each scoped JSON artifact and recompute its digest, selected values and omitted fields. Supported capsule checks are `index` (`source_shapes`), `project` (`typed_projection`).
