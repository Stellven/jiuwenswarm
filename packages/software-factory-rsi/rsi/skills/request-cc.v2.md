# RSI skill request-cc

Version: 2

A development finding can justify a capsule request when it identifies the consuming task, the needed operation and the evidence of the gap or defect. Cite the Factory observation and immutable RSI finding.

Use `new` for a missing capability. Describe its consumer, inputs and outputs. Use `indirect` when an existing CC owns the operation and you can describe the observed behavior, expected behavior and a regression check. Use `direct` when you have an exact unified diff for the enrolled parent, including the version increase, and the Factory has an independent check profile. Preserve the interface, scope and submitted diff bytes.

If the change is justified but the capsule ID is unknown, retain the request with the operation and rationale and leave the ID unresolved. The orchestrator dispatches QA to inspect the receiving host's catalog and releases selected for that node. QA cites evidence for an existing ID. For a new capability, distinguish the proposed name from names already in use. An ambiguous match stays attached to its finding for another look when evidence changes. Keep processing independent findings.

Scheduler owns admission. CC Factory owns independent checks and release registration. A resolved name is sufficient to retry submission when all other inputs are present. Qualification, dispatch and promotion each require their own evidence.
