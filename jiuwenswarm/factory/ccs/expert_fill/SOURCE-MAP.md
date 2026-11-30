# llama.cpp source map (expert fill)

Anchors checked with `git grep` in stock llama.cpp `9048bad8d6e3a0f9f1726e238e451181c7e02613` (b12493). Line
numbers are a guide only; find the names in the tree in front of you. The expert_streaming capsule's
SOURCE-MAP.md maps the same mechanism on an older base (`cf34d3113`, Qwen3.6-A3B); read it for the ideas, not
the line numbers, and note its fill needed a new scheduler hook and loader plumbing that this base does not.

## Allowed paths

`verify` fails any path outside this set:

| Path | For |
| --- | --- |
| `src/llama-context.cpp`, `src/llama-context.h` | the gate, both hooks, the cached-layer scan, the per-ubatch phase flag, the stats line |
| `src/llama-expert-fill.h`, `src/llama-expert-fill.cpp` (+ `src/CMakeLists.txt` to list the .cpp) | the read pool, byte budget, residency probe, address lookup |
| `src/llama-moe-cache.h`, `src/llama-moe-cache.cpp` | **only** one additive const query (`is_cached`); `moe_cache_read_only` fails any changed line, new member or write |
| `src/llama-cparams.h` | a cparams field if you carry the config there |
| `src/llama-mmap.{h,cpp}`, `src/llama-model.{h,cpp}`, `src/llama-model-loader.{h,cpp}` | loader plumbing of file offsets or fds, mapping advice (optional route) |
| `ggml/include/ggml-backend.h`, `ggml/src/ggml-backend.cpp` | a before-node scheduler hook (optional route) |

Protected (named failures): `ggml/src/ggml-cpu/`, `ggml/src/ggml-cuda/` (kernels), `src/models/` (model graphs,
including the Muse scale wiring node's file), `src/llama-graph.{h,cpp}` (shared MoE builder), `gguf-py/`,
`conversion/`, `include/llama.h` (public API).

## Read

| Anchor | What it tells you |
| --- | --- |
| `src/llama-graph.cpp:2375` `cb(selected_experts, "ffn_moe_topk", il)` in `build_moe_ffn` | The router output, I32 `[n_expert_used, n_tokens]`, a strided view of `ggml_argsort` (`ggml_argsort_top_k`, `ggml/src/ggml.c`). Named `ffn_moe_topk-<il>`. Group-limited routing (`n_expert_groups > 1`) still ends here. |
| `src/llama-graph.cpp:2432` `moe_cache->build_lookup(...)` | Cached layers: `ggml_cont` of the ids (named `ffn_moe_topk-<il> (cont)`), a reshape, then `get_rows(slot_map, ids)` named `ffn_moe_slots-<il>`, expanded into the graph right after the router. |
| `ggml/src/ggml-backend.cpp:2213` `ggml_backend_sched_compute_splits`, `:2263`-`:2283` | With an eval callback: ask per node, compute `[j0, j1]` up to the wanted node, synchronize, call with `ask=false` **after** the node. Returning false stops the graph. Each asked node cuts the split; the CUDA backend fuses ops only inside one piece (`ggml-cuda.cu:3686` `ggml_cuda_topk_moe_fusion`, `GGML_CUDA_DISABLE_FUSION` at `:175`). |
| `ggml/src/ggml-backend.cpp:2135` `sched->callback_copy(split_backend, input, input_cpy, &split->graph, ...)` | The copy callback, for host-weight inputs of a split, at the split start. `src/llama-context.cpp:782` installs `sched_copy_experts`. |
| `src/llama-context.cpp:3159` `sched_copy_experts` | The context's copy callback: first `moe_cache->copy` (slot maps), then device uploads of used experts for large batches. The cached-layer fill goes in front of `moe_cache->copy`. |
| `src/llama-moe-cache.cpp:22` (`slot_map[il][e]`), `:342` `n_slots`, `:608` `g.lru.slot_map[il] = slots`, `:691` `get_slot_map` | Per cached layer a host slot map: value `< n_slots` = the expert's slot in the device bank, `>= n_slots` (`lru.empty`, or a zero slot for CPU-computed misses) = not cached. `layers[il].ig < 0` = layer not cached. `get_slot_map` returns null for ubatches above 32 tokens (no lookup then). |
| `src/llama-moe-cache.cpp:767` `impl::copy`, `:846` `ggml_backend_tensor_set_async(backend, bank, w->data + ...)` | The slot map copy: finds the lookup `GET_ROWS` with `src[0] == dst`, reads its ids `src[1]` (`tensor_get_async` + synchronize), plans (cached experts stay), uploads the misses from the host experts (`w->data`, the file mapping with `-lm mmap`). Before the plan the slot map is the previous ubatch's state. |
| `src/llama-context.cpp:230` `cparams.cb_eval = params.cb_eval` | Where to chain your eval callback in front of the user's. |
| `src/llama-context.cpp:1817` `process_ubatch`, `:1847` `ggml_backend_sched_set_eval_callback` | The callback is installed when a graph is (re)built; a reused graph keeps it. Set the per-ubatch phase flag at the top of `process_ubatch`; scan a new graph for cached layers before `ggml_backend_sched_alloc_graph` (it rewires node sources to split input copies). |
| `src/llama-model-loader.cpp:1820` `ggml_backend_tensor_alloc(buf_mmap, cur, data)` | Host expert tensors in a mmap buffer: `->data` is `mapping->addr() + offs`. The mapping covers the whole file from offset 0. With the default load mode a CUDA build can put `--cpu-moe` experts in a pinned `CUDA_Host` copy instead (not a file mapping): run `-lm mmap`. |
| `src/llama-model-loader.h:32` `llama_tensor_weight` | `{idx, offs}` per tensor: the file and offset, if you plumb instead of reading `/proc/self/maps`. |
| `src/llama-mmap.cpp:718` `POSIX_FADV_SEQUENTIAL`, `MAP_POPULATE` | Stock mapping advice: sequential readahead, populate at load when there are no lazy ranges. Your own fd is unaffected by the mapping's fadvise. |
| `common/common.h:1287` `LLM_FFN_EXPS_REGEX`, `llm_ffn_exps_cpu_override` | `--cpu-moe` puts `ffn_{up,down,gate,gate_up}_exps` on the plain CPU buffer type: mmap-backed, not repacked. |
| `ggml/src/ggml-cpu/ggml-cpu.c:1566` `ggml_compute_forward_mul_mat_id` | Reads only used experts' rows straight from `src0->data`; each missing page is a synchronous major fault on a compute thread. Read only. |

## Where the fixtures came from

`tests/fixtures/stock/src/llama-context.{h,cpp}` and `llama-moe-cache.{h,cpp}` are the stock 9048bad8 files the
static-rule tests apply the fixture diffs to. `tests/fixtures/good.diff` (llama-context.{h,cpp}, the new
`src/llama-expert-fill.h`, and the `is_cached` query in llama-moe-cache.{h,cpp}) passed the full verify with the
GPU stage on the Spark on 2026-11-30; it calibrates the verifier and is not the method. The planted faults are
good.diff with one fault each (VALIDATION.md).
