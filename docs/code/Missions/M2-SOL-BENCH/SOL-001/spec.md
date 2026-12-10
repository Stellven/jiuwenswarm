# Specification — SOL-001
TASK: [SOL-001](TASK.md); parent: [register](../TASKS.md).
Revision 3, 2026-12-10; branch `M2-SOL-Bench`; status: specified, not verified.
Input: user-authorized minimal real Lab journey, existing Factory handoff contracts.

## User scenario and edge cases
An authenticated submitter supplies a real inference experiment plus a small
kernel solution. Manager seals and dispatches it; Agent performs inference and
then the official SOL evaluation; Manager retains evidence and notifies Discord.
Malformed/oversized source, missing evaluator, failed correctness, timeout and
missing/inconsistent traces produce truthful failures, not fabricated measurements.
Absent optional SOL preserves existing behavior.

## Requirements and measurable outcomes
| AC | Requirement/source | Observable result | Verification |
| --- | --- | --- | --- |
| AC-001 | Optional bounded input and sealed transfer | Validate at intake and Agent; identical input digest reaches report; existing requests unchanged | V01/V02 |
| AC-002 | Real official evaluator | Correctness/positive finite latency come from matching official workload traces; no fabricated B200 scores; failure evidence retained | V01/V03 |
| AC-003 | Real connected Lab journey | Authenticated HTTP submission, Manager package, remote LabAgent execution, returned valid report and stored matching attachments | V02/V03 |
| AC-004 | Actual Discord report | Normal notifier sends final report to configured Discord and retains accepted message receipt; no mock counts as live delivery | V03 |

## Scope and assumptions
One problem, one or two small workloads; one short real model request.
Kernel and model measurements remain distinct. Sample solution provenance must
be explicit; exercising a sample does not establish generated-engine optimization.
Agreement: [SOL-IF-001@r1](TASK.md#interface-sol-if-001r1).
No model-provider API is required. Existing local model assets may be reused.
This task owns system verification only for the requested Lab path.

## Added acceptance at revision 2
| AC | Requirement/source | Observable result | Verification |
| --- | --- | --- | --- |
| AC-005 | User follow-up: identify subject and tests in every readable report | Discord and Markdown show model/engine/hardware and benchmark/case coverage from retained evidence; unknowns explicit; no requested-only test labeled executed; source artifacts unchanged | V04/V03 |

## Revision 3 acceptance
| AC | Requirement/source | Observable result | Verification |
| --- | --- | --- | --- |
| AC-006 | User: real Scheduler delivery and combined small evaluations | Actual Scheduler/Actor receipts bind the sealed engine/model and explicit benchmark/profiling plan to the same Agent request; existing benchmarks plus SOL run and retain per-tool evidence | V05/V06 |
| AC-007 | User: complete report automatically reaches Discord | Returned report and downloaded Discord Markdown identify each requested benchmark, sample size, actual execution status/results, separate profiling and subject identities; missing evidence cannot pass | V04/V06 |
The selected existing core includes real llama-benchy, GSM8K (3 questions), RULER
(2 cases), infer-check (1 prompt twice), token probabilities where supported, and
Nsight Systems in a separate pass, plus the two accepted SOL workloads. Small
sample correctness scores remain measurements, not claims of model-wide quality.

## Revision 4 acceptance
| AC | Requirement | Observable result | Verification |
| --- | --- | --- | --- |
| AC-008 | Authenticated native forwarding on #201 | factory.lab-loop request persists a destination-bound intent, queues and sends; absent/false/non-boolean authority is rejected; restart and standalone collection deduplicate; skips stay explicit and retryable | V07 |
| AC-009 | #193 compatibility and accurate presentation | IFBench/SOL draft grouping coexists with compiled package-v2 pins, Actor/request/node binding; aggregate zero_truncation_gate reports its actual result without implying missing execution | V07 |
