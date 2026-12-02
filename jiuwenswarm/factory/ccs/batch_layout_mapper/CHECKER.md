# engine.build_batch_layout_mapper capsule checker

**Job:** Map the uncached suffix of a single prompt into ordered, bounded batch submissions.

**Rules:**

1. Match the candidate delta to the passing native verify receipt, including the default-off gate and allowed files. Check the affected units built for a claim about the executable.
2. On an eligible run require active, layout and exit stats lines. The half-open spans start at the actual cached-prefix boundary, cover every remaining row once in order and include a case with a changed logical cut.
3. Compare greedy output with stock for cold and primed prompts. The gate-unset control is silent and the concurrent multi-slot control reports bypass with zero active layout work.

**Planted faults:**

- Skip the first uncached row after a prefix hit. Rule 2 exposes the gap even if the text happens to match.
- Print an active marker for a bypassed multi-slot request. Rule 3 rejects it.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** The native `verify` rows cover patch scope, the default-off gate and source markers.
Run `check_markers.py LOG --name batch_layout_mapper --require active --require stats --layout PROMPT_ROWS CACHED_ROWS`
on a single request with independently counted rows. `uncached_row_coverage` rejects gaps or duplicates,
including the first row after a prefix hit. Run `--expect-bypass` on the matched multi-slot control.
`multislot_stock_bypass` rejects an active or layout marker or nonzero mapped work.

**Checker-agent rules.** Bind the logs and greedy parity to the same candidate and matched workloads.
Confirm one eligible case changes the cut, gate-unset silence, and parity on cold, primed and multi-slot
controls. For multi-request extensions, permute request identities and verify the row/ticket map and its
inverse with unique payloads. Reconcile encoded extent unions when the candidate claims a byte grant.
