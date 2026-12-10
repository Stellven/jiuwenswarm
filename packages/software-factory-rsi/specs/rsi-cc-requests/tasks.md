# Verification

| Acceptance criteria | Evidence |
| --- | --- |
| 1, 2 | `operations/cc-handoff.test.mjs` exercises submission and replay. `tests/factory/test_rsi_cc_requests.py` exercises Scheduler admission and rejects stale or unrelated submissions. |
| 2, 3 | `tests/factory/test_cc_exact_patch.py` exercises bounded fixtures and an actual source patch when `FACTORY_CC_PATCH_TEST_IMAGE` is set. `test_cc_factory.py` covers generation and indirect repair of a previously qualified release. |
| 1–4 | `tests/factory/test_rsi_cc_flow.py` runs the RSI CLI, imports findings, issues Scheduler turns, waits for qualification, resolves the release, invokes the operation, and reads the resulting trace for all three request forms. The generative roles use deterministic substitutes. |
| 5 | `operations/cc-lookup-flow.test.mjs` exercises notification, QA, retry, restart and independent delivery. `tests/factory/test_rsi_cc_lookup.py` checks evidence returned by the enrolled Factory. |

Run-specific PC results are recorded in the pull request.

The repair case criteria are covered by `operations/repair-cases.test.mjs` and `tests/factory/test_rsi_repair_case.py`. The latter uses the shipped precision fixture and native runner from #176 in a separate Linux checkout.
