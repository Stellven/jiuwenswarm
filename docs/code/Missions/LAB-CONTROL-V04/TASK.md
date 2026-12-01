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
