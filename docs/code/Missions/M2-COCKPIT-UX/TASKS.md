# M2 Cockpit UX

## Identity and source baselines

| Field | Value |
| --- | --- |
| Program and objective | M2-COCKPIT-UX, browser verification for the existing Software Factory Cockpit |
| Register revision and date | 1, 2026-12-14 |
| Coordinator | Codex |
| Product scope | [Issue #281](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/281), four-layer methodology and acceptance criteria, with the user's restriction to read-only live journeys |
| PRD and architecture | No PRD change. The [test-runner design](../../../architecture/design-package/development-tools/sidecar/README.md) defines bounded client verification. No sidecar packaging change is in scope. |
| Integrated candidate | `feat/281-ux-first-ui-testing` from `1d64520da`. The browser runs identify the local candidate and observed deployment separately. |
| System-verification task | [UX-281](UX-281/TASK.md) covers the Cockpit audit. Whole-product integration is outside this issue. |

## Task register and dependency graph

| Task | Bounded outcome | Executor | Required | Dependencies | Native feature directory | Work and evidence |
| --- | --- | --- | --- | --- | --- | --- |
| [UX-281](UX-281/TASK.md) | Reusable offline and read-only live browser audit | Codex | Yes, Issue #281 | Cockpit SPA, mock API or live read surface, Playwright Chromium | `docs/code/Missions/M2-COCKPIT-UX/UX-281/` | [tasks.md](UX-281/tasks.md) |

| [UX-286](UX-286/TASK.md) | Roofline readability, measured telemetry and active campaign status | Codex | Yes, Issue #286 | Cockpit snapshot, retained Bluezone receipts and Playwright Chromium | `docs/code/Missions/M2-COCKPIT-UX/UX-286/` | [tasks.md](UX-286/tasks.md) |

| [UX-333](UX-333/TASK.md) | Authenticated measured Q4 launch with admitted Intent, durable cell custody and complete paired Lab evidence | Codex | Yes, Issue #333 | Reviewed public #309 `93b2a8a` for fixed Q4 pack and Planner evidence | `docs/code/Missions/M2-COCKPIT-UX/UX-333/` | [tasks.md](UX-333/tasks.md) |

## Source coverage allocation

| Issue #281 clauses | Architecture surface | Owning ACs | Allocation |
| --- | --- | --- | --- |
| Layers 1 and 2 | Browser health and human-facing controls | UX-281/AC-001, AC-002 | Allocated |
| Layer 3 | Cockpit overview, launcher and benchmark | UX-281/AC-003 | Allocated, server mutations exercised only offline |
| Layer 4 and acceptance criteria | Off-path verification client | UX-281/AC-004 | Allocated, deterministic rubric with artifacts for optional vision review |

| Issue #286 clauses | Architecture surface | Owning ACs | Allocation |
| --- | --- | --- | --- |
| 1 and 5 | Hardware selection and Roofline plots | UX-286/AC-001 | Allocated |
| 2 through 4 | Measured Bluezone receipts and profiler evidence | UX-286/AC-002 | Allocated |
| 6 and 7 | Active campaign observation and RSI metric labels | UX-286/AC-003 | Allocated |

| Issue #333 clauses | Architecture surface | Owning ACs | Allocation |
| --- | --- | --- | --- |
| Fresh authenticated launch, exact Q4/stock/seed and legal C-lane partition | Cockpit, Intent → Planner → Scheduler → paired Lab | UX-333/AC-001 through AC-003 | Allocated |

## Interface index

[UX-333-IF-001](UX-333/TASK.md#ux-333-if-001-r3) owns the fresh launch and cell identity. The audit and visual fixes use the existing Cockpit routes. UX-286 extends the Cockpit snapshot with optional telemetry from retained artifacts.

## System verification and unresolved inputs

[The native verification matrix](UX-281/tasks.md) records results, deployed findings and unfinished coverage. There are no changes to upstream source authority.

## Bluezone M2 release gate allocation

[UX-299](UX-299/TASK.md) owns the #299 gate linked to #248. It depends on protected M2, the #303 managed Bluezone wave and RSI receipt custody. The [native work and evidence](UX-299/tasks.md) record deployment and verification readiness.

#344 revises UX-299/AC-002 and AC-003 on draft #309 to bind the fixed Q4 matrix and the native evidence for each reported result.
