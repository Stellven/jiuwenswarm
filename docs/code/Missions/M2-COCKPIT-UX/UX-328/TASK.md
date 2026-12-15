# UX-328 · Planner runtime admission

[Register](../TASKS.md) · Revision 1 · 2026-12-15 · Executor Codex

[Issue #328](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/328) tracks
a Bluezone wave that reached Planner without Java. The built-in Cockpit executor
must check the worker's proof runtime before admission and before Intent.
This change covers the launcher, worker and Cockpit error handling on M2
`3f4c70d38`. Planner still checks each graph.

[Acceptance](spec.md) · [Implementation and verification](plan.md) · [Progress and evidence](tasks.md)

## UX-328-IF-001

Revision 1. For a failed runtime check, POST `/api/factory/cockpit/continuous-runs`
returns HTTP 400 with `detail.code` equal to `planner_java_unavailable` or
`planner_tlc_unavailable` and a fixed `detail.message` for operators.
Other errors retain their existing format. The launcher selects guidance by code.
