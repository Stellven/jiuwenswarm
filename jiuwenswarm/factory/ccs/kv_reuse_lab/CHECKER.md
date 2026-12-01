# engine.kv_reuse_lab capsule checker

**Job:** Produce a prefix match, storage replay, capacity estimate or prefix-reuse configuration whose identity and reuse evidence agree.

**Rules:**

1. For a prefix match require the longest contiguous equal token prefix under the full model, tokenizer, adapter, position, dtype and tenant identity. For allocator replay reconcile live references, private copies after writes and remaining capacity. For an estimate use the supplied attention layout and its actual dimensions.
2. For a prefix plan match the trial and placement evidence to the emitted budget and launch settings. For a factory-stage claim require verify_pins and the applicable image or CPU fixture evidence: the image delta must be limited to the launch configuration and a fixture reuse claim must cite actual cached-token logs for the same model and executable.

**Planted faults:**

- Reuse a shared prefix across tenants after only comparing tokens. Rule 1 rejects the incomplete identity.
- Report configured cache capacity as observed reused tokens. Rule 2 checks the request logs.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** `configured_cache_log` requires positive observed reuse from the
first cache line of the configured CPU request. Enabled settings followed by zero reused tokens
fail that row. The fixture also verifies stock mode and matching model and executable digests.

**Checker-agent rules.** Use the exact request tokens and scoped logs. For state-store changes,
swap a same-size pack, interleave different tenant identities and require a miss when identity
differs. For persistence work, exercise interrupted publication and a restore lease across
replacement. The current configuration fixture establishes only in-process reuse.

For a Muse R9 runtime sign-off, verify the host-bound measurement manifest with the pinned scoring policy. Halt with `cant_tell` when measurement lineage or required raw receipts are unavailable.
