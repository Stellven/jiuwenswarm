# factory.numerical_investigation_lab checker

**Job:** Construct a frozen replay or compare supplied outputs and logits at the same token history.

**Rules:**

1. Match the replay or capture result to the frozen spec and policy digests, prompt plus teacher prefix, step and immutable arm identities. A first-divergence claim must identify the first mismatch after the common prefix.
2. For logits, pair entries by vocabulary ID, check finite values and recompute differences within the declared tolerances. A partial capture must retain its coverage and leave full-vector equality and top choice unknown.

**Planted faults:**

- Compare the arrays by position after permuting their token IDs. Rule 2 catches the false divergence.
- Attribute a later free-running difference to a common-history step. Rule 1 checks the replay prefix.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconstruct the capsule result from its original inputs and compare the complete product. Supported capsule checks are `compare_logits` (`vocabulary_alignment`), `first_divergence` (`common_history`), `replay_spec` (`frozen_replay`).
