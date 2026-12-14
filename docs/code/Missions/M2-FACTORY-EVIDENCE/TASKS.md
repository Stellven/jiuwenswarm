# M2 Factory evidence alignment

| Field | Baseline |
| --- | --- |
| Register | M2-FACTORY-EVIDENCE r1, 2026-12-14 |
| Coordinator | UNASSIGNED |
| Product source | [Issue #314](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/314), scoped M2 repair |
| Architecture | [Factory amendment](../../../architecture/factory/AMENDMENT.md) and [Task Graph](../../../architecture/factory/TASK-GRAPH.md) at M2 `3f4c70d38` |
| Integration scope | Factory host, actor, and Scheduler on a local synthetic task. Live M2 acceptance is outside this task. |

| Task | Executor | Source allocation | Dependency and interface | Native work |
| --- | --- | --- | --- | --- |
| [FE-314](FE-314/TASK.md) | Codex | Issue candidate and reuse requirements → AC-01. Bounded realignment → AC-02. Verdict and graph custody → AC-03. | Existing Factory final-binding and graph closure. [FE-IF-314 r1](FE-314/TASK.md#fe-if-314-r1). | [Tasks and verification](FE-314/tasks.md) |

Issue [#312](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/312) owns verifier source-port resolution. Issue [#298](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/298) owns campaign recovery. The independent CPU checks for FE-314 require neither change.
