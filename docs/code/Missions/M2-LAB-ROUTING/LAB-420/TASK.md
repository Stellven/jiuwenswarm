# LAB-420 · Bluezone wave dispatch

[Register](../TASKS.md) · [Spec](spec.md) · [Plan](plan.md) · [Work and evidence](tasks.md)

Lab / Codex · revision 1 · 2026-12-16 · `feat/unified-lab-420` · [Issue #420](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/420)

Route the built-in Cockpit wave through the Lab queue and mailbox after Scheduler
source custody. Preserve the paired measurements, profiling, release gates and
fresh certification. Leave worker enrollment and screening optimization separate.

## LAB-IF-420 r1

A trusted wave owner submits one two-device job to [LAB-IF-379 r2](../LAB-379/TASK.md#lab-if-379-r2). A sealed
`factory.lab-package/1` names already delivered sources by identity. The Lab
Agent builds and measures them under the paired lease and attaches the native
report. The owner checks the Lab Manager receipt and the exact artifact hashes
before ranking or profiling. The dispatcher database is shared across profiles.
Only the wave owner resolves local files and only the Spark Manager selects
physical Spark devices.
