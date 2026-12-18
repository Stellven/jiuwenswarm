# M2 Cockpit UX

## Identity and source baselines

| Field | Value |
| --- | --- |
| Program and objective | M2-COCKPIT-UX, browser verification for the existing Software Factory Cockpit |
| Register revision and date | 3, 2026-12-17 |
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
| [UX-328](UX-328/TASK.md) | Check the Planner runtime before a managed wave starts | Codex | Yes, [#328](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/328) | Built-in worker, Java and TLC | `UX-328/` | [tasks.md](UX-328/tasks.md) |
| [UX-329](UX-329/TASK.md) | Retain preadmission wave attempts and expose their outcomes in Cockpit | Codex | Yes, [#329](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/329) | Continuous runs, wave executor and retained archives | `UX-329/` | [tasks.md](UX-329/tasks.md) |
| [UX-333](UX-333/TASK.md) | Fresh Bluezone browser launch and deterministic replay | Codex | Yes, consolidated M2 request | UX-328, native Factory, Bluezone Lab | `UX-333/` | [tasks.md](UX-333/tasks.md) |
| [UX-476](UX-476/TASK.md) | Read RSI findings from a laptop and identify connectivity failures | Saurav | Yes, [#476](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/476) | Bluezone RSI, Windows launcher from #465 | UX-476/ | [tasks.md](UX-476/tasks.md) |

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

Issue #328 assigns worker qualification to UX-328/AC-001, Cockpit remediation to AC-002 and execution isolation to AC-003.

Issue #329 assigns lifecycle persistence to UX-329/AC-001, historical evidence to AC-002 and safe operator feedback to AC-003.

Issue #476 assigns the laptop walkthrough to UX-476/AC-001 and disconnected and fresh-root cases to AC-002 and AC-003. Its screenshot requirement covers all three.

## Interface index

[UX-476-IF-001](UX-476/TASK.md#ux-476-if-001) covers the published RSI read surface consumed by a laptop Cockpit.

[UX-329-IF-001](UX-329/TASK.md#ux-329-if-001) defines the optional history on continuous runs.

[UX-328-IF-001](UX-328/TASK.md#ux-328-if-001) defines launch rejections for unavailable proof tools.

The audit and visual fixes use the existing Cockpit routes. UX-286 extends the Cockpit snapshot with optional telemetry from retained artifacts.

## System verification and unresolved inputs

[The native verification matrix](UX-281/tasks.md) records results, deployed findings and unfinished coverage. There are no changes to upstream source authority.
