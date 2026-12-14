# QUALITY-228 Held-out quality certification

The Lab and IFBench owners pin the higher-precision reference, task panel, corpus and acceptance thresholds. Factory quality certification validates evidence from independently admitted candidate and reference releases. The Scheduler owns carryover. The engineering report projects verified results.

The [specification](spec.md), [implementation plan](plan.md) and [work record](tasks.md) define the local scope and verification. The [Lab operator instructions](../../../../../deploy/lab_agent/held-out-quality.md) describe the input and output formats.

`QUALITY-IF-001@r1` requires two Manager-validated reports whose admitted contracts pin the same plan and distinct arm roles. Each report includes one arm's verified quality evidence. The supplemental receipt seals the plan and raw pair. The reserved candidate-task observation associates its digest with sealed choices and the original Lab report references. Certification is idempotent for the same receipts. Invalid evidence or an inconclusive result blocks quality-required carryover.
