# WAVE-FILTER · Specification

[TASK](TASK.md) · [Parent register](../TASKS.md) · r1 / 2026-12-15 · `feat/improve-filtering-and-ccs`

## User scenarios and edge cases

A Scheduler selecting a small C/D/R wave needs fresh, varied candidates and an admissible anchor. A Checker verifying a source citation needs a clear diagnostic and a verdict bound to the actual checkout. Older attempt data may lack a measured gain or profile. Source evidence may use the legacy `commit` field.

## Functional requirements and success criteria

| AC | Source | Expected result | Verification |
| --- | --- | --- | --- |
| AC-001 | Mission §1 | Suppress exact failed and measured zero-gain combinations in matching scope. Reopen aligned performance attempts when the measured bottleneck changes. Rank for the measured bottleneck and retain compute diversity under a tight budget. Preserve controls, hard negative rules and width-one dimensions. Account for the runtime reserve for explicitly full-resident packs with known sizes. | Block and boundary V01 |
| AC-002 | Mission §§2–3 | Load Factory capsule declarations and smoke-test native entrypoints. Verify source pins and both citation forms through the supported entrypoints. Reject inconsistent or dirty source claims and duplicate wave deliveries. Pass the requested test selection. | Boundary V01 and V02 |

The scope is local Factory selection and checking. Model identifiers come from callers and there is no model allowlist in this feature. Live timing and Lab rollout are outside the acceptance criteria. The existing screening journey consumes the selected wave.
