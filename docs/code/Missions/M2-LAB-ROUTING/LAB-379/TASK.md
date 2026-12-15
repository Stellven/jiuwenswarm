# LAB-379 · Shared GPU dispatch

[Register](../TASKS.md) · [Acceptance](spec.md) · [Plan](plan.md) · [Work and evidence](tasks.md)

Lab / Codex · revision 2 · 2026-12-16 · M2 `2ed26bb81`

[Issue #379](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/379)
covers dispatch across Bluezone and Spark command workers through the existing
Manager, receiving mailboxes and Cockpit. It builds on
[LAB-IF-304 r1](../LAB-304/TASK.md#lab-if-304-r1) and the
[mailbox receipt order](../../../../architecture/factory/LAB-MANAGER.md#waiting-deliveries).
[SCREENING-IF-001 r2](../../M2-LAB-SCREENING/SCREENING-226/TASK.md#screening-handoff-agreement)
continues to bind comparison stages to one target.

## LAB-IF-379 r1

Trusted Factory callers enqueue JSON payloads with a pinned Lab target profile,
model ID, campaign and wave. Priority and GPU count determine eligibility within
that profile. Workers share the same local SQLite path and backend configuration.
`dispatch_next()` collects active work and submits at most one eligible job per
call. `status()` returns queue depth, active GPU-to-job mappings and utilization
measured from dispatcher leases.

Bluezone calls a supplied synchronous runner under the existing GPU UUID locks.
Spark uses the originating Factory store and the existing Lab Manager
publication and report-verification interface. Its payload names `task_id`,
`package_id` and optionally the authorized `actor_node`. The Spark adapter
supports report-producing `factory.lab-package/1` deliveries.

## LAB-IF-379 r2

Factory still orders eligible jobs by priority with FIFO ties. The Manager
orders admitted deliveries by sequence. These stores have different schemas
and must use separate files. The Factory job ID is the publication idempotency
key, so recovery resolves the original Manager request ID.

For Spark, the Factory client reads `GET /v1/queue/<request_id>` with the
Factory token. A committed row returns the request ID, sealed package SHA-256
and positive sequence. Staging alone returns no receipt. Factory records the
verified sequence and releases its local submission slot in one transaction.
The job remains running until its report or terminal outcome arrives. Factory
`status()` counts these jobs as `manager_jobs` for the target. The Manager
alone assigns physical GPUs to them. Direct mailboxes retain the r1 lease
until completion. An unconfirmed send retains its slot across restarts.

Bluezone's synchronous runner and queued command workers share the same
provisioned UUID locks. An accepted worker that encounters contention before
launch stays prepared on its current target. The native child inherits the
verified lock through command execution.

- Factory submits an existing sealed mailbox delivery. The optional Manager
  queue also handles experiments with a supported explicit `target_profile`.
  The Manager assigns a sequence at submission for dispatch. Staging bytes does
  not acquire a lease. A compiled v2 delivery keeps its intake ID and uses
  the linked Agent request ID for dispatch. Repeating an identical request
  preserves the result. Conflicting content under the same ID is rejected.
  At capacity the Manager returns HTTP 429 with `Retry-After`. Factory may
  cancel queued or blocked jobs locally. Published jobs require a terminal
  response from the assigned mailbox.
- A Lab worker reports its profile, physical GPU UUID, UTC observation time,
  memory headroom, busy flag and optional owning request ID to its
  mailbox via Lab-authorized `PUT /v1/device`. The Manager reads these fields
  from authenticated health responses and rejects readings over 20 seconds old.
  It checks the sealed profile, team, model and device requirements before
  reserving both target and UUID. Optional `factory.lab-control` settings
  allow a nonempty `eligible_profiles` array of supported profiles and a
  nonnegative integer `min_free_vram_bytes`. Profile pins take precedence.
  When VRAM is unavailable on a confirmed GB10, Linux `MemAvailable` provides
  a distinct `available_unified_bytes` estimate. The worker copy of a request
  includes `dispatch_gpu_uuid` and any positive `dispatch_min_free_vram_bytes`.
  Factory replays preserve the original message. The worker verifies both
  conditions before claim and launch. Old observations cannot release a reservation.
- The Manager records publication intent before sending. Failure before
  publication allows bounded retries. Later reassignment requires the original
  mailbox to confirm atomic closure before acceptance via Factory-authorized
  `PUT /v1/requests/<request_id>/close-if-unclaimed`. A lost response keeps
  custody with that receiver. Confirmed acceptance prevents a second execution.
- With the Factory role, `GET /v1/queue` adds `devices` and `pending` to
  mailbox receipts. Cockpit displays device observations, queue depth and lease
  owners. `POST /v1/queue/<request_id>/resume` resets a blocked job's attempt
  budget while preserving its sequence and excluded targets. Without the
  opt-in, the existing target selection and queue response remain available.

The [operator instructions](../../../../../deploy/lab_agent/README.md#shared-gpu-dispatch)
cover configuration and recovery. The [plan](plan.md) defines the worker,
Manager and Cockpit checks for this revision.
