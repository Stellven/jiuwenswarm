# Expert fill builder: guide for the worker

**Expert fill** is the demand-driven part of expert streaming (atlas `engine.expert_streaming`, subcomponent
`expert_fill`): once a layer's router has chosen its experts, read those experts' bytes that are resident
nowhere (not in the GPU MoE cache, not in the host page cache) with several reads in flight, before the expert
matmuls or the cache uploads fault them in one page at a time. This capsule is the method for building that
into whatever llama.cpp tree is in front of you, plus the verifier that judges the result. It ships no finished
change; `tests/fixtures/good.diff` exists only to calibrate the verifier.

## Status: method 2.0.0

**The v1 result.** On Muse Spark Open (816B MoE, 2-bit Q2_K pack, DGX Spark GB10,
`--cpu-moe --moe-cache-mib 61440`, Nov 25 lab), arm E (prefill batch plus the v1 fill) decoded at **0.25 tok/s
against about 0.80 tok/s** without it. The fill read **5.55 TB (about 7 GB/token)** because it re-read experts
the GPU MoE cache already serves: stock llama.cpp has no public "is this expert cached" query, and the v1
residency probe (`mincore`) only sees the host page cache. Source: the Nov 25 lab report summary in
`jiuwenswarm/factory/tasks/muse-2bit-demo-r8.json` (operator input `earlier_lab_report`). In the same lab run
the p2048 output with the fill on differed from the baseline after 190 characters on the CUDA path. The
independent baseline report (Benchmark-M2, 2026-11-27) found the engine SSD-bound (GPU 96.5-98.4% idle, about
570 GB read from SSD per 512-token prefill, 43% of NVMe bandwidth) and asks for tier counters
(`M.expert_tier_share`, `L4.expert_selection`: where each selected expert was served from).

**What v2 changes, and why.**

1. *Tier-aware.* One additive, read-only query on the MoE cache, `llama_moe_cache::is_cached(il, e)` (the
   host slot map: a slot below `n_slots` is cached). Selected experts the GPU cache holds are skipped
   (`LLAMA_EXPERT_FILL_SKIP_CACHED`, default 1). This removes the v1 re-reads.
2. *Tier counters* in the stats line (`selected`, `gpu_cached`, `unmapped`, `host_resident_bytes`, `bytes_read`,
   `budget_skipped_bytes`): the tier share the baseline report asks for, measured where the fill runs.
3. *A byte budget per ubatch* (`LLAMA_EXPERT_FILL_MAX_MIB`, default 1024): if a residency signal is wrong, the
   damage is bounded; the remainder faults in as in stock.
4. *No cut in a cached layer's graph.* A layer the MoE cache looks up is filled from the cache's own slot map
   copy callback (before the cache plans and uploads its misses), not from an eval callback on the router node.
   Measured on the tiny pack with the CUDA build: an eval-callback cut at `ffn_moe_topk-<il>` in a cached layer
   changed the greedy text after about 220 generated characters at a 900-token prompt, the gate-set output
   matched stock again with `GGML_CUDA_DISABLE_FUSION=1`, and with the callback installed but never asking the
   output was identical. So the cut changes which CUDA ops are fused. That matches the 190-character divergence
   of the lab run; the full-pack cause is not re-checked. Layers without a cache lookup (CPU-only, `--cpu-moe`
   without a cache) keep the eval-callback route, which was byte-identical on CPU and CUDA.
5. *Stronger parity in verify:* several ubatches with the fill on every ubatch and a longer generation, a
   budget run, and an optional GPU stage (MoE cache on, long prompt, CUDA output byte for byte against stock).

**Status: improved method, verified on the tiny pack (CPU and GPU stages; `done` true at runtime acceptance on
the Spark, 2026-11-30, see VALIDATION.md). The decode benefit on the real pack is not measured yet (lab A/B
pending).** On the tiny pack with a 2 MiB cache the fill skipped 2046 of 3024 selected expert ranges as GPU
hits (the cache itself counted a 66% hit rate) and probed 24.8 MB instead of 77.3 MB.

## Why (Muse Spark Open on a DGX Spark)

- 816B MoE, 62 layers x 256 experts, Q2_K pack 304.7 GB on a 128 GB unified-memory GB10 with ~7 GB/s NVMe.
  Run as `llama-server -lm mmap --cpu-moe --moe-cache-mib 61440 -c 4096 -np 1` under a 96 GiB cgroup.
- Decode is ~0.8 tok/s and SSD-bound: experts not in the GPU cache are read from the file mapping by the CPU
  `MUL_MAT_ID` or by the cache's uploads, and each first touch of a missing page is a major fault serviced
  synchronously, with readahead tuned for sequential access. Effective queue depth is about one.
- NVMe wants queue depth. The fill turns "fault, wait, fault, wait" into N parallel `pread`s of the missing
  ranges of the experts that will be read from the host, issued between routing and their first use.

## The change, in words

A gate (`LLAMA_EXPERT_FILL`, default off). When on: a hook that sees each layer's selected expert ids before
their bytes are used (the router node for uncached layers, the MoE cache slot map upload for cached layers);
the is-cached query to skip GPU hits; per remaining expert and expert tensor, the byte range in the mapped
file; a residency probe (`mincore`) to skip pages already in the page cache; a byte budget per ubatch; a fixed
pool of reader threads doing buffered `pread`s into scratch buffers; the hook waits for the pool, then the graph
continues. One activation line when the context starts, one stats line with the tier counters when it ends.
Decode ubatches only by default. Nothing in the computation changes.

## Rules of thumb

1. **Before the bytes are used, not after.** The stock eval callback fires *after* the node it asked for. Key on
   the router output (`ffn_moe_topk-<il>`, the exact name: the cache lookup derives `... (cont)` and
   `... (reshaped)` nodes from it), never on `ffn_moe_{up,gate,down}` or a `MUL_MAT_ID` node in that callback.
   For cached layers the slot map copy callback is the "before": the cache plans and uploads right after it.
2. **Do not cut a cached layer's graph.** An eval callback that asks for a node splits the graph there, and the
   CUDA backend fuses only within one piece. Find the cached layers when the graph is built (a `GET_ROWS` of a
   `moe_cache.slot_map-<il>`) and fill those from the copy callback.
3. **Ask the cache, do not guess.** Skip `is_cached` experts. The query is the only change allowed in
   `llama-moe-cache.{h,cpp}`: const, additive, no new member, no write.
4. **Warm the page cache, never the tensor.** `pread` into your own buffer. No `ggml_backend_tensor_set`, no
   stores through `->data`, no `MAP_PRIVATE`/`PROT_WRITE` remaps. Values must be byte-identical.
5. **Off means stock.** Unset gate: no hook installed, no threads, no lines in the log.
6. **Chain the eval callback.** It is the same slot `llama-eval-callback` and imatrix use; call theirs too.
7. **Skip what you cannot serve.** Device-resident experts (no host buffer), repacked or pinned copies and
   device mappings (not a regular file) are counted (`unmapped`) and skipped, not failed. On a CUDA build the
   default load mode can copy host experts to pinned memory; the target runs `-lm mmap`.
8. **Measure decode separately.** verify proves correctness and engagement on a tiny pack. Whether decode gets
   faster on the 304.7 GB pack is a lab A/B against the stock-as-documented baseline (see the expert_streaming
   capsule's AB.md and EVIDENCE.md: fewer faults or more bytes read do not imply lower ms/token). Run the
   CUDA-path parity at a long prompt on the target before any speed claim.

## Samples (labelled starting points)

- `samples/router_hook.cpp` - the two hook routes (eval callback at `ffn_moe_topk-<il>`, copy callback at the
  slot map), the cached-layer scan and how to turn ids into ranges with the GPU-cache skip.
- `samples/read_pool.h` - the pread pool with the byte budget, the `/proc/self/maps` address-to-file lookup,
  the `mincore` probe.
- `samples/acceptance_run.sh` - the parity, marker, stats, budget and perplexity runs verify makes, by hand,
  and the GPU-stage runs.

See METHOD.md for the steps, SOURCE-MAP.md for anchors and allowed paths, VALIDATION.md for the gates.
