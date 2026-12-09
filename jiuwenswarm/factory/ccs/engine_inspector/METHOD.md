# Method: inspect engine source, preflight, and hand off to Lab Manager

Use `factory.engine_inspector` to capture reproducible, fast inspection receipts for an owned checkout, host environment, or admitted executable without redundant rebuilds.

## Fast Reuse & Custody Handoff

- **Reuse cached shards, help digests, and receipts**: Rely on immutable-ID cached `preflight` help digests, existing GGUF pack manifests/shards, and already-verified measurement receipts whenever the pinned commit, image ID, or shard set is unchanged — do not re-hash unchanged shards or re-run identical probes.
- **Inspect before modifying**: Run `inspect` on the owned checkout to pin `commit`, `dirty`, `applied_patches`, and host capabilities before downstream specialist CCs edit source files.
- **Direct Lab Manager custody handoff**: Deliver verified source inspection receipts (clean `HEAD` matching the pinned revision) and any preflight/config receipts directly to Lab Manager custody — **no Factory Docker image build is required** for source-only delivery flows.

## Standard Inspection Steps

1. **Source & host pin (`inspect`)** — Record the checkout commit, cleanliness, and host Docker/GPU status.
2. **Flag preflight (`preflight`)** — Validate CLI flags against the cached help digest for the immutable image ID when targeting an admitted container.
3. **Effective config probe (`verify_effective_config`)** — Confirm requested environment gates match actual stderr effective lines without copying requested values blindly.
4. **Retained executable receipt (`measure_executable`)** — Rehash only when producing a fresh dispatch measurement against operator-admitted OCI provenance.
