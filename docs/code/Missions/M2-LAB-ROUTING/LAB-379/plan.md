# LAB-379 · Implementation and verification

[Task](TASK.md) · [Acceptance](spec.md) · Revision 1 · 2026-12-15

- B1 implements the queue and Cockpit snapshot using SQLite transactions,
  unique GPU leases and a per-job process lock to distinguish live claims from
  abandoned work. Reopening the queue reconciles interrupted work on dispatch.
- B2 connects the queue to Bluezone's existing UUID lock files and Spark's
  report-producing Lab Manager flow. An interrupted Spark send reuses the job
  ID as its idempotency key. A crashed local runner without a receipt fails on
  reconciliation because replay could duplicate execution.

| Check | Scope | Fixture and expected result |
| --- | --- | --- |
| V1 | B1 · AC2, AC3, AC4 | Temporary SQLite queues, concurrent callers, a subprocess and controlled runners. Observe priority/FIFO, exclusive leases, failure cleanup, recovery and status. |
| V2 | B2 / LAB-IF-379 · AC1, AC2, AC3 | Provisioned temporary flock files and a fixture mailbox with real Lab Manager logic. Observe profile routing, all-or-nothing device acquisition, idempotent publication and validated terminal receipts. |

Run the dispatcher suite from the repository root with the requested Factory
virtual environment. Run the existing Cockpit GPU lock regression against the
same candidate. Hardware-backed dispatch, live mailbox transport and Cockpit
API wiring are outside these fixture checks.
