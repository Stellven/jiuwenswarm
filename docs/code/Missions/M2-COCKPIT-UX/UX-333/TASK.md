# UX-333 · Fresh measured Bluezone Q4 launch

| Field | Value |
| --- | --- |
| Task, revision and date | UX-333, revision 3, 2026-12-15 |
| Parent and executor | [M2-COCKPIT-UX](../TASKS.md), Codex |
| Source and outcome | [Issue #333](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/333), authenticated one-wave launch with accountable source and measurement custody |
| Canonical start | `3f4c70d38748e468ed0edfd356a4acf59c4f8593` |
| Public draft dependency | [#309](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/309) at `93b2a8a299c9124395ba817f3d286297e6d53faa` supplies the fixed Q4 model pack, source-only contract and graph checks, and separate release evidence contract |
| Architecture | [Factory integration](../../../../architecture/factory/INTEGRATION.md) and [feature amendment](../../../../architecture/factory/AMENDMENT.md) |
| Scope | Built-in Cockpit executor, approved CUDA decode builder, local prerequisite admission, original cells and paired Lab evidence. Revision 3 addresses the independent Intent, workload and mapped-library holds on `2be9e2aecaaf06913ce16b8ba4a36ea5e9c80f04`. Physical run and deployment acceptance remain paused. |

| Native record | Authority |
| --- | --- |
| [spec.md](spec.md) | Acceptance criteria |
| [plan.md](plan.md) | Runtime and browser design, setup and verification |
| [tasks.md](tasks.md) | Progress and observed evidence |

## UX-333-IF-001 r3

The writable operator Cockpit provides `POST /api/factory/cockpit/continuous-runs/fresh-bluezone`. The existing `POST /api/factory/cockpit/continuous-runs` accepts the same workload with explicit `weight_quant` or `kv_cache`, after the #309 release route gets its existing precedence. Both fresh entry points accept a plain-English `prompt` or `requirement` and the existing string or object C/D/R shape encodings. The fixed defaults are `bluezone-sm89`, `8x1x8`, one iteration, 64 deliveries, `Q4_K_M`, `f16` for K and V, and no carryover or previous winner.

The server authenticates and checks browser origin before allocating a wave. Invalid configuration or workload returns HTTP 400, missing or incorrect operator authentication on the operator app returns 401, and wrong-origin, unconfigured-write and read-only requests return 403. A successful response is the existing campaign envelope with a newly allocated ID and zero completed waves. The standard worker timeout and stop-after-current contract apply. A second start while a campaign is active is refused. Retrying after completion allocates a new campaign.

The worker archives each original one-based `[C,D,R]` coordinate, binds verified Planner delivery nodes to a batch's coordinates, and carries that mapping into source custody, native build and paired measurements. An unadmitted proof timeout may split its original coordinates, keeping the attempt IDs and both original slices. Partial delivery, missing paired results and duplicate source cannot satisfy the 64-cell completion check.

The operator can read same-wave batch, build and measurement receipts after failure or pause. Batch receipts record the task and plan before dispatch and checkpoint committed custody. The parent binds the exact compiled Intent YAML to the Planner graph and acceptance record retained by Scheduler admission. It verifies all original coordinates and each required workload and repeat for both devices at the applicable tiers. Partial measurements stay visible without entering winner selection or carryover. Fresh Lab receipts record the admitted app-local and CUDA `lib64` library digests and the file-backed executable and library mappings observed on each device.

## Dependencies and unresolved verification

The existing release gate retains its separate authentication, admission and status protocol. #331 and public #341 remain dependencies for any release/status evidence that cites their pending work. The fresh operator route uses its own admitted inputs and does not require either status receipt to accept a request. [The plan](plan.md) identifies the attachment point for the reviewed frozen-profile patch.
