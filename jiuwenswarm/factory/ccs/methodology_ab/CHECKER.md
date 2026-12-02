# factory.methodology_ab checker

**Job:** Produce an evidence-backed one-component A/B experiment record and support only the decision its observed arms justify.

**Rules:**

1. For the design identify the mechanism, changed component, source revision, immutable arm images or shared image, fixed workload and controls. Check that only the selected treatment differs.
2. For a completed comparison trace the ABBA order, raw outputs, candidate engagement and baseline reference hashes to the ab_result receipt. Check that the recorded keep, revert or dormant decision follows the evaluation and retains negative evidence.

**Planted faults:**

- Declare a keep from an enabled switch while the engagement marker is missing. Rule 2 catches it.
- Give the candidate a different prompt as well as the component. Rule 1 catches the second change.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Check a keep or revert decision against the owned completed A/B evaluation and engagement rows. Supported capsule checks are `decision` (`keep_engagement`).
