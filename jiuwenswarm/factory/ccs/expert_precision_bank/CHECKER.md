# weights.build_expert_precision_bank capsule checker

**Job:** Implement per-layer hot and cold expert execution with the original routing and correctly remapped bank slots.

**Rules:**

1. Require the candidate's verify rows for scope, gate and markers. Replay the map with the original selected IDs, checking bank-local slots and distinct zero slots for absent experts.
2. For a banked pack require one active marker and one stats line with positive banked_layers, hot_experts and hot_nodes. Check stock-pack bypass, gate-unset silence and the matched output and numerical comparisons specified in VALIDATION.md.

**Planted faults:**

- Always route a missing expert to the first live slot. Rule 1 catches the nonzero contribution from the wrong bank.
- Claim engagement with zero hot nodes. Rule 2 and check_stats.py reject it.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** Use `verify` for scope, gate and source markers. Run
`check_stats.py LOG --expect engaged` on the banked arm. `bank_stats_fields` rejects an ambiguous
or malformed counter. Repeating `hot_nodes` to mask zero engagement fails. The engaged counter rule
requires positive banked layers, hot experts and hot nodes.

**Checker-agent rules.** Bind the original router IDs and independently computed remaps to candidate
observations, then confirm zero slots contribute nothing and compare banked output with stock.
Check the unset-gate and stock-pack arms. If the change introduces per-role staging, force unequal
strides and an out-of-order refill to check type, logical ID, readiness and generation before publish.
