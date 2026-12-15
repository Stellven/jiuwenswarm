# UX-333 · Unattended Bluezone launch and replay

[Register](../TASKS.md) · Revision 2 · 2026-12-15 · Executor Codex

The consolidated M2 request uses `a7338e3ce` as its source baseline and ports the relevant deltas from PRs #307, #371 and #370. UX-333 owns the writable Cockpit launch, current-campaign readback and offline and paid browser journeys. UX-328 supplies Java and TLC checks. The existing Intent target, Lab routing and screening, IFBench, and Cockpit benchmark provenance remain the authoritative implementation dependencies.

[Acceptance](spec.md) · [Implementation and verification](plan.md) · [Progress and evidence](tasks.md)

## UX-333-IF-001

The fresh launcher submits one stock-seeded wave to `POST /api/factory/cockpit/continuous-runs/fresh-bluezone`. The request pins `bluezone-sm89`, Q4_K_M weights, f16 KV, no parent carryover, and a delivery count equal to the shape product. Supported shapes are `4x1x4` and `2x1x1`. The existing operator authorization applies. Failed admission leaves no campaign. The shared reviewer rejection uses the same structured diagnostic in the POST response and the status response's optional `blocker` field. Completed waves expose the SHA-256 of their own `lab-report.json` through the campaign response. Clients read that exact campaign and artifact after refresh. A failed worker carries its own diagnostic.
