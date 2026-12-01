# factory.branch_workbench checker

**Job:** Record the requested branch operation with its lineage, evidence and resource allocation intact.

**Rules:**

1. Identify the branch and task in the returned analysis and reconcile the operation with the recorded graph revision. For a fork or refinement, check the parent ID and the retained parent evidence.
2. Check recorded observations belong to the task. A comparison can rank only complete vectors with the same scope and key. Retain spent allocations across pruning and preserve the reason for pruning.

**Planted faults:**

- Charge a pruned branch's allocation back to the shared budget. Rule 2 catches the discrepancy.
- Rank two branches by filling a missing quality measurement with zero. Rule 2 rejects that comparison.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Read the task graph and compare its branch allocations, frontier or complete measurement vectors. Supported capsule checks are `status` (`branch_allocation`), `ready` (`branch_frontier`), `compare` (`complete_vectors`).
