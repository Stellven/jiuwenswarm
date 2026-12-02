# Startup MoE Expert Preload Design Note (Muse-Spark-Open-816B-A42B-NVFP4 on DGX Spark)

- **Document ID:** `doc-preload-note`
- **Applies to:** `llama.cpp @ 9048bad8d6e3a0f9f1726e238e451181c7e02613` on `NVIDIA DGX Spark`
- **Model:** `Muse-Spark-Open-816B-A42B-NVFP4` (816B total / 42B active MoE, NVFP4 weights exceeding unified `mem0` allocatable headroom — misfit `M1`)

## 1. Purpose

When `Muse-Spark-Open-816B-A42B-NVFP4` starts with an empty GPU expert cache, the first prefill requests incur synchronous host-to-GPU transfers for hot MoE experts, inflating cold-start TTFT and early steady-state TTFT. Startup preloading seeds the GPU expert cache from an offline per-layer expert frequency ranking table (`N-ranking`) prior to admitting the first request.

## 2. Startup Fill Cap Policy (Settles `U-preload-policy`)

1. **Startup fill cap (`<= 80%`):** Startup preloading MUST fill **at most 80% of the configured GPU expert cache budget**, and the total GPU expert cache budget plus static dense weights, KV state, and working buffers MUST remain within **80% of allocatable `mem0` headroom** after static model allocations so at least 20% cache slot capacity remains free at request admission for runtime-routed cold experts and transient spikes.
2. **Deterministic ranking order:** Within each MoE layer, experts are admitted in strictly descending offline frequency rank until either the per-layer share of the 80% startup fill cap or the available ranking table entries are exhausted.
3. **Evictable under pressure (no permanent pinning):** Startup-preloaded experts MUST remain **evictable** under the existing runtime recency-frequency (`residency-policy`) aging and eviction rules. Preloaded entries receive an initial warm residency counter equal to one normal access hit rather than a pinned lock, ensuring workload shifts can evict cold preloaded experts without shrinking effective cache capacity or regressing peak memory (`c-mem`) or offered context (`c-context`).

## 3. Off-Mode Parity and Telemetry Separation

- **Default off:** Startup preloading defaults to **off**. When switched off, no startup ranking file is loaded, zero experts are preloaded before request admission, and runtime recency-frequency management and outputs match the unchanged pinned `llama.cpp` reference arm.
- **Startup vs. request timing:** Startup preload duration is recorded separately from cold-start first-request TTFT so server readiness overhead is transparent alongside first-request latency improvement.
