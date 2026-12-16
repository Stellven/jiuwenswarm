# UX-329 · Wave attempt history

[Register](../TASKS.md) · Revision 1 · 2026-12-15 · Executor Codex

[Issue #329](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/329)
requires the original campaign to retain each attempt before Factory admission.
Scope includes the wave worker, continuous run controller and Cockpit. History
provides evidence only. It cannot authorize recovery or change a winner.

[Acceptance](spec.md) · [Plan](plan.md) · [Verification](tasks.md)

## UX-329-IF-001

Revision 1. Both the continuous runs API and Cockpit snapshot may include
`wave_attempts` on a campaign. Each row identifies the campaign, iteration, wave
and attempt, the source of the evidence, stage, status and whether a terminal
result was proven. Times are Unix seconds when observed. Errors carry a safe
reason and identifier, with an exit code when available. Older campaigns work
without this field.
