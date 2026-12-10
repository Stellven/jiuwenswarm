# ENG-001 Factory engineering report and CI

## Identity

| Field | Value |
| --- | --- |
| Task ID, revision and date | ENG-001, revision 1, 2026-12-10 |
| Parent | [TASKS](../TASKS.md) |
| Executor | Codex |
| Requested outcome | User request of 2026-12-10 for the offline Factory visualizer, specified M2 CI suite and Bluezone receipt |
| Scope | Read Factory IR and Lab measurements, render HTML and Markdown, run the focused suite and smoke, and commit locally. Frontend and runtime changes excluded. |
| Source | User request §§ 1–3 and Factory hand-offs § 2–6 in the [registered architecture source](../TASKS.md) |
| Branch and base | `feat/eng-matrix-visualizer-ci` from M2 `845ab4a0bfb3d4453bb5cf16d6c1e4a63daf690b` |
| Affected paths | `jiuwenswarm/factory/engineering_report.py`, `tests/factory/test_engineering_report.py`, `.github/workflows/factory-ci.yml` and this task registration |

## Spec Kit registry

| Artifact | Registered location | Authority |
| --- | --- | --- |
| Feature directory | This ENG-001 directory | Sole feature directory |
| Specification | [spec.md](spec.md) | Acceptance |
| Plan | [plan.md](plan.md) | Technical design and verification procedures |
| Tasks | [tasks.md](tasks.md) | Progress and evidence correspondence |
| Evidence | `/home/tcpuser01/studio-runs/eng-viz-pr/` | User-selected destination for smoke outputs and receipt |
| Supporting artifacts | None | No separate schemas or handoff |

## Dependencies and agreements

Existing Factory Planner, Scheduler and Lab formats provide the inputs. Python 3.12 is required by the CI job. The named Bluezone directories are required only for live smoke verification. ENG-001 owns no shared runtime agreement. The local API and CLI read named directories and write named report files. There is no service timeout or retry protocol.

## Changes and unresolved inputs

No material source changes. TLC verification and active-weight traffic may be absent in older producer exports. The renderer carries through reported status and accepts optional traffic estimates for the roofline calculation.
