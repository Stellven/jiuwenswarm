# factory.methodology_hypothesis checker

**Job:** Record the hypothesized mechanism and its falsifiable prediction in a scoped, immutable proposal.

**Rules:**

1. Match the returned observation ID and persisted hypothesis to the proposal's applicability, changed variable, prediction, required counters, falsification and correctness obligations.
2. Check the cited evidence records and their retained source identities. Identical replay resolves to the same record. Keep citation and transfer claims unverified and the proposed treatment unmeasured.

**Planted faults:**

- Change the proposed treatment while reusing its observation ID. Rules 1 and 2 catch the conflict.
- Treat a retained citation URL as verified experimental evidence. Rule 2 checks the provenance.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Match the hypothesis and its scoped source digests to the immutable proposal. Supported capsule checks are `propose` (`immutable_proposal`).
