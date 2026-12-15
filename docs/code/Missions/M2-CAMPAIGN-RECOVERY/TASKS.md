# M2 Campaign Recovery

| Field | Value |
| --- | --- |
| Program and objective | Recover an interrupted Bluezone continuous campaign in place under #248 |
| Register revision and date | 1, 2026-12-14 |
| Executor | Bluezone Codex implementation worker |
| Source baseline | M2 at `3f4c70d38748e468ed0edfd356a4acf59c4f8593` and the operator's #298 scope |
| Integration status | Isolated worker candidate. Combined release qualification belongs to the orchestrator. |

| Task | Bounded outcome | Dependencies | Native feature directory |
| --- | --- | --- | --- |
| [CR-298](CR-298/TASK.md) | Validate and recover an admitted batch, continue the same wave and campaign, and preserve custody | #295 ownership, #296 reviewer environment, #303 batching, #297 observation, compatible Lab protocol | [CR-298](CR-298/) |

| Source scope | Owning acceptance |
| --- | --- |
| Legacy identity, custody, reviewer readiness and exclusive ownership | CR-298/AC-001 |
| Continue the retained wave and original schedule; reconcile a certified completion | CR-298/AC-002 |
| Read-only diagnosis and rollback proof | CR-298/AC-003 |
| #319 follow-up on `47a7d6d94` over the #302/#308 integration | CR-298/AC-001, AC-002 |
