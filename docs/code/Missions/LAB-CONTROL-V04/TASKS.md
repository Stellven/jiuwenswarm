# Lab control v0.4 task register

Source allocation: user Step 1 implementation request (2026-11-30), workspace
`report/LAB-MANAGER-DESIGN-v0.4.md` §§3–7, `HANDOFF.md` §0.0, and M2 delivery
interfaces at upstream `2442555`. All Step 1 clauses are allocated to
[LAB-CONTROL-V04](TASK.md). There are no dependencies on completion of unrelated
M1 tasks. `Benchmark-M2@de22c50` is a read-only Step 2 compatibility reference.

Interface ownership: LAB-IF-001@r1 (Scheduler), LAB-IF-002@r1 (RSI),
LAB-IF-003@r1 (Agent extension channel); definitions are owned by TASK.md.
Step 2 deployment, Muse thresholds, final storage and owner sign-off remain
PENDING_SOURCE. Current progress and verification are in the native tasks file.

The local Spark Agent screening connection now exercises LAB-IF-003 using
both working-tree components and the existing HTTP mailbox. Its CPU
infrastructure fixture and limits are recorded in the [verification record](../../../../specs/lab-control-v04/tasks.md#spark-agent-connection).
LAB-IF-003 also covers terminal requests without native admission and run-bound
operator recovery after uncertain cleanup.
The browser entry point runs that same local two-request fixture and displays the
two receipts, attachment hashes and target states. [Run instructions](../../../../deploy/lab_agent/factory.md#test-the-lab-manager-v04-branch-with-the-spark-agent).
The same v0.4 probe has an explicit real-Docker qualification command. The
current verification covers delivery failures, sample completeness and Docker
cleanup recovery. Physical Docker and cross-host execution remain open.

The additional checks cover a damaged download cache, interrupted delivery, exact container identity, partial exports and metric-specific scoring. [Verification record](../../../../specs/lab-control-v04/tasks.md#repeated-transport-docker-and-scoring-verification).

The [December 2 checks](../../../../specs/lab-control-v04/tasks.md#december-2-pre-pr-checks) cover malformed benchmark records, randomized model results and the current physical Docker qualification status.

PR 32 review items 2–4 cover mailbox failure handling, case errors and Docker
access diagnostics. [Regression checks](../../../../specs/lab-control-v04/tasks.md#pr-32-review-fixes).

The [M2 merge validation](../../../../specs/lab-control-v04/tasks.md#pr-32-merge-validation-against-m2)
covers baseline selection after a partial retry, evidence budgets and the
Manager's receipt checks for successful artifact-only model cases.

[Recovery and image identity checks](../../../../specs/lab-control-v04/tasks.md#rejected-reports-and-image-identity-after-restart)
cover invalid Spark reports, trusted cleanup reconciliation and the image
binding used to validate a later run of the same version.

The December 9 single-machine x86-64 Lab request extends LAB-IF-003 with
native execution of a retained Scheduler build through compiled package
custody and the shared paired verification flow.
