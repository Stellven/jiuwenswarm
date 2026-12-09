# Method: build tier-aware demand-driven parallel expert fill (2.0.0)

## Actor Workflow & Callable Tools

Use the actor's deterministic callable tools in your own session before editing or handing off:

1. **Anchor hooks with `engine.build_expert_fill.locate_hooks`** — pass `checkout` (and optional `patterns` / `globs`) to get exact `{file, line, symbol, text}` locations for tier-aware demand expert fill and residency query hooks (`sched_copy_experts`, `llama_moe_cache`, `is_cached`, `llama_prefetch`) without blind grepping.
2. **Keep edits surgical and honor the pinned activation policy** — stay within the allowed source files and preserve stock behavior on the disabled path. These examples use the legacy `default_off` policy. When the node pins `default_on`, unset enables fill on eligible inputs and `LLAMA_EXPERT_FILL=0` takes the quiet stock path.
3. **Self-verify with `engine.build_expert_fill.local_patch_check`** — validate `base_commit`, `head`, `diff_sha256`, changed paths, UTF-8/size limits, absence of merge-conflict markers, and lightweight syntax directly in your session.
4. **Source-only delivery boundary** — deliver the verified source diff/commit on your owned checkout for checker and Lab Manager custody; **no Factory Docker image build is required** in this specialist node.

The node owes one diff, `change`, checked by `verify` at stage `runtime acceptance`. Keep every command, log and
JSON result with the task. Pass absolute paths. On the shared Spark never run uncapped
(`systemd-run --user --scope -p MemoryMax=16G -p MemorySwapMax=0`), nice every build and run, build with at
most `-j 8`, and use the tiny packs only: never load a full Muse pack from this method.

## 0. The contract the verifier reads

These names are fixed; everything else (structure, file names, defaults of the other knobs) is yours.

| Item | Contract |
| --- | --- |
| Gate | `LLAMA_EXPERT_FILL=1` turns the fill on; unset or `0` is the stock path. |
| Read-all knob | `LLAMA_EXPERT_FILL_SKIP_RESIDENT=0` reads every selected range even when resident (default 1). The tiny pack is always resident, so this is how verify sees the read pool work. |
| Microbatch knob | `LLAMA_EXPERT_FILL_MAX_TOKENS=N` admits nonempty decoder microbatches of at most N tokens (default 1), `0` admits every nonempty microbatch. |
| GPU-cache knob | `LLAMA_EXPERT_FILL_SKIP_CACHED=0` also reads experts the GPU MoE cache holds (default 1 skips them; 0 is for diagnosis). |
| Budget knob | `LLAMA_EXPERT_FILL_MAX_MIB=N` reads at most N MiB per ubatch (default 1024, `0` unlimited); bytes past it are not read (they fault in as in stock) and are counted. |
| Cache query | one additive const member of `llama_moe_cache`, e.g. `bool is_cached(int32_t il, int32_t e) const` (false when the layer is not cached). No other change in `src/llama-moe-cache.{h,cpp}`. |
| Marker | exactly one line containing `expert_fill: active` per context when the gate is set; no line containing `expert_fill` when unset. llama-server and common also create throw-away memory-fit contexts (`common/fit.cpp`, model `no_alloc=true`): give those no fill and no marker. |
| Stats | at context teardown, one line `expert_fill: stats k=v ...` with at least the tier counters below. |

Stats counters (per selected expert *tensor* range, i.e. expert x `ffn_{up,gate,down,gate_up}_exps`):

| Counter | Meaning |
| --- | --- |
| `calls` | layers filled |
| `selected` | selected expert-tensor ranges seen |
| `gpu_cached` | of those, held by the GPU MoE cache (skipped unless `SKIP_CACHED=0`) |
| `unmapped` | not on a host buffer or not backed by a regular file mapping (skipped) |
| `host_resident_bytes` | probed bytes already in the page cache per `mincore` (0 with `SKIP_RESIDENT=0`) |
| `bytes_read`, `reads` | bytes and `pread` calls issued |
| `budget_skipped_bytes` | non-resident bytes not read because the ubatch budget was spent |
| `read_errors` | failed `pread`s (end of file is not an error) |
| `fill_us` | wall time inside the fill |

Tier share from one stats line: GPU tier = `gpu_cached / selected` (expert ranges); of the remaining probed
bytes (`bytes_requested` in the good diff, page-rounded), host page cache = `host_resident_bytes` and storage =
`bytes_read + budget_skipped_bytes`. This is the `M.expert_tier_share` / `L4.expert_selection` signal the
independent baseline report (Benchmark-M2, 2026-11-27) asks for, measured for the ubatches the fill serves.

Log them with `LLAMA_LOG_INFO`: llama-simple shows them by default, llama-server, llama-completion and
llama-perplexity at `-lv 4`.

## 1. Read the tree

Use SOURCE-MAP.md as a guide and confirm each anchor with `git grep` in your checkout: where the router output
is named (`cb(selected_experts, "ffn_moe_topk", il)` in `build_moe_ffn`), how the scheduler calls an eval
callback (`ggml_backend_sched_compute_splits`) and the copy callback (`callback_copy`, host-weight inputs only),
where `cparams.cb_eval` is installed (`process_ubatch`), how expert tensors land in the mapping
(`load_all_data`: `->data` points into the mmap for host buffers), the MoE cache (`src/llama-moe-cache.cpp`:
the per-layer host slot map, `build_lookup`, the copy callback `copy` that plans and uploads misses) and the
existing `sched_copy_experts` in `llama-context.cpp` (the context's copy callback).

## 2. Choose the hooks

The fill must run after routing and before the selected experts' host bytes are first touched. At 9048bad8
that is two places:

- **Layers the MoE cache looks up** (GPU build, `--moe-cache-mib`, ubatches up to 32 tokens): the scheduler
  copies the layer's slot map (`moe_cache.slot_map-<il>`) with the copy callback at the start of the lookup's
  split; `llama_moe_cache::copy` then reads the selected ids, plans, and uploads the misses from the host
  experts. Fill in the context's `sched_copy_experts` *before* it calls `moe_cache->copy`: find the lookup
  `GET_ROWS` whose `src[0]` is the copy `dst`, read its `src[1]` (the ids) with `tensor_get_async` + synchronize
  as the cache does. Do not use the eval callback for these layers: asking for a node cuts the graph there and
  changes CUDA op fusion, so the text changes (measured, GUIDE.md).
- **All other layers** (CPU-only, `--cpu-moe` without a cache, large ubatches): the eval callback on
  `ffn_moe_topk-<il>` (`samples/router_hook.cpp`). It runs after routing, before the layer's `MUL_MAT_ID`s, on
  the main thread, and needs no ggml change. Match the exact name: the cache lookup derives
  `ffn_moe_topk-<il> (cont)` and `(reshaped)` nodes, which would fill the layer twice.

Decide per graph: when a graph is built (before `ggml_backend_sched_alloc_graph`, while node sources are still
the original tensors), mark the layers that have a `GET_ROWS` of a `moe_cache.slot_map-<il>`. A reused graph
keeps its marks. The alternative before-node CPU-split callback in `ggml-backend` (expert_streaming 2.x patch 02)
is allowed by scope but is a bigger change. Write down which route you took and why.

**Timing of the cache query.** At both hooks the slot map still shows the cache *before* this ubatch's upload
plan: an expert with a slot below `n_slots` is a hit (computed from the device bank; its host bytes are not
read), any other is uploaded from or computed on the host bytes, so only those need the fill. The plan never
evicts an expert it selected, so a hit stays a hit.

## 3. Map ids to file ranges

Per selected id `e` and expert tensor `w` of layer `il` (`ffn_up_exps`, `ffn_gate_exps`, `ffn_down_exps`,
`ffn_gate_up_exps`): count `selected`; if `is_cached(il, e)` count `gpu_cached` and skip (unless
`SKIP_CACHED=0`); else the range is `[w->data + e*w->nb[2], w->nb[2])`. Turn the address into (file, offset):
either `/proc/self/maps` (self-contained, `samples/read_pool.h`) or plumb `llama_tensor_weight{idx, offs}` from
the loader into the model (it touches the loader and model). Count and skip ranges that are not host, not
file-backed, or backed by a device file (open the path and require a regular file).

## 4. Read in parallel, within the budget

`mincore` the page-aligned span; count resident pages (`host_resident_bytes`); group missing pages into runs;
split runs into chunks (`LLAMA_EXPERT_FILL_CHUNK_KIB`); drop chunks past the ubatch budget
(`budget_skipped_bytes`, reset the budget at the start of each filled ubatch); hand the rest to a fixed pool
(`LLAMA_EXPERT_FILL_THREADS`) that `pread`s into per-thread scratch buffers; wait for all. Open the file once
with your own fd (not the mapping's).

## 5. Gate the phase

Set a per-ubatch flag in `process_ubatch` before compute: for a positive limit, fill only when the graph is a decoder graph and `0 < n_tokens <= MAX_TOKENS` (default 1). A one-token prompt or prompt tail can qualify because the pinned engine does not carry server phase metadata. A zero limit explicitly admits every nonempty microbatch.
Prefill reads experts densely and gains little from per-layer fills; keep it stock unless measured.

## 6. Build and self-check (capped, niced)

```sh
cmake -S TREE -B build-cpu -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_SERVER=OFF
nice -n 10 cmake --build build-cpu --target llama-simple llama-perplexity -j 8
sh samples/acceptance_run.sh STOCK_BIN build-cpu/bin TINY_DIR/tiny-q2exps.gguf
```

For the GPU stage, also a CUDA build of the same tree and of stock (llama-completion only; on the GB10
`-DCMAKE_CUDA_ARCHITECTURES=121`, about 4 minutes each at `-j 8`).

## 7. Verify

```json
{"capability": "verify", "inputs": {"checkout": "/abs/llama.cpp", "diff_path": "/abs/change.diff",
 "tiny_dir": "/abs/tiny-gguf", "work_dir": "/abs/scratch", "jobs": 8,
 "cuda_build": "/abs/cand-cuda-build", "cuda_stock_bin": "/abs/stock-cuda-build",
 "gpu_pack": "tiny-deqref-q2exps.gguf"}}
```

`cuda_build`, `cuda_stock_bin` and `gpu_pack` are optional (the GPU stage is then an info check). Pick a
`gpu_pack` whose stock CUDA text with the cache on is not degenerate (VALIDATION.md). If the checkout also
holds the Muse scale-wiring change uncommitted, commit it (then `base` HEAD), or pass it as `carried_diff`.
Iterate until `done` is true. Then hand the change to the lab: first the CUDA-path parity at a long prompt on
the target (gate unset vs set, the A/B's own flags), then the decode A/B on the real pack (gate unset vs
`LLAMA_EXPERT_FILL=1`, ABBA, untraced), reading the tier counters from the stats line; `verify` never claims a
speedup.
