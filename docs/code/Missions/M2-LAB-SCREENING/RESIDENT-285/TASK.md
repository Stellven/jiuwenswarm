# RESIDENT-285 · One-load decode comparison

[Issue 285](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/285) extends the [Factory ABBA workflow](../../../../../jiuwenswarm/factory/ccs/methodology_ab/AB.md). The host admits a prebuilt Spark GB10 image and one GGUF. The Lab worker owns the process and queue lifetime. The Scheduler selects an advertised pair. The task covers screening only.

## RESIDENT-IF-001@r1

The optional Lab Client `ab_submit.resident_comparison` selects standard and flash attention under an operator-pinned `factory.resident-comparison` contract extension. The Manager seals the workload and execution identity into the existing Lab request. The worker emits per-visit NDJSON under that attempt. The Manager verifies the observed order, tokens, graph, timing and cleanup before returning screening evidence via `ab_result`. The normal independent benchmark remains the only acceptance route.

[Operator guide](../../../../../deploy/lab_agent/resident-decode.md) · [Acceptance](spec.md) · [Implementation and verification](plan.md) · [Work record](tasks.md)
