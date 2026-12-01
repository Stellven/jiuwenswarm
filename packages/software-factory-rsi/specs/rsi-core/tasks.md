# Core verification

| Acceptance | Check | Observed on Node.js 24.22.3 |
| --- | --- | --- |
| AC-1 | CLI budget-first integration and subprocess restart in `rsi/tests/workflow.test.js` | The journal reopens at A0. The budgeted loop reports `read_runs` as the missing capability. |
| AC-2 | Runtime/starter parity and historical target reopening in `profiles.test.js` and `memory-controller.test.js` | Both spellings resolve to Planner memory and retain their original stored target. |
| AC-3 | Workspace baseline restart regression and `npm run verify:policy` | Both baselines retain all nine skill digests. All 31 policy and skill files match the imported bytes. |

An offline `npm pack` from a clean export of the Git index also passed all 101 tests and the digest checks after unpacking. A separate CLI process registered a temporary source, accepted a zero-spend A0 budget, refreshed the map, and returned the missing `read_runs` capability. The reopened workspace was still at A0 with an empty spend ledger.
