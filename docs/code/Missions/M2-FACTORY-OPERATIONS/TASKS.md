# M2 Factory operations

| Field | Value |
| --- | --- |
| Register revision | 2, 2026-12-14 |
| Outcome and source | [M2 integration #248](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/248), Factory operator route slice [#295](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/295) |
| Architecture source | [Factory integration](../../../architecture/factory/INTEGRATION.md), Agent runtime and Planner-to-scheduler boundary |
| Integrated candidate | See registered task and verification results |
| System verification | Parent #248 owns full Bluezone acceptance. This task verifies the operator seam. |

| Task | Bounded outcome | Executor | Dependencies | Native directory and progress |
| --- | --- | --- | --- | --- |
| [OPS-295](OPS-295/TASK.md) | Versioned operator command and canonical runbook | Codex | Existing managed Studio, Cockpit and Factory role transports | [OPS-295](OPS-295/tasks.md) |

| Source clause | Owning acceptance |
| --- | --- |
| #295 first paragraph and route inventory | OPS-295/AC-001, AC-002 |
| #295 role transports, review/tool contracts and evidence | OPS-295/AC-002, AC-003 |
| #295 SOP standardization and historical continuity | OPS-295/AC-004 |
| #295 requested changes on the current implementing checkout | OPS-295/AC-001 through AC-004 |

[The operator receipt agreement](OPS-295/TASK.md#ops-if-295-at-r2) is verified in the [native matrix](OPS-295/tasks.md). Production deployment, reviewer configuration, campaign resume repair and GPU acceptance are tracked outside this slice.
