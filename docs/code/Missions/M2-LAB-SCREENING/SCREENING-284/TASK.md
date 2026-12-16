# SCREENING-284 · Reusable decode correctness screen

[Issue #284](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/284) assigns the Lab Manager a bounded correctness decision before benchmark admission. The Lab Agent executes it. The Scheduler consumes the verified receipt. This task reuses the [SCREENING-226](../SCREENING-226/TASK.md) paired Stage 1 adapter. Its initial target is llama.cpp on Spark GB10 with prebuilt OCI images. Resident execution, draft-model numerical policies and performance acceptance stay outside this version.

## SCREENING-IF-002@r1

The contract opts in under `factory.lab-control.decode_screen` with version `llama-greedy-v1` and a positive integer command budget in seconds. The existing format-2 Lab Client requests `fast_screening`. The Manager seals a live stock arm, a candidate arm, the exact greedy workload and the mandatory catalog checks. The Agent returns the Stage 1 trace, per-arm logs and timing through the existing mailbox. Only a verified `screening_pass` can shortlist a candidate. LabControl retains the existing independent acceptance and promotion requirements.

See the [operator instructions](../../../../../deploy/lab_agent/README.md#short-decode-screen-on-spark-gb10), [acceptance criteria](spec.md), [implementation plan](plan.md) and [work record](tasks.md).
