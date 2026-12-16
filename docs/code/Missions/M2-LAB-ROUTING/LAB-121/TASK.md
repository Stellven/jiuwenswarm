# LAB-121 · Investigate a reported timing change

[Register](../TASKS.md) · [Acceptance](spec.md) · [Plan](plan.md) · [Work and evidence](tasks.md)

Lab / Codex · revision 1 · 2026-12-16 · `fix/lab-rsi-121`

Implement the streaming latency and repeat variance entries and the report
link from [#121](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/121)
on the [#119](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/119)
diagnostic path. Keep other proposals on the catalog backlog. Preserve
Factory write authorization, current target selection and baseline reporting.
Local implementation and verification only.

## LAB-IF-121 r1

The Manager advertises disabled probes and seals their bounded settings on
admission. A Factory client can include the original Manager request ID,
report SHA-256 and question for one or two probes. The Agent returns these
fields in `diagnostics.json`. Both ends check the attachment against the
sealed request. Invalid links fail admission. Missing observations remain
explicit and the measurement index separates each diagnostic workload.
Align the message schema with the existing RSI advisory reply on a reported
thread. The mailbox remains the authority for report identity and permissions.

Reuse [LAB-IF-002 and LAB-IF-003](../../LAB-CONTROL-V04/TASK.md) for purpose,
evidence and delivery and [LAB-IF-379 r2](../LAB-379/TASK.md#lab-if-379-r2)
for queued experiments. The [operator guide](../../../../../deploy/lab_agent/README.md#investigate-an-existing-lab-report)
describes the fields and bounds.
