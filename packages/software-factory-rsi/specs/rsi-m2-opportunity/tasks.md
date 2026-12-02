# Verification

Local verification uses temporary SQLite Factory homes, Lab reports and observer receipts, as well as temporary Git repositories. The fixtures exercise the evidence chain without running a Factory build or a Spark measurement.

| Acceptance | Check |
| --- | --- |
| AC-1 | The M2 adapter fixtures check exact observer receipt matching, source report and arm identity, measured TTFT semantics, and comparisons with missing or conflicting evidence. |
| AC-2 | The workflow tests check distinct-run and distinct-task thresholds, incompatible conditions, repeat measurements, and missing observations. |
| AC-3 | The controller and workflow tests check the five opening conditions and route disqualified candidates to explicit review or failure outcomes. The host fixture opens one durable opportunity from three runs across two tasks and an independent reproduction with 0.5 measured headroom. A retry reuses the reference. Removing reproduction or mandatory check evidence, or raising the estimated cost above budget, prevents an opening. |
| AC-4 | Eight focused tests pass for source selection, dirty worktrees and index state, protected files, missing evidence, invalid revisions, replacement refs and symlink blobs. The host fixture retains an approved Verifier inspection and reports the Verifier trigger requirement. A local M2 worktree smoke check at `a2d32c906b99e10dc0205c04964e5eb1a42db2ae` returned citations for the Engine Inspector CC declaration, the Factory Planner and the Engine Inspector Verifier. Each lacked a verified run decision. |
| AC-5 | The skill loader tests verify frozen historical references and release 3. The host fixture checks the human budget and source map requirements and confirms that assessment leaves the Factory source and session list unchanged. |

From `packages/software-factory-rsi`, run the offline checks.

```sh
node --test rsi/tests/*.test.js integrations/m2/adapter.test.mjs integrations/m2/assess.test.mjs
node scripts/verify-policy.mjs
```

The combined offline run passed 120 tests on Windows with Node 24.22.3, Python 3.12.14 selected through `RSI_TEST_PYTHON`, and Git 2.55.0.windows.3. The policy manifest verified 32 files.

The separate Linux producer suite, `python3 -B integrations/m2/test_trace.py -v`, passed all six tests under Ubuntu 24.04 using the M2 Factory and Lab Manager writers. It exercised restart and deduplication, release admission, queue attempts, report integrity, and lookup of cited findings.

Official PC and Spark verification remains open. Installation evidence would need ingested reports from approved finished runs with matching durable observer receipts, a measured baseline and an independent reproduction, and the final assessment and source citations for the selected operator-approved revision.
