# factory.methodology_diagnosis checker

**Job:** Produce a diagnosis that distinguishes observations in retained reports from causes still requiring inspection.

**Rules:**

1. Tie the returned diagnose analysis to the supplied evidence IDs and reconcile its descriptive rates, failures or repeatability findings with the cited rows.
2. Check that candidate causes have an inspection or missing measurement attached. Unmeasured telemetry stays unknown and a requested switch alone cannot establish engagement.

**Planted faults:**

- Infer zero physical reads from an absent counter. Rule 2 catches it.
- Discard the failed repeat and report the remaining sample as repeatable. Rule 1 checks the source outcomes.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Recompute the proposal or analysis from the original task-scoped report records. Supported capsule checks are `diagnose` (`retained_outcomes`).
