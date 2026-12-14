# Work and evidence

| Work | Acceptance | Evidence |
| --- | --- | --- |
| Quality-required option selection and preserved bit-exact behavior | AC-001 | Local Scheduler, tactics, matrix and Cockpit regressions. |
| Pinned thresholds, paired scores and validated arm evidence | AC-002 | Unit and Store-backed fixtures, retained GSM8K samples and a local llama-perplexity CPU probe. |
| Sealed receipt, Pareto projection and carryover guard | AC-003 | Local end-to-end fixtures covering passing, failing, incomplete and altered evidence. |
| Automatic quality execution after a compiled Stage 2B finalist | AC-004 | Pending the finalized #226 handoff and two separately admitted quality runs. Live Granite result and approved perplexity ratio are pending the Lab benchmark inputs. |

The integration regression selection passed 228 tests, and the IFBench
selection passed 345 tests. A three-way application onto draft PR #273 passed
64 combined screening, quality, Scheduler and report tests. A final 23-test
run covered the report and acquisition changes, including rejection of a
perplexity value that disagrees with its attachment. All runs were local.
