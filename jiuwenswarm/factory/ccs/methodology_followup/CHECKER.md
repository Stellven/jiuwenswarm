# factory.methodology_followup checker

**Job:** Derive an evidence-linked next experiment proposal or a request for the missing prerequisite.

**Rules:**

1. Trace the followup or lab_guided analysis to the prior report, its unresolved question and the evidence that motivated the next step. Retain failed and null outcomes relevant to that question.
2. Check that the proposal names the objective, expected signal and bounded intervention, or explicitly requests the missing signal. A proposed ontology change or child draft must retain its proposal status.

**Planted faults:**

- Report the drafted child as an admitted run. Rule 2 checks what the returned artifact records.
- Replace a failed observation with a successful premise. Rule 1 catches the contradiction.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Recompute the proposal or analysis from the original task-scoped report records. Supported capsule checks are `followup` (`proposal_status`), `lab_guided` (`evidence_linked_proposal`).
