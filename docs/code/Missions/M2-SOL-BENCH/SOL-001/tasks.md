# Tasks — SOL-001
TASK: [SOL-001](TASK.md); spec/plan revision 3.
Feature: `docs/code/Missions/M2-SOL-BENCH/SOL-001/`.

## Work
- [x] T001 Register scope; fetch current M2 and create/push requested branch.
- [x] T002 Implement runner B01 and focused V01 checks.
- [x] T003 Implement Manager/Agent B02 and V02 checks.
- [x] T004 Prepare isolated GPU environment and real sample assets.
- [x] T005 Run V03 across PC and Spark, retain returned report and Discord receipt.
- [x] T006 Review the final diff and prepare verified code, tests and usage documentation for branch publication.

## Acceptance and evidence
| AC | Blocks/IF | Work/checks | Result | Evidence/candidate |
| --- | --- | --- | --- | --- |
| AC-001 | B01/B02, SOL-IF-001@r1 | T002/T003, V01/V02 | PASS | Local `evidence/2026-12-10.md` |
| AC-002 | B01/B03 | T002/T004/T005, V01/V03 | PASS | Local `evidence/2026-12-10.md` |
| AC-003 | B02/B03 | T003/T005, V02/V03 | PASS | Local `evidence/2026-12-10.md` |
| AC-004 | B03 | T005, V03 | PASS | Local `evidence/2026-12-10.md` |

## Dependency order and current conclusion
B01/B02 proceed in parallel after interface agreement; B03 requires both plus
verified runtime and destination. Base `0f66958132a4cdc63dd1787fb0bfbbe273e696e6`.
Conclusion: VERIFIED for AC-001–004: 115 relevant checks and the real cross-host
journey passed. Publication is recorded by this branch Git history. Core source
digests match deployed bytes; qualifier readback changes were separately exercised
against the same persisted report without re-running the GPU or sending again.

## Evidence invalidation
Initial registration. Future code changes invalidate only affected checks and
must retain previous observations without relabelling them as final acceptance.

## Verified qualification summary
The connected run used a real Qwen2.5-1.5B Q8_0 model request (12 tokens) and
official RMSNorm h4096 sample workloads with batch sizes 7 and 1. Both SOL
workloads passed, measuring 0.0038075 and 0.003872 ms on GB10. Eight measurements,
including two SOL rows, were stored. Real Discord POST returned 200; a separate
GET confirmed the same message and its Markdown attachment. Temporary services
were stopped and the GPU returned to idle.

115 relevant Linux checks passed with no failures/skips. The core integration
source bytes match those used in the real run. The qualifier's subsequent
User-Agent/resume fix was verified against that same persisted report without
repeating GPU work or sending again. Installed SOL source matched the pinned
upstream checkout in all 30 Python files.

The tested candidate is based on M2 `0f669581`; deployed archive SHA256:
`8d4cfc3bf7ffcda4e386fdb1a984d61729aea430de0244063157d4d5fb16f149`.
Report SHA256: `380854dd0bd5d5422e0245974dbf1d8de4c7c7369ef7d512bc4099ba8951409e`.
Detailed run records, dependency snapshots and raw logs remain in this feature's
local `evidence/` directory, intentionally excluded from Git by repository policy.
This is a sample-kernel integration qualification, not an engine optimization,
full SOL suite result or official B200 score.

## Revision 2 report-content follow-up
- [x] T007 Record the user-requested model/engine/hardware and test coverage scope.
- [x] T008 Implement shared evidence-based context and normal/fallback/Discord views.
- [x] T009 Run V04 and fresh V03 with message and attachment readback.
- [x] T010 Publish the verified changes on M2-SOL-Bench.

AC-005: PASS. Final Linux report/context/notification regressions: **145 passed
in 20.87s**, no skips. The initial expanded checks exposed missing fixture loading,
the omitted native Lab Agent dependency and rfc8785 in the isolated test setup;
those prerequisites were restored before the successful final run.

Fresh real request `labreq-5685772f5c0384915ea1b113` completed inference and both
SOL workloads. The ordinary Manager outbox automatically sent Discord message
`1580619658346631173` (HTTP 200); GET readback verified the model and engine IDs,
NVIDIA GB10, RMSNorm definition, both workload UUIDs and batch sizes in the Embed
and the downloaded Markdown. The full Markdown includes setup and the retained
mailbox message ID, so this did not merely verify the fallback renderer.

Report SHA-256: `71e0e17c425c41910a9ebe857e190ee3d2aa3196b11597fd608786eb1055286d`.
Updated-code archive SHA-256:
`314227b0d9af57ec5bfb31ed1cde10d9bb8371bc22a1cb8f39c70fb274a2816d`.
Local details: `evidence/2026-12-10-report-context.md`. Production Manager PID
remained 1314845; the test Manager and mailbox were stopped and GPU was idle.
The report notification was automatic, not a CLI resend. No RSI handoff was
asserted or exercised. Raw report bytes and existing notification deduplication
remain unchanged. These observations supersede only the report-rendering checks
affected by revision 2; earlier core SOL evidence remains historical evidence.

## Revision 3 work in progress
- [x] T011 Register the user's combined Scheduler qualification scope.
- [x] T012 Implement explicit grouping, IFBench/SOL composition and truthful coverage.
- [x] T013 Verify selected tools, sealed engine/model identity and isolated runtime.
- [x] T014 Run focused V05 and report regressions.
- [x] T015 Run real Scheduler V06 through report/Discord and retain evidence.
AC-006/007: IN_PROGRESS, not yet accepted. Linux Manager/report suites: 162 passed
in 26.80s; IFBench suites: 339 passed in 17.88s, no skips. Real attempt 01
reached Scheduler admission but Actor release timed out while hashing the 94GB
pack inside the capsule. It published no request and ran no GPU work. Attempt
02 uses the existing manifest/root intake with the retained release digests;
this avoids producer-side rehashing, preserving receiver verification. A new
real Scheduler/Actor dispatch is running in an isolated Factory home. Prior
SOL-only results remain historical and do not establish combined acceptance.
No production service update or M2 merge.

## Revision3 final verification
AC-006/007: PASS for the requested evaluation/report pipeline, not model quality.
Actual attempt05 Scheduler/Actor delivery, remote GPU evaluation, Manager
collection and automatic Discord delivery/readback all completed. All seven
tool families, eleven measurements and five checks are present; not_run is empty.
The experimental quality verdict is correctly FAIL: two of seven selected
quality requests were truncated, exceeding the unchanged zero-percent limit.
Four other checks passed. Failed quality is a valid report, not a reason to
remove benchmarks or rerun until green. No further GPU evaluation was launched
after attempt05; subsequent work only retained evidence and stopped test services.

Request labreq-069fd585b4d3c46e0ac7cb6d; Discord message1580653949373907105.
Report SHA f29714d8de9b286c9649deb7068e344dda63d915e1056efa32aa3a034232de27.
Linux verification:394 IFBench tests passed in20.66s and166 unchanged
Manager/report tests passed in26.19s. The isolated Manager exited and test
mailbox PID1579387 stopped; GPU idle, production15175 healthy and Manager
PID1314845 unchanged. No commit, push or M2 merge performed for revision3.
Full history and candidate digests: evidence/2026-12-10-combined.md.
