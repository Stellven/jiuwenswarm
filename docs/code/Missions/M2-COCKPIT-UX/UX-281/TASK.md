# UX-281 · Cockpit browser verification

| Field | Value |
| --- | --- |
| TASK ID, revision and date | UX-281, revision 1, 2026-12-14 |
| Parent | [M2-COCKPIT-UX](../TASKS.md) |
| Executor | Codex |
| Source and outcome | [Issue #281](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/281), four-layer audit of the existing Cockpit and scoped fixes for demonstrated regressions |
| Scope | Browser health, semantic controls, offline submission and recovery, read-only Bluezone observations, screenshots and structured evidence. No service restart, deployment, or live run submission. |
| Architecture | [Sidecar test runner, components and trust boundaries](../../../../architecture/design-package/development-tools/sidecar/README.md). This task uses the existing browser surface and does not add a runtime dependency. |
| Checkout and base | `feat-281-ux-test-suite`, branch `feat/281-ux-first-ui-testing`, base `1d64520da` |
| Affected paths | `tests/factory/` and `jiuwenswarm/channels/web/frontend/src/features/factoryRuns/` |

## Spec Kit registry

| Artifact | Path | Authority |
| --- | --- | --- |
| Feature directory | `docs/code/Missions/M2-COCKPIT-UX/UX-281/` | Single native record |
| Specification | [spec.md](spec.md) | Acceptance |
| Plan | [plan.md](plan.md) | Blocks and verification |
| Tasks | [tasks.md](tasks.md) | Progress and evidence correspondence |
| Evidence | Sprint directory reported in [tasks.md](tasks.md) | Runtime results and artifacts |
| Supporting artifacts | None | N/A |

## Dependencies and agreements

The audit depends on a built SPA and Playwright Chromium for offline checks and the existing Bluezone Cockpit for read-only checks. It exercises the current Tailnet ASGI routes and the existing continuous-run request without changing either contract. The versioned report is a test artifact. No cross-module product agreement changes.

## Changes and unresolved decisions

No product source changes. Direct kernel-profile inspection remains limited by the Cockpit's available views.
