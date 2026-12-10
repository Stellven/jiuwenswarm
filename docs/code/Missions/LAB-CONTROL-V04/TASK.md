# LAB-CONTROL-V04

Executor: Codex, at the user's explicit Step 1 request. One feature directory:
[`specs/lab-control-v04`](../../../../specs/lab-control-v04/spec.md).
Scope: additive local control package and offline integration tests on a clean
branch from latest origin/M2. No existing core/capsule changes, commits, pushes,
PRs, benchmark merge, UI, heavy storage dependency, or Spark execution.

## Owned interfaces, revision 1

| ID | Provider → consumer | Contract and failure behavior |
|---|---|---|
| LAB-IF-001 | Scheduler → LabControl | `CodeReadySignal`: task/node/team, pinned source and contract refs, idem_key. Local Python/JSON; ack/error. Freeze the specified Git commit from shared roots. No Scheduler package shipment. |
| LAB-IF-002 | RSI ↔ LabControl | `LoopTestRequest` purposes and catalog IDs, telemetry/T3 policy/budget/baseline; `CandidateLifecycleSignal` keep/promote/discard; `LabFeedback` four verdict dimensions, deltas, telemetry, SHA refs. Conflicting idempotency keys reject. No implicit promotion. |
| LAB-IF-003 | LabControl ↔ LabAgent | Existing LabManager compose/send/status/cancel/ask/reply/report and original release/package/report schemas. Sealed plan extension + SHA-attached control evidence; typed teardown/gc_image JSON in question/answer. Explicit matched ACK before lease release. |

Field definitions and executable validation are in `lab_control/interfaces.py`;
plan/evidence/directive bindings are documented in the package README. Local
errors are synchronous. Transport retry reuses sealed identity. There is no
new network protocol or cross-module host patch in Step 1. Rev1 is provisional
pending Muk/Saurav field-name and deployment agreement.

Change record: 2026-11-30, initial additive implementation against design v0.4.

2026-12-01 integration follow-up for LAB-IF-003. The host can supply the optional
`spark_plan` argument to `LabControl.submit` for the Spark Agent. This plan
enters the sealed task, package identity and submission idempotency check.
The first connected profile covers the registered single-arm CPU infrastructure
probe under `fast_screening`. The Agent returns native evidence, the v0.4
control sidecar and a journal-backed teardown answer. The existing custody
receipt binds the stored control evidence. [Run the joined fixture](../../../../deploy/lab_agent/factory.md#test-the-lab-manager-v04-branch-with-the-spark-agent).

For LAB-IF-003, an exact teardown question can also receive a verified
`not_started` answer for a terminal request, or an `uncertain` answer when
Spark cannot establish cleanup. The latter keeps the run reservation in
quarantine until the host verifies recovery of that physical target.

The December 9 follow-up adds single-machine `x86-64-cpu` compiled delivery
and paired command execution to LAB-IF-003. The candidate is bound to the
sealed executable SHA-256 and the stock binary to the paired contract's
stock identity. The same report carries smoke and warmed evidence, with
native memory measured at the process RSS high-water mark.

The v0.4 browser fixture starts two CPU probe requests and displays selected
fields from LAB-IF-003. It verifies the Manager's stored attachments and custody
before publishing the receipt fields to the browser.

The same bounded CPU screening qualification accepts an operator-selected
real Docker image and the physical supervisor lock. Both execution modes
verify the Manager's stored attachments. On LAB-IF-003, delivery records a
terminal failure for missing or damaged sealed output, retries temporary
journal contention and preserves factory-compatible ratios for native model
scores. Verification of completed sample reports includes the repeats in the
sealed plan. The model-score mapping applies to the ordinary factory mailbox.

Spark collection verifies HTTP attachment bytes before immutable registration and can retry an interrupted transfer under the original lease. [Transport and scoring verification](../../../../specs/lab-control-v04/tasks.md#repeated-transport-docker-and-scoring-verification).

The ordinary model mailbox uses strict integer workload and token fields when verifying native llama-benchy measurements. [December 2 verification](../../../../specs/lab-control-v04/tasks.md#december-2-pre-pr-checks).

When an individual model case cannot produce a score, the Agent retains its
raw output and returns its reason in the native report and the factory
report's `not_run` entry. The Manager-side Spark receipt verifier uses the
same projection as the Agent. Deploy them together when updating this path.

Control acceptance requires explicit telemetry, failure class and readiness.
An empty retry stays in Lab history. Historical screening uses the latest
eligible measured baseline for the pinned version.

For LAB-IF-003, the Manager retains the Spark lease when the received
evidence cannot establish cleanup. The trusted host can reconcile that
specific lease after verifying physical readiness. An invalid report
remains ineligible for baseline measurements. For LAB-IF-002, the first
verified image binds the source version across Manager restarts.
