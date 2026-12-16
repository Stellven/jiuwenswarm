# LAB-379 · Acceptance

[Task](TASK.md) · [Register](../TASKS.md) · Revision 2 · 2026-12-16

## Factory dispatcher compatibility

- AC1. Route the two default profiles to their respective adapters without
  probing the GPU driver or remote service during construction.
- AC2. Claim the highest-priority eligible job, with FIFO ties. Require the
  entire GPU count and honor existing Bluezone locks. Keep queue records and
  leases consistent across concurrent workers and queue reopen.
- AC3. Persist receipts, surface terminal failures and release the associated
  leases. A temporary loss of contact with Spark retains the active reservation.
- AC4. Return a consistent JSON-compatible snapshot showing queue depth,
  active leases, per-target capacity and lease utilization.

## Manager and worker scheduling

Factory can submit concurrent GPU work without selecting a particular host.
The operator can tell whether each delivery is waiting for capacity, assigned
to a device or blocked pending intervention.

| ID | Observable outcome |
| --- | --- |
| AC-001 | A bounded, durable queue orders compatible requests by submission sequence. Concurrent replay, capacity pressure and restart preserve request identity. Uploading or preparing a package consumes no GPU slot. |
| AC-002 | Only fresh, idle, compatible workers can acquire jobs. Each physical GPU and target has at most one owner, including when two routes advertise the same UUID. Respect profile, team, pack and requested memory constraints. |
| AC-003 | Fill idle eligible devices while others are busy or offline. Retry a failed reservation within budget. After publication, require proof of closure before acceptance for reassignment. Preserve ownership during outages and restart. Never send accepted work to a second receiver. |
| AC-004 | The Cockpit Lab panel shows target, profile, UUID, health, observation time, free VRAM or estimated GB10 shared memory, queue depth and lease owner. Count each unassigned job once. Retain receipt history for older Managers and distinguish missing readings from zero. |
| AC-005 | Factory fills two idle Sparks in priority order through one Manager. A verified admission frees the submission slot while the report remains outstanding. Backpressure, a lost reply or a restart preserves the original job. Direct mailboxes retain their existing single-slot behavior. |

The verification scope in #379 includes unit and offline integration tests.
Live throughput and host availability require separate deployment evidence.
