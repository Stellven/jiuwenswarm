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

| [UX-331](UX-331/TASK.md) | Joined completion receipts and verified starting points | Codex | Yes, Issue #331 | Factory custody and paired Lab | docs/code/Missions/M2-COCKPIT-UX/UX-331/ | [tasks.md](UX-331/tasks.md) |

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

| Issue #331 clauses | Architecture surface | Owning ACs | Allocation |
| --- | --- | --- | --- |
| Dispatch, native completion and historical evidence | Cockpit, Factory and Lab | UX-331/AC-001–003 | Allocated |

## Interface index

The audit and visual fixes use the existing Cockpit routes. UX-286 extends the Cockpit snapshot with optional telemetry from retained artifacts.

## System verification and unresolved inputs

[The native verification matrix](UX-281/tasks.md) records results, deployed findings and unfinished coverage. There are no changes to upstream source authority.
