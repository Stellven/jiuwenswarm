# LAB-304 · Model-aware Lab dispatch

[Register](../TASKS.md) · [Spec](spec.md) · [Plan](plan.md) · [Evidence](tasks.md)

Lab / Codex · revision 1 · 2026-12-15 · `feat/304-lab-model-routing`

## LAB-IF-304 r1

Factory pins the target profile and the model manifest. The Manager checks
enrolled target capabilities and returns typed routing errors before dispatch.
Workers retain the existing blob verification and device leases. A worker
advertisement cannot replace exact runtime input verification.
