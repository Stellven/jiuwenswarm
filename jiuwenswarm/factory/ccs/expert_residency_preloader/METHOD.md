# Method: Offline-Ranked Pre-Generation Expert Preloading & Slot Budgeting

## Actor Workflow & Callable Tools

Use the actor's deterministic callable tools in your own session before editing or handing off:

1. **Anchor hooks with `engine.build_expert_residency_preloader.locate_hooks`** — pass `checkout` (and optional `patterns` / `globs`) to get exact `{file, line, symbol, text}` locations for startup expert cache seeding and slot-budget hooks (`llama_moe_cache`, `copy_experts`, `moe_cache_size`, `llama_context`) without blind grepping.
2. **Keep edits surgical & off by default** — stay within the allowed source files, preserve stock behavior when `LLAMA_EXPERT_PRELOAD` is unset/non-`1`, and follow the marker/invariant contract below.
3. **Self-verify with `engine.build_expert_residency_preloader.local_patch_check`** — validate `base_commit`, `head`, `diff_sha256`, changed paths, UTF-8/size limits, absence of merge-conflict markers, and lightweight syntax directly in your session.
4. **Source-only delivery boundary** — deliver the verified source diff/commit on your owned checkout for checker and Lab Manager custody; **no Factory Docker image build is required** in this specialist node.

## 1. Off-by-Default Switch Discipline

- Gate variable: `LLAMA_EXPERT_PRELOAD` (default unset / `"0"`).
- Only the exact string `"1"` enables preloading. Any other value (unset, `""`, `"0"`) takes the stock `llama.cpp` execution path with zero allocations, zero file reads, and zero `expert_residency_preloader:` log lines.
- When `LLAMA_EXPERT_PRELOAD=1` is set without a readable valid `LLAMA_EXPERT_PRELOAD_RANKING` file, emit `expert_residency_preloader: inactive (missing_or_invalid_ranking)` and fall back cleanly to stock cache behavior.

## 2. Offline Ranking Schema & Validation

Accepted JSON object structure (`N-ranking`):

```json
{
  "schema": "muse.expert-ranking/1",
  "layers": 62,
  "experts_per_layer": 256,
  "entries": [
    {"layer": 0, "expert_id": 14, "frequency": 0.0412},
    {"layer": 0, "expert_id": 3, "frequency": 0.0389}
  ]
}
```

Validation invariants enforced before staging any expert weight block:
1. `layers >= 1` and `experts_per_layer >= 1` match the loaded model topology.
2. Every entry has integer `0 <= layer < layers`, integer `0 <= expert_id < experts_per_layer`, finite `frequency >= 0`, and unique `(layer, expert_id)` keys.
3. Entries are sorted deterministically by `(-frequency, layer, expert_id)` so ties resolve reproducibly.

## 3. Bounded Cache-Slot Headroom & Lease Safety

Within one bounded `expert-cache` of $S$ total slots:

1. **Runtime Headroom Reservation**: Preloading occupies at most $S_{\text{preload}} = \lfloor S \cdot \alpha \rfloor$ slots where $\alpha = \text{clamp}(\text{LLAMA\_EXPERT\_PRELOAD\_MAX\_SHARE}, 0.05, 0.80)$ (default $\alpha = 0.50$), leaving $S - S_{\text{preload}} \ge 1$ slots available for runtime cache fills when $S \ge 2$.
2. **Demand-Read Priority**: Preloading runs strictly before request admission (startup / pre-generation) or yields immediately to any blocking demand read in `storage-reader`.
3. **Active-Lease Immutability**: Neither preload seeding nor runtime eviction may overwrite or unmap a cache slot with `lease_count > 0`.
