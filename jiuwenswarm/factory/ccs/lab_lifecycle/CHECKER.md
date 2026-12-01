# factory.lab_lifecycle checker

**Job:** Report the owned attempt's lifecycle and reconcile terminal cleanup or partial failure against its recorded ownership.

**Rules:**

1. Use the status or recovery analysis for the requested attempt. Match the queue and collector evidence to the task, attempt and recorded container intent.
2. For recovery require a terminal attempt and reconcile nonce, name, image and container ID where recorded. Missing final records must stay partial and an active attempt must stay under its existing owner.

**Planted faults:**

- Claim clean completion after recovering only a partial final record. Rule 2 rejects the claim.
- Use a different attempt's container cleanup receipt. Rule 1 catches it.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Match the result to the attempt, terminal evaluation and retained evidence of this task. Supported capsule checks are `status` (`owned_attempt_result`), `recover` (`owned_attempt_result`).
