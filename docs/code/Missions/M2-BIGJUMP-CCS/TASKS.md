# M2 Big-Jump capsule registration

| Field | Value |
| --- | --- |
| Program, revision and date | M2-BIGJUMP-CCS, revision 1, 2026-12-11 |
| Coordinator | Codex |
| Product authority | This M2 task is allocated by the user's scoped [Issue #247](https://github.com/Stellven/jiuwenswarm/issues/247) request. No M1 PRD change. |
| Architecture baseline | Factory [integration](../../../architecture/factory/INTEGRATION.md) and [amendment](../../../architecture/factory/AMENDMENT.md) at M2 base `a888e5b1244362693dd1dbf7afa45fb31904d174`. |
| Integrated candidate | Feature commit recorded in the requested receipt. |

| Task | Required outcome | Executor | Dependencies | Native record |
| --- | --- | --- | --- | --- |
| [CC-247](CC-247/TASK.md) | Install three sealed builder capsules in Factory and verify their dynamic admission | Codex | CCv2 host, migration catalog, Scheduler, overnight evidence | [Progress and evidence](CC-247/tasks.md) |

| Source | Allocation |
| --- | --- |
| Issue #247 deliverables 1–2 and the user-specified variants | CC-247/AC-001–002 |
| Issue #227 M6 scope and overnight Big-Jump outputs | CC-247/AC-001 |
| User-specified CI command, commit and receipt | CC-247/AC-003 |

[CC-247](CC-247/TASK.md) owns the named first-release migration extension (CC-247-IF-001@r1) and the integrated Factory verification in [plan.md](CC-247/plan.md).

## Source changes and open inputs

No upstream product or architecture change. The overnight Granite measurements are reference evidence. Target GPU, model and parity fixtures are supplied by each future Factory task.
