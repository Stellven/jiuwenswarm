# M2 Factory engineering report

## Identity and source baselines

| Field | Value |
| --- | --- |
| Program ID and objective | M2-ENGINEERING-REPORT. Visualize retained Factory and Lab evidence and run the focused M2 CI suite. |
| Register revision and date | 1, 2026-12-10 |
| Program coordinator | Codex |
| PRD | N/A for this reporting and CI task. The user request of 2026-12-10 owns scope. |
| Architecture | `docs/architecture/factory/INTEGRATION.md` at M2 `845ab4a0bfb3d4453bb5cf16d6c1e4a63daf690b`. SHA-256 `05674d2d6c78f16175c012643d383d75f483bd56300fed5aadfb8447a7a1f451`. |
| Scope | Offline reports, focused CI, and Bluezone smoke. Existing product behavior and frontend excluded. |
| System verification | [ENG-001](ENG-001/TASK.md) covers the bounded reporting journey. |
| Integrated candidate | Feature commit identified in the requested Bluezone receipt. |

## Task register and dependencies

| Task | Outcome | Executor | Required | Prerequisites | Native directory | Progress |
| --- | --- | --- | --- | --- | --- | --- |
| [ENG-001](ENG-001/TASK.md) | Offline report and Factory CI | Codex | Yes | Existing Factory artifacts, Bluezone, Python 3.12 | ENG-001/ | [Tasks and evidence](ENG-001/tasks.md) |

## Source coverage

| Source locator | Architecture locator | Owner | Allocation |
| --- | --- | --- | --- |
| User request §§ 1 and 3 | Factory hand-offs § 2–6, Planner through Lab | ENG-001/AC-001–002 | API, CLI, diagrams, pruning, matrix, KPI and chart coverage |
| User request §§ 2 and 3 | N/A for local/CI verification | ENG-001/AC-003 | Exact test selection, M2 workflow, smoke and commit receipt |

## Interface index

No new runtime interface. The report consumes the existing producer formats and leaves them intact.

## Verification and open inputs

The [plan](ENG-001/plan.md) defines the checks for the local and Bluezone reporting journey. The [tasks](ENG-001/tasks.md) identify the result and evidence. Product-wide verification remains outside this task. The historical live wave directories lack TLC receipts and active-weight traffic records. The report exposes missing proof and the smoke supplies explicitly labeled weight estimates.
