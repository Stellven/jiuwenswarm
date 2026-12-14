# CR-298 · Retained Bluezone campaign recovery

| Field | Value |
| --- | --- |
| TASK ID, revision and date | CR-298, revision 1, 2026-12-14 |
| Parent | [M2 Campaign Recovery](../TASKS.md) |
| Executor | Bluezone Codex implementation worker |
| Source and outcome | Issue #298 under #248 and the operator's recovery review. Continue the original campaign and admitted task under existing authority. |
| Checkout and base | `codex/20261214-campaign-recovery` at M2 `3f4c70d38748e468ed0edfd356a4acf59c4f8593` |
| Affected paths | Managed Bluezone worker, Factory Controller, paired Lab lease, campaign ledger and CPU fixtures |
| Feature records | [Specification](spec.md), [Plan and operator runbook](plan.md), [Work and evidence](tasks.md) |

## CR-IF-001@r1

| Field | Agreement |
| --- | --- |
| Provider and consumers | The managed wave worker provides operator recovery. The existing Factory Controller and wave stages do the work. Cockpit reads the original campaign ledger and wave artifacts. |
| Inputs | Campaign root, campaign ID, iteration anchor and optional exact batch. The continuation flag selects the remaining original schedule. An apply requires the current diagnostic checkpoint. |
| Output and validation | A bounded action and IDs. Existing schemas validate the wave request, sealed Scheduler admission, replayed graph, source custody, paired measurements and winner. Unsupported legacy state reports a blocker. |
| Timing, retry and cancellation | Factory budgets and Lab timeouts apply at their normal entry points. Repeated apply at a settled checkpoint reads existing evidence. Interrupted work with ambiguous side effects stops at the retained files. Use the owning launcher procedure to quiesce a recovery worker. |
| Authority and side effects | The shared wave runner lock protects campaign writes. Existing Factory locks fence admitted stores. The paired GPU lease spans model-to-Lab continuation. Ledger-only completion reads physical evidence. |
| Compatibility | Accept the legacy Planner graph ID and separately verify the Factory task mapping. Preserve exact seed provenance. Unknown admitted mappings or incomplete Lab checkpoints require reconciliation. |
| Connected verification | CPU fixtures invoke the managed worker command, real Scheduler admission, Factory Controller and campaign ledger. Model and GPU work use offline substitutes. Combined #295, #296, #297 and #303 and the legacy production Lab protocol require approved qualification. |
