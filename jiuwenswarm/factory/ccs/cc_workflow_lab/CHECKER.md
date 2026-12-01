# factory.cc_workflow_lab checker

**Job:** Summarize invocation receipts or derive the bounded workflow estimate, fixture result or batch from those receipts.

**Rules:**

1. Identify the operation in its result. For receipt analysis, reconcile the total calls, failed calls and per-package counts against the supplied finite rows. Preserve failures and reject duplicate invocation identities.
2. For a workflow estimate reconcile declared costs with the supplied operations. For a batch compare each result with its individual operation; benchmark_fixture measurements apply only to the bundled CPU fixture.

**Planted faults:**

- Drop a failed call while aggregating the package total. Rule 1 catches it.
- Swap the results of two different operations in a batch. Rule 2 catches the mismatched outputs.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconcile every package total and failure or recompute the declared workflow costs. Supported capsule checks are `analyze_receipts` (`package_failures`), `design_workflow` (`workflow_costs`).
