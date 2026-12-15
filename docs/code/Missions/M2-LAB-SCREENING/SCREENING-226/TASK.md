# SCREENING-226 Bluezone screening delivery

The Lab Manager owns orchestration from an admitted Factory handoff. The Agent owns Stage 1 and the matched GPU measurements. The Scheduler owns option selection. The task begins with the existing M2 Stage 1 native runner and sealed compiled-delivery transport.

The [specification](spec.md) owns acceptance, the [plan](plan.md) describes the implementation, and the [work record](tasks.md) records evidence. The [operator instructions](../../../../../deploy/lab_agent/README.md#three-stage-bluezone-screening) describe the entry point.

## Screening handoff agreement

`SCREENING-IF-001@r2` extends existing sealed v2 deliveries. The caller supplies the `factory.lab-handoff-manifest/1` and three prepared v2 delivery IDs per exact single-slot choice. Campaign registration and polling require the Factory role. The Manager binds the stages to one candidate, pack and target, owns dispatch, and preserves request identities across retries and restart. Untagged delivery routes retain their existing semantics.

The Manager emits `factory.lab-screening/1` with candidate states, verified report references, finalist choices, timing evidence and `screened_out` entries. The Scheduler accepts those entries only as explicit caller-supplied evidence. Invalid submissions fail before any screening request is dispatched. Target outages retain current custody and can resume. Terminal request failures are visible in the campaign receipt.

Registration checks any supplied compiled build receipt against Stage 1 custody and applies the worker's deterministic Stage 1 fixture validation before dispatch. A completed Stage 2A bit-exact comparison with a verified token mismatch is a screening rejection. Exclusions carry the measured sealed option, source base, pack manifest and target profile. Scheduler reuse requires matching next-wave pins. Existing receipts remain readable. The worker can run retained adapter versions for existing benchmark pins without resealing deliveries.
