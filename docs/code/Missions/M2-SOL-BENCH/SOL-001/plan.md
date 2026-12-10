# Plan — SOL-001
TASK: [SOL-001](TASK.md); [spec](spec.md), revision 1, 2026-12-10.
Branch `M2-SOL-Bench`; existing M2 Factory package/mailbox/report contracts.

## Summary and technical context
Use an optional sealed inline kernel request and a standard-library wrapper
around a pinned official SOL CLI. The host chooses its Python environment;
the request never installs packages. Execute SOL after engine teardown to avoid
GPU contention. Retain native traces and project per-workload rows into the
existing report/index. Use existing Discord notification flow.
Python 3.12 on Linux/aarch64 GB10; local focused tests need no GPU.

## Constitution and structure
TASKS/TASK/native linkage and unique AC/interface ownership are preserved.
No production PRD or protocol version changes. Candidate fingerprints, exact
commands, pass/fail and limits belong in evidence; never infer live acceptance.

## Blocks and dependencies
| Block | Responsibility | ACs | Files/dependencies |
| --- | --- | --- | --- |
| B01 | Validation, bounded CLI execution, official trace parsing | AC-001/002 | deploy/lab_agent/sol_execbench.py; official SOL runtime |
| B02 | Intake, sealed tests, report/metrics attachments | AC-001/003 | lab_loop_manager.py, spark_command_adapter.py; B01 |
| B03 | Real cross-host qualification and Discord | AC-002/003/004 | qualification utility, existing mailbox/Agent/notifier; B01/B02 |

## Interfaces and decisions
See [SOL-IF-001@r1](TASK.md#interface-sol-if-001r1). Inline bounded source uses
existing package custody and avoids a new file-transfer protocol. SOL outputs
remain a separate benchmark, not profiling or an inference-speed proxy.
Runtime setup occurs explicitly in a dedicated environment before submission.

## Verification design
| Check | Level | Expected result | Procedure / prerequisites |
| --- | --- | --- | --- |
| V01 | Block | Valid/invalid inputs, incomplete/incorrect traces, timeout and disabled-host behavior truthful | Focused runner pytest, CPU fixtures explicitly marked |
| V02 | Boundary | Manager/adapter report agreement, failure visibility, old request behavior | Focused integration pytest and existing adapter/notification regressions |
| V03 | System | AC-002/003/004 real | Idle GPU; pinned official evaluator; existing small model; real Manager on PC and Agent on Spark; submit over authenticated HTTP, inspect returned bytes and Discord receipt |

## System candidate and journey
Stage this branch in isolated directories on PC/Spark. Keep active production
services unchanged. Submit → Manager seals/routes → Agent fetches → real inference
and SOL → uploads → Manager validates/stores → existing notifier → Discord.
Capture source tree identity, official revision, GPU/runtime, request/report/input
digests and notification receipt. CPU mocks cannot satisfy V03.

## Unresolved runtime prerequisites
GB10 dependency compatibility and Discord configuration are checked during setup;
blocked checks remain BLOCKED while independent work continues.
