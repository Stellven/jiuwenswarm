# IFB-283 · Prompt cache retention

[Register](../TASKS.md) · [Spec](spec.md) · [Plan](plan.md) · [Tasks](tasks.md)

IFBench / Codex · revision 1 · `feat/283-ifbench-cache-retention`

## IFB-IF-283 r1

The existing run command owns engine lifecycle, audit records and telemetry.
A dedicated workload owns the synthetic prompts, ordered requests and comparison.
Use #119 client time, #88 sampled host memory and #141 exact token evidence.
Keep existing benchmark sets and engine policy unchanged.
