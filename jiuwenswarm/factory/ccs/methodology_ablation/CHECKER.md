# factory.methodology_ablation checker

**Job:** Turn a report-supported uncertainty into a bounded one-variable ablation design.

**Rules:**

1. Identify the returned ablation analysis, its evidence references, selected candidate and the single changed variable. Compare the proposed control and treatment with the stated uncertainty.
2. Check the plan specifies the applicable independent A/A, correctness, engagement and resource prerequisites. For a scored proposal require fresh counterbalanced arms and the bounded trial and stop conditions; keep failures in the proposed accounting.

**Planted faults:**

- Enable two independent components in the candidate. Rule 1 catches the extra variable.
- Present a diagnostic trace as a scored trial in the proposal. Rule 2 requires the scoring controls.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Recompute the proposal or analysis from the original task-scoped report records. Supported capsule checks are `ablation` (`single_variable`).
