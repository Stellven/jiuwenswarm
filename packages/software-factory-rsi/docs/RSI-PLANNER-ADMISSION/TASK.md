# RSI planner admission

[Issue 84](https://github.com/Stellven/jiuwenswarm/issues/84) covers the local graph correctness route in policy sections 4–7. RSI owns observation, the private proposer checkout and the investigation journal. Factory owns the immutable compiler bytes, active generation and run pin. The first source target is `jiuwenswarm/factory/plan_compile.py`.

[Acceptance criteria](../../specs/rsi-planner-admission/spec.md) · [Design](../../specs/rsi-planner-admission/plan.md) · [Verification](../../specs/rsi-planner-admission/tasks.md)

## Scheduler owner boundary (#122)

RSI-IF-SCHEDULER-CHANGE@r1 belongs to this task. RSI binds the original finding to a revision, the installed Scheduler hash and a cited node-ID replay. Factory owns the proposal and isolated verification of `scheduler.next_work`. The request cannot grant a planner activation, a CC repair, arbitrary code execution or installation of a Scheduler patch.

RSI-IF-SCHEDULER-CHANGE@r2 extends r1 for the Level 9 blinded pair. Recover the sealed planning input when M2 publishes the delivery binding at the selection path. Investigate an unresolved boundary against the same run, plan and source revision. Route one cited Host call to its enrolled task and node only if the executed capsule is responsible. Keep Scheduler admission separate from socket intake. No shared service, engine or Scheduler activation is authorized.

RSI-IF-SCHEDULER-CHANGE@r3 requires `plan_record_sha256` alongside the enrolled run, Git revision, Scheduler hash and cited replay in each request and trial receipt. Factory rechecks the recorded evidence before execution or reuse. Older receipts remain historical. Scheduler code runs only in isolated, non-activating trials.

## Standard case strategy handoff

The Granite case dispatcher reuses the verified owner finding and Scheduler route under RSI-IF-SCHEDULER-CHANGE@r3. Cached case results must pass the same receipt and native run checks as direct Scheduler retries. A Planner choice carries the exact native run and first-divergence finding into a pending Planner owner request. A proposed owner action cannot supply a destination, substitute an unrelated run, or activate a child in the running plan. The existing planner admission lane owns verification and future-plan activation.

RSI-IF-PLANNER-TRIAL@r1 extends the standard case route for an operator-enrolled `component.planner.planner_trial: true`. The case dispatcher supplies the immutable request and Planner finding, the native run and case IDs, a current authorization check and a metered proposer. The Planner owner replays a corrected defect and distinct control using the enrolled settings. A single bounded proposal may edit only the private compiler copy. Return the trial evidence and candidate digest for independent review. A missing enrollment preserves the inspection route. Missing evidence, expired authority and invalid or interrupted proposals cannot grant activation. A retry of the same request cannot spend a second proposal. Keep these receipts separate from admission and rollback. AC6 covers this change, and earlier inspection results do not establish it.
