# LAB-379 · Shared heterogeneous Lab queue

[Register](../TASKS.md) · [Spec](spec.md) · [Plan](plan.md) · [Work and evidence](tasks.md)

Lab / Codex · revision 1 · 2026-12-15 · `feat/lab-unify-379` · [Issue #379](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/379)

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
