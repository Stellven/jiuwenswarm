# Plan — SOL-001
TASK: [SOL-001](TASK.md); [spec](spec.md), revision 2, 2026-12-10.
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

## Revision 2 implementation and verification
B04 extracts a safe shared display context from sealed contracts and retained
attachments (`lab_report_context.py`). Discord uses the same context as the
normal and fallback Markdown renderers. Restore the stored mailbox message ID
so complete reports do not silently fall back to the minimal renderer.
V04: targeted context and Store-to-webhook checks plus existing report/notification
regressions; verify subject/case provenance, incomplete evidence, redaction,
rendering limits and unchanged deduplication. V03: one new tiny real GPU request
through the updated test Manager, automatic Discord delivery, and GET verification
of the message and Markdown contents. Existing production services remain intact.

## Revision 3 design and checks
B05: preserve explicit benchmark test grouping in native LabManager drafting;
compose existing IFBench execution and standalone SOL within one report, pin
configuration, run profiling separately, and retain raw evidence and identity.
B06: isolated real Scheduler/Actor -> LabManager -> remote Agent -> collected
report -> ordinary Discord outbox. Existing model endpoints may run Scheduler
and Actor; scripted/mock decisions cannot satisfy this live check.
V05: focused grouping, combined adapter, failure visibility and identity checks.
V06: actual Scheduler tool receipts and artifact/subject hashes, remote GPU tool
outputs, Manager validation, Discord accepted receipt plus content GET readback.
Prior V03 proves only the bounded SOL path; it cannot substitute for V06.


Revision3 real-result compatibility: performance policy can separately pin
`prompt_tokens` (official tool input) and optional `rendered_prompt_tokens`
(actual server usage after template rendering). Both are shown in the report;
rendered count is exact and does not inherit a logical-token tolerance. Nsight
acceptance follows the analyzer's per-request prefill/decode window protocol and
retains independent CUDA/clock/timing/comparability checks.

## Revision 4 verification (V07)
Run affected IFBench/SOL, Manager, report, Discord/outbox, compiled delivery and
request binding tests on the latest M2 integration in a local Linux CPU container.
Use Git-exported files (LF blobs) so byte-pinned JSON fixture hashes match Linux.
The container has no external network and no GPU. HTTP E2E uses actual loopback
Manager/mailbox/webhook servers with synthetic reports, real Bearer admission,
Manager and standalone collector restart, persisted intent and one-send assertions.
Hardware readiness and measurements are fixtures; this proves transport and
recovery, not GPU performance or real Discord delivery. Keep attempt-05 GPU
evidence separately historical, including the unchanged failed truncation gate.
Compiled archive drafting retains #193's independently sealed tests; it does not
translate v1 IFBench/SOL tests into a new compiled package-v2 execution path.
