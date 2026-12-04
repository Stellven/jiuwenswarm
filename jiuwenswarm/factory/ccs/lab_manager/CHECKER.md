# factory.lab_manager checker

**Job:** Package or track the requested lab work and preserve its subjects and evidence through the reported lifecycle step.

**Rules:**

1. For a source bundle or composed package match the returned subject identity to the stored source tree or build receipt and the sealed package. For a draft check the proposed arm-to-subject mapping.
2. For a mailbox operation tie the request, state and any question or reply to that package. For a report require the lab_report evidence and reconcile the delivered tests, units and file digests. An invalid report must retain its problems.

**Planted faults:**

- Attach a report whose file digest differs from its package evidence. Rule 2 rejects a valid-report claim.
- Substitute a different tree at the same base commit. Rule 1 checks the bundled tree.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Check the returned lab report against its retained evidence, including each cited file digest. Supported capsule checks are `report` (`report_file_digests`).

For a retained reference report, use the passing reference_report check to bind the reference request and its original report files. Record the reference and candidate request IDs separately.
