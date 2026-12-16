# M2 Lab routing

2026-12-15 · [LAB-304 baseline](https://github.com/Stellven/Inferece-Engine-SW-Factory/commit/3f4c70d38748e468ed0edfd356a4acf59c4f8593) · [Factory amendment](../../../architecture/factory/AMENDMENT.md)

| Task | Allocation | Dependency | Interface and verification |
| --- | --- | --- | --- |
| [LAB-121](LAB-121/TASK.md) | [#121](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/121) · streaming latency, repeat variance and report linkage | [#119](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/119) diagnostic catalog, LAB-IF-002, LAB-IF-003, LAB-IF-379 | LAB-IF-121 r1 · [plan](LAB-121/plan.md) · [evidence](LAB-121/tasks.md) |
| [LAB-304](LAB-304/TASK.md) | [#304](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/304) · worker compatibility and pack routing | Sealed Lab packages and enrolled targets | LAB-IF-304 r1 · [plan](LAB-304/plan.md) |
| [LAB-379](LAB-379/TASK.md) | [#379](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/379) · shared queue, device leases, failover and Cockpit visibility | LAB-IF-304 r1, Factory priority dispatcher, GPU locks and command workers | [LAB-IF-379 r2](LAB-379/TASK.md#lab-if-379-r2) · [plan](LAB-379/plan.md) · [evidence](LAB-379/tasks.md) |

LAB-379 extends the [Factory dispatcher from #403](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/403)
with Manager scheduling. Issue #379 scope items 1–4 map to
[AC-001 through AC-004](LAB-379/spec.md) respectively. AC-005 checks the
handoff between Factory and the Manager. The existing dispatcher and direct
routing checks remain part of the integration suite.

The model selector, campaign integration, shared learning and screenshots remain separate parts of #304.
