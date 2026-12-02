# Expert residency preloader capsule checker

**Job.** Check that the candidate stages eligible offline-ranked experts before generation, leaves cache headroom for other cache users and demand, and preserves the stock path when preloading is off.

## Rules

1. Check the exact candidate with `verify`. Require `patch_scope`, `env_gate_default_off`, and `activation_markers` to pass. These rows check allowed file scope and source signatures for the literal enable value ("1") and active, inactive, and exit stats markers. When using a patch file, require it to apply to the owned checkout. For a compile claim, require a passing `new_files_syntax` row at the compile stage for the candidate.
2. Require `n_ranking_validation` and `slot_arbitration_and_lease_guard` source rows to pass. Run `check_ranking` on the exact proposed ranking with the target topology, cache slots, and preload share. Require `done: true` and check the bounded plan, the deterministic top-ranked experts, and the remaining other cache users and demand headroom. Where `verify` also receives a ranking fixture, require its `ranking_fixture` row to pass.
3. For runtime claims, bind logs and results to the candidate, model, and ranking. Compare matched stock and gate-unset runs for byte-identical tokens, zero preload reads, and silence from this feature. In each enabled run, require active and exit stats, reconcile seeded experts with the applicable ranked plan, and confirm the configured headroom remains available. Exercise a missing or invalid ranking and require inactive fallback without preloading. Inspect cache or I/O evidence to confirm that leased slots are preserved and demand reads retain priority.

## Planted faults

- Remove the literal-one gate comparison. `verify` must fail `env_gate_default_off` under rule 1.
- Give a ranking entry an expert ID outside the model topology. `check_ranking` must fail `ranking_entries` under rule 2.
- Enable preloading while the gate is unset, or overwrite an actively leased slot. Matched runtime evidence under rule 3 must expose the violation.

**Pass / halt.** Pass only when the checker tool receipts and all rules required for the claim pass. Fail on contradictory evidence or a failed row. Halt with `cant_tell` if a required input, observation, tool, or stage is missing. Source signatures and the offline plan support native capsule checks. Runtime acceptance requires matched runs.
