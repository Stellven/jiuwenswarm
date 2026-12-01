# Expert Residency Preloader (`engine.build_expert_residency_preloader`)

Pre-generation offline-ranked expert preloading for `residency-policy` in `llama.cpp` at pinned revision `9048bad8d6e3a0f9f1726e238e451181c7e02613`, designed to run both solo (`on-preload`) and composed with `expert-fetch` best-effort warming and `telemetry` runtime event recording (`arm on`) without starving warming or thrashing resident slots.

## Scope & Obligations Covered

- **O1**: Engine ontology mapping across `residency-policy`, `expert-cache`, `expert-source`, `storage-reader`, and `configuration`.
- **O2 / O6 / O7**: Independent off-by-default switch (`LLAMA_EXPERT_PRELOAD`, active only when equal to literal `"1"`). When unset or `"0"`, performs one cached `getenv` lookup, emits zero `expert_residency_preloader:` log lines, issues zero preloads, and produces byte-identical token output to stock `llama.cpp`.
- **O4 / O5**: Ingests the offline calibration `N-ranking` (`LLAMA_EXPERT_PRELOAD_RANKING`) before token generation (`62 layers x 256 experts` for `Muse-Spark-Open-816B-A42B-NVFP4`) while allowing non-preload arms (`reference`, `off`, `on-prefetch`, `on-telemetry`) to run without `N-ranking`.
- **O10**: Bounded cache-slot arbitration (`LLAMA_EXPERT_PRELOAD_MAX_SHARE`, default `0.50`, clamped to `(0.0, 0.80]`) reserving remaining cache capacity for `expert-fetch` ahead-of-need warming and demand fills so warming is never starved and preloaded hot experts are not immediately evicted.
- **O20 / O24 / O26**: Lease-respecting residency transitions: preloading and subsequent evictions operate strictly on unleased slots, never invalidating a block whose computation has started and never delaying blocking demand reads.

## Integration Anchor Points

1. `src/llama-expert-preload.h` / `src/llama-expert-preload.cpp`:
   - Cached gate `llama_expert_preload_enabled()` (`LLAMA_EXPERT_PRELOAD == "1"`).
   - `llama_expert_preload_load_ranking(...)` validating `N-ranking` JSON (`layers`, `experts_per_layer`, sorted `(layer, expert_id, frequency)` entries).
   - `llama_expert_preload_seed_cache(...)` staging top-ranked blocks up to `floor(cache_slots * max_preload_share)` before the first prefill microbatch.
2. `src/llama-moe-cache.h` / `src/llama-moe-cache.cpp`:
   - Partitioned slot ledger tracking `preloaded_slots`, `warming_headroom_slots`, and active reader `lease_count > 0` protection.
3. `src/llama-context.cpp` / `src/CMakeLists.txt`:
   - Invoke `llama_expert_preload_seed_cache` once after `expert-cache` initialization when `LLAMA_EXPERT_PRELOAD == "1"`, and emit structured startup/exit INFO markers.
