# NC-327 · Evidence ownership before specialist review

[Register](../TASKS.md) · Revision 1 · 2026-12-15 · Executor Codex

[Issue #327](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/327)
requires the existing node closure rule to catch invalid references before
specialists review the same submission. Scope includes the host, actor feedback
and Cockpit. The actor keeps control of resubmission.

[Acceptance](spec.md) · [Plan](plan.md) · [Progress and evidence](tasks.md)

## NC-327-IF-001

Revision 1. A host-rejected specialist check can include `evidence_rejection`
with `output`, `unlinked_ids`, `stale_ids` and `parent_observations`. The last field
maps a supporting artifact to one verifiable observation. The actor receives a
finding for each bad ID with an optional `parent_observation`. Cockpit shows a
bounded history entry in the affected Scheduler run. Existing records without
these fields remain readable.

The early check applies to the standard host evidence gate. Contracts with
custom host checks keep their own rules because some require sealed results
from the specialist. The host still checks the final candidate independently.
