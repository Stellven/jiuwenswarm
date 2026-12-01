# routing.build_expert_demand_predictor capsule checker

**Job:** Derive bounded read-ahead hints from earlier routed experts while preserving the router's actual selections.

**Rules:**

1. Check the verify receipt against the candidate diff, including the default-off gate and source boundaries. For a prediction claim inspect the captured routing order: a hint can use only selections completed before it was issued.
2. In eligible treatment logs require the active marker and exit statistics, and reconcile issued predictions and outcomes against the held-out trace. Preserve the phase and layer of each event.
3. Compare greedy outputs and any captured router IDs and mixture weights across matched stock, gate-unset and enabled runs. The unset gate must be silent.

**Planted faults:**

- Use the current demand as an input to its own prediction. Rule 1 detects the look-ahead.
- Print an activation line without any prediction outcomes on the exercised trace. Rule 2 catches it.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** The native `verify` rows cover the patch and default-off gate. Run
`check_markers.py LOG --require-active --require-mmap --require-outcomes`. `prediction_outcomes` requires
one exit line with unique outcome counters and positive observed hits plus misses. A marker with zero
outcomes fails that rule.

**Checker-agent rules.** Bind the stderr, actual routes and held-out replay to the candidate. Compare
the issue time with each feature cutoff, force wrong/late hints and require unchanged authoritative
IDs and weights. Confirm gate-unset silence and stock parity. When the candidate controls cancellation,
retain charged bytes until settlement and check that a hint flood cannot consume demand's reservation.
