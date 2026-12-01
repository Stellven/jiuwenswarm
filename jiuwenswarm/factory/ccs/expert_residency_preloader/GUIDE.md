# Expert Residency Preloader (`engine.build_expert_residency_preloader`)

Pre-generation offline-ranked expert preloading for `residency-policy` in `llama.cpp` at pinned revision `9048bad8d6e3a0f9f1726e238e451181c7e02613`, designed to stage top-frequency MoE expert blocks before token generation behind an independent default-off switch while preserving bounded cache headroom and active reader leases.

## Core Invariants

- **Default-Off Switch Parity**: Independent off-by-default switch (`LLAMA_EXPERT_PRELOAD`, active only when equal to literal `"1"`). When unset or `"0"`, performs one cached `getenv` lookup, emits zero `expert_residency_preloader:` log lines, issues zero preloads, and produces byte-identical token output to stock `llama.cpp`.
- **Offline Ranking Validation**: Ingests the offline calibration ranking (`LLAMA_EXPERT_PRELOAD_RANKING`, e.g. `N-ranking`) before token generation and falls back cleanly to stock cache behavior when unset or malformed.
- **Bounded Cache Headroom**: Enforces `LLAMA_EXPERT_PRELOAD_MAX_SHARE` (default `0.50`, clamped to `(0.0, 0.80]`) so remaining cache slots stay available for runtime fills without immediate thrashing.
- **Lease-Safe Residency**: Preloading and subsequent evictions operate strictly on unleased slots, never invalidating a block whose computation holds an active lease and never delaying blocking demand reads.

## Integration Anchor Points

1. `src/llama-expert-preload.h` / `src/llama-expert-preload.cpp`:
   - Cached gate `llama_expert_preload_enabled()` (`LLAMA_EXPERT_PRELOAD == "1"`).
   - `llama_expert_preload_load_ranking(...)` validating offline ranking JSON (`layers`, `experts_per_layer`, sorted `(layer, expert_id, frequency)` entries).
   - `llama_expert_preload_seed_cache(...)` staging top-ranked blocks up to `floor(cache_slots * max_preload_share)` before the first prefill microbatch.
2. `src/llama-moe-cache.h` / `src/llama-moe-cache.cpp`:
   - Partitioned slot ledger tracking `preloaded_slots`, `warming_headroom_slots`, and active reader `lease_count > 0` protection.
3. `src/llama-context.cpp` / `src/CMakeLists.txt`:
   - Invoke `llama_expert_preload_seed_cache` once after `expert-cache` initialization when `LLAMA_EXPERT_PRELOAD == "1"`, and emit structured startup/exit INFO markers.
