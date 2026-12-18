# Verification

| Acceptance criteria | Evidence |
| --- | --- |
| 1, 2 | `operations/cc-handoff.test.mjs` exercises submission and replay. `tests/factory/test_rsi_cc_requests.py` exercises Scheduler admission and rejects stale or unrelated submissions. |
| 2, 3 | `tests/factory/test_cc_exact_patch.py` exercises bounded fixtures and an actual source patch when `FACTORY_CC_PATCH_TEST_IMAGE` is set. `test_cc_factory.py` covers generation and indirect repair of a previously qualified release. |
| 1–4 | `tests/factory/test_rsi_cc_flow.py` runs the RSI CLI, imports findings, issues Scheduler turns, waits for qualification, resolves the release, invokes the operation, and reads the resulting trace for all three request forms. The generative roles use deterministic substitutes. |
| 5 | `operations/cc-lookup-flow.test.mjs` exercises notification, QA, retry, restart and independent delivery. `tests/factory/test_rsi_cc_lookup.py` checks evidence returned by the enrolled Factory. |

Run-specific PC results are recorded in the pull request.

The repair case criteria are covered by `operations/repair-cases.test.mjs` and `tests/factory/test_rsi_repair_case.py`. The latter uses the shipped precision fixture and native runner from #176 in a separate Linux checkout.

## Isolated M2 qualification on 2026-12-17

- [x] Route the standard case proposal to the authorized capability handler. In the isolated M2 integration worktree, Node 24 ran `node --test packages/software-factory-rsi/operations/{capability-strategy,cc-handoff,component-diagnosis,planner-activity,planner-improvements}.test.mjs` with 15 passing tests. The dispatcher verified instrumented pins, replayed one journal result and rejected a mismatched report. The existing CC route exercised exact bytes, scoped ownership and idempotent handoff.
- [x] Recheck native CC release and actual historical consumer execution. In the new private Bluezone run, used Python 3.12 from `~/jiuwenswarm-m2/.venv` and the ported `engine_width.replay` against a private copy of the Level 10 CC store. The retained release reproduced width 10. The authentic selected child's archived run failed output parity and stability and did not observe the planned width. Evidence is retained in `subjects/independent_cc_replay.json`.
- [ ] Qualify a fresh model-authored CC on the standard case route and obtain mechanism and parity evidence from an independently approved consumer. The replay uses retained qualification and execution inputs. It does not satisfy fresh generation, fresh qualification, or activation.

The Bluezone owner regression used Python 3.12, Node 24, private HOME, Java 21 and the existing TLC jar. The native product overlay ran `python -B -m pytest -o addopts= -p no:cacheprovider -q -rs --tb=short` against `test_rsi_scheduler_change.py`, `test_rsi_cc_requests.py` and `test_rsi_cc_flow.py` with 16 passing and the digest-pinned runner-image case skipped. Three shuffled blind-owner fixtures passed in a private checkout of `ff5d4c88` with the candidate read-only adapter overlay. The three opt-in live owner cases were skipped without additional model calls.
