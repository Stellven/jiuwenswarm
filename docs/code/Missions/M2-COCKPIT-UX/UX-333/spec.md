# UX-333 specification

[Task](TASK.md) · [Program register](../TASKS.md) · Revision 3

| Acceptance | Observable result | Verification |
| --- | --- | --- |
| UX-333/AC-001 | An authenticated operator submits one fresh C8/D1/R8 wave of 64 cells from Cockpit. Both valid HTTP forms reach one built-in worker with the same pins. Unauthorized, wrong-origin, read-only, invalid and busy submissions launch zero workers. Existing request aliases and historical Q2 reads are compatible. | V01, V03, V04 |
| UX-333/AC-002 | Admission requires exact staged Q4_K_M model bytes, f16 K/V, verified clean stock and descendant seed commit/tree/executable identities, and valid worker prerequisites. The real compiler and Planner agree on the fixed pack and source-only policy. Stock/seed qualification precedes the fresh source batches. The measured runtime verifies app-local and configured CUDA `lib64` mappings against the admitted bytes. | V02, V04, V05 |
| UX-333/AC-003 | Every original coordinate appears in the partition, retries, and applicable delivery and measurement evidence. Planner graph, proof width and per-batch delivery limits bound partitioning. Failed or paused work stays readable within its wave and cannot win or complete. The parent rejects missing, swapped, duplicate or foreign coordinates or artifacts using the native Planner, Scheduler, build and paired Lab records. Completion requires the exact Intent YAML admitted by the Planner and bound to the Scheduler task, plus all required native samples on both devices at each applicable tier. | V01, V02, V04, V05 |

A physical run is required to establish device availability, real source-only production planning and delivery, and fresh paired benchmark completion. Deployment sign-off is outside the current execution authorization.
