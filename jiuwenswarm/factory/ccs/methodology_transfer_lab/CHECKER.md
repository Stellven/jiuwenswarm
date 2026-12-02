# factory.methodology_transfer_lab checker

**Job:** Assess a method's applicability, design a discriminating trial or compute descriptive matched ABBA ratios.

**Rules:**

1. Match the returned operation and scope to the supplied source/target constraints. A transfer assessment must preserve blockers such as double-counted unified memory or expert skipping in an exact lane. A trial must isolate one variable and state its first test.
2. For ABBA analysis reconcile the four matched cells, remove designated warmups and recompute phase-specific rates and paired ratios. Retain the reported output agreement and the limitation of four cells.

**Planted faults:**

- Count unified CPU and GPU memory as independent capacity. Rule 1 and verification.py catch it.
- Include warmup durations in the paired estimates. Rule 2 catches the change.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The native `check` tool takes `operation`, the original actor inputs (`source`), and the complete output ports (`product`). Reconstruct the capsule result from its original inputs and compare the complete product. Supported capsule checks are `analyze_abba` (`matched_cells`), `assess_transfer` (`transfer_blockers`), `design_trial` (`trial_controls`).
