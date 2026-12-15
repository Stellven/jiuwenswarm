# LAB-379 · Acceptance

[Task](TASK.md) · Revision 1 · 2026-12-15

- AC1. Route the two default profiles to their respective adapters without
  probing the GPU driver or remote service during construction.
- AC2. Claim the highest-priority eligible job, with FIFO ties. Require the
  entire GPU count and honor existing Bluezone locks. Keep queue records and
  leases consistent across concurrent workers and queue reopen.
- AC3. Persist receipts, surface terminal failures and release the associated
  leases. A temporary loss of contact with Spark retains the active reservation.
- AC4. Return a consistent JSON-compatible snapshot showing queue depth,
  active leases, per-target capacity and lease utilization.
