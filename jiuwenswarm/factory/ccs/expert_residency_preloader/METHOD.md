# Method: Offline-Ranked Pre-Generation Expert Preloading & Slot Arbitration

## 1. Off-by-Default Switch Discipline (`O6`, `O7`)

- Gate variable: `LLAMA_EXPERT_PRELOAD` (default unset / `"0"`).
- Only the exact string `"1"` enables preloading. Any other value (unset, `""`, `"0"`) takes the stock `llama.cpp` execution path with zero allocations, zero file reads, and zero `expert_residency_preloader:` log lines.
- When `LLAMA_EXPERT_PRELOAD=1` is set without a readable valid `LLAMA_EXPERT_PRELOAD_RANKING` file, emit `expert_residency_preloader: inactive (missing_or_invalid_ranking)` and fall back cleanly to stock cache behavior without aborting unrelated arms.

## 2. Offline `N-ranking` Schema & Validation (`O2`, `O5`)

Accepted JSON object structure:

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

## 3. Multi-Feature Cache-Slot Arbitration (`O10`, `O20`, `O24`, `O26`)

When composed with `routing.build_expert_demand_predictor` (`expert-fetch` warming) and `observability.build_runtime_event_recorder` (`telemetry`) inside one bounded `expert-cache` of $S$ total slots:

1. **Warming Headroom Reservation**: Preloading occupies at most $S_{\text{preload}} = \lfloor S \cdot \alpha \rfloor$ slots where $\alpha = \text{clamp}(\text{LLAMA\_EXPERT\_PRELOAD\_MAX\_SHARE}, 0.05, 0.80)$ (default $\alpha = 0.50$), leaving $S - S_{\text{preload}} \ge 1$ slots available for ahead-of-need warming and demand fills when $S \ge 2$.
2. **Demand-Read Priority**: Preloading runs strictly before request admission (startup / pre-generation) or yields immediately to any demand read in `storage-reader` (`O26`).
3. **Active-Lease Immutability**: Neither preload seeding nor runtime eviction may overwrite or unmap a cache slot with `lease_count > 0` (`O20`, `O24`).
