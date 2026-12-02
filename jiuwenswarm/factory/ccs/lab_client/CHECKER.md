# factory.lab_client checker

**Job:** Return the task-owned intake, admission or lifecycle receipt corresponding to the requested lab operation.

**Rules:**

1. For intake compare the recorded staged GGUF header identities and required metadata to the inspected assets. For a submission match the attempt and admission receipt to the immutable image and its build attempt, for both arms of an A/B.
2. For a result claim require the matching owned terminal attempt, execution outcome and evidence references. A/B results must refer to that experiment's arms and observed checks. A pending or cancelled attempt may substantiate its state only.

**Planted faults:**

- Use an admission acknowledgement as a measured lab result. Rule 2 requires terminal evidence.
- Pair an image tag with the build receipt of another image. Rule 1 checks immutable identity.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Match the result to the attempt, terminal evaluation and retained evidence of this task. Supported capsule checks are `result` (`owned_attempt_result`), `ab_result` (`owned_attempt_result`).
