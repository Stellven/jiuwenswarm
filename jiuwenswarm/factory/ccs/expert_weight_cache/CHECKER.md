# engine.build_expert_weight_cache capsule checker

**Job:** Cache leased expert weights within the admitted capacity while preserving stock output and bypass behavior.

**Rules:**

1. For a source change require a `verify` receipt for the candidate delta. For a seeding premise require the `heldout_cache_replay` row from `check_seeding_premise`. Match the parent, trace, manifest and profile digests, then reconcile avoided host bytes per cell against the unseeded and seeded simulations. A correctly computed negative premise is a valid replay result.
2. For a runtime cache claim require active mmap and one stats record. Reuse and bytes_copied_saved are positive on repeat demand, reuses do not exceed leases and peak_bytes stays within the admitted budget.
3. For a runtime cache claim require byte-identical greedy output on matched stock, unset and enabled arms. The unset control is silent and a bypass reports inactivity with zero reuse and saved bytes.

**Planted faults:**

- Count a reuse without a corresponding lease, or charge more than the admitted capacity. Rule 2 and check_cache_stats.py catch both.
- Report cache savings on bypass. Rule 3 catches the stale counters.
- Present the seeded simulation from a different trace as the treatment. Rule 1 checks its inputs.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** The `stock_bypass` rule in `check_cache_stats.py --expect bypass`
requires an inactive marker and zero leases, reuses, evictions, saved bytes and peak bytes. A bypass
with a stale lease count fails even when reuse and savings are zero. Use `--expect reuse` for
active mmap, positive reuse and savings, and the admitted byte bound.

**Checker-agent rules.** Bind the replay or runtime logs and output to the exact trace or matched
candidate build. Require stock, unset and enabled parity. When a change touches leases or fill
publication, delay the last reader or one projection and check that the current slot remains
pinned and invisible until ready.
