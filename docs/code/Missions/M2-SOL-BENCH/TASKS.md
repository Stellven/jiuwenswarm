# M2-SOL-BENCH task register

## Identity and source baselines
Revision 2, 2026-12-10. Coordinator/executor: Codex at Pengyu's request.
Source: user request in this chat to branch from M2, add a very small real
SOL-ExecBench evaluation to the Manager/Agent path, and verify a Discord report.
This bounded feature does not change the master PRD or claim whole-M2 acceptance.
Architecture: `docs/architecture/factory/INTEGRATION.md`, “Lab manager → lab agent → back”,
at M2 `0f66958132a4cdc63dd1787fb0bfbbe273e696e6`, SHA256 `e86154e65871774e7eda7b935121e30932ec74047b7816511012652b2de321c6`.
Branch: `M2-SOL-Bench`. Candidate/evidence: [native tasks](SOL-001/tasks.md).

## Task register and source coverage
| Task | Scope/source allocation | Executor | Dependencies | Native directory |
| --- | --- | --- | --- | --- |
| [SOL-001](SOL-001/TASK.md) | Bounded SOL journey and readable report subject/test coverage; AC-001–005 | Codex | Existing M2 package/report/mailbox/Discord interfaces; GPU runtime | SOL-001/ |

## Interface index
SOL-IF-001@r1 is owned by [SOL-001](SOL-001/TASK.md#interface-sol-if-001r1).
It connects Manager input, sealed package, and the optional Agent runner.

## System verification entry
The same bounded task owns runner, connected-boundary, and cross-host live
verification. See [plan](SOL-001/plan.md) and [results](SOL-001/tasks.md).
Excluded: full SOL leaderboard, engine optimization, full-model quality claims,
production service replacement, and unrelated M2 subsystem qualification.

## Open inputs
GB10 compatibility and an available Discord destination are runtime prerequisites
to be checked, not assumed successes. No other product-source changes.

## Report-content follow-up
User request on 2026-12-10 adds model/engine/hardware and benchmark/test-case
information to future readable reports and Discord. SOL-001 owns this additive
display work; only the M2-SOL-Bench test deployment is authorized.

## Revision 3: combined Scheduler qualification
User authorizes a regular E2E using a real Scheduler handoff, existing small-sample
benchmarks plus SOL, separately captured profiling, and automatic Discord delivery.
SOL-001 owns AC-006/007 and the existing Factory interfaces; production deployment
and merging M2 remain excluded. Previous SOL-only evidence does not satisfy these ACs.

## Revision 4 integration
SOL-001 owns AC-008/009: latest M2 (#193/#201) compatibility, durable forwarded
admission, aggregate report wording and local Linux HTTP recovery verification.
Production services, real Discord messages, GPU reruns and relaxed thresholds
are excluded from this integration revision. See SOL-001/tasks.md for PR preparation.
