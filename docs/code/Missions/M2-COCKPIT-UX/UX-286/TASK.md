# UX-286 · Cockpit visual and data fixes

| Field | Value |
| --- | --- |
| TASK ID, revision and date | UX-286, revision 1, 2026-12-14 |
| Parent | [M2-COCKPIT-UX](../TASKS.md) |
| Executor | Codex |
| Source and outcome | [Issue #286](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/286) and the isolated worktree request |
| Scope | Both Roofline plots, Bluezone receipts and kernel profile, hardware strata, campaign status and browser verification |
| Architecture | Existing Cockpit snapshot and read-only preview. The [sidecar design](../../../../architecture/design-package/development-tools/sidecar/README.md) defines off-path verification. |
| Checkout and base | `fix/286-cockpit-visual-polish` from `869019e1a` |
| Affected paths | Cockpit frontend, Factory Cockpit adapter, shared receipt parser and focused tests |

## Spec Kit registry

| Artifact | Path | Authority |
| --- | --- | --- |
| Feature directory | `docs/code/Missions/M2-COCKPIT-UX/UX-286/` | Single native record |
| Specification | [spec.md](spec.md) | Acceptance |
| Plan | [plan.md](plan.md) | Blocks and verification |
| Tasks | [tasks.md](tasks.md) | Progress and evidence correspondence |
| Evidence | Preview screenshots and command outcomes in [tasks.md](tasks.md) | Observed results |
| Supporting artifacts | N/A | Existing receipt schemas |

## Dependencies and agreements

The UI consumes the existing Cockpit snapshot. The adapter reads retained `factory.kernel-profile/1` and `factory.continuous-run/1` receipts. Observed campaigns expose status and phase through the existing continuous-run payload. Their execution and controls belong to the originating controller.

## Changes and unresolved decisions

Historical Runs 5.40–5.49 have null peak VRAM in the retained producer outputs. Their measured memory series requires original per-card measurements.
