# llama.cpp source map

Anchors were checked with grep in `~/predemo/llama.cpp-stock` at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Line numbers are those of that pin.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Edit | `src/llama-context.cpp:409`, `cparams.n_ctx = GGML_PAD(cparams.n_ctx, 256);` | Context size is fixed here; admission clamps `n_ctx` (and `n_ctx_seq`) before the cache is created. |
| Read | `src/llama-context.cpp:414`, `cparams.n_ctx_seq = cparams.n_ctx / cparams.n_seq_max;` | Per-sequence size when the cache is not unified. |
| Edit | `src/llama-context.cpp:542`, `memory.reset(model.create_memory(params_mem, cparams));` | KV allocation; verify the actual bytes against the estimate right after it. |
| Read | `src/llama-kv-cache.cpp:280`, `KV buffer size = %8.2f MiB` | Stock per-buffer KV size log; the stats line reports the sum. |
| Read | `src/llama-context.cpp:4144`, `llama_memory_breakdown llama_context::memory_breakdown() ...` | In-engine ledger entry for the KV bytes per buffer type, for every KV variant. |
| Read | `src/llama-memory.h:151`, `virtual std::map<ggml_backend_buffer_type_t, size_t> memo...` | Interface every cache variant implements; the component uses it instead of class-specific math. |
| Read | `src/llama-memory.h:149`, `virtual llama_pos seq_pos_max(llama_seq_id seq_id) const ...` | Highest position of a sequence; the occupancy measure. |
| Read | `src/llama-memory.h:142`, `virtual bool seq_rm  (llama_seq_id seq_id,` | Sequence removal: where a sequence's cells are released. |
| Edit | `src/llama-context.cpp:4886`, `bool llama_memory_seq_rm(` | C API path for removal; count full-sequence releases here, behind the gate. |
| Edit | `src/llama-context.cpp:2283`, `failed to find a memory slot for batch of size %d` | Stock failure to place a batch; count `slot_failures` here, then return as stock does. |
| Read | `src/llama-context.cpp:1050`, `case LLAMA_MEMORY_STATUS_FAILED_PREPARE:` | Retry after cache optimization before failing; leave the retry unchanged. |
| Read | `src/llama-kv-cache.cpp:65`, `llama_kv_cache::llama_kv_cache(` | Constructor: per-layer K and V tensors sized by `kv_size`; reference for the estimate. |
| Read | `src/llama-kv-cache.cpp:2096`, `size_t llama_kv_cache::size_k_bytes() const {` | The byte total is `ggml_nbytes` of each layer's K tensor; V likewise. |
| Read | `src/llama-kv-cache.cpp:938`, `llama_kv_cache::slot_info llama_kv_cache::find_slot(` | Cell placement; unchanged. |
| Read | `src/llama-kv-cells.h:130`, `uint32_t get_used() const {` | Used-cell count of the plain cache. |
| Read | `common/fit.cpp:264`, `static void common_params_fit_impl(` | Startup sizing of the context (`--fit`); admission is the runtime guard that complements it. |
| Read | `common/arg.cpp:2864`, `{ "-fit", "--fit" }, "[on\|off]",` | Operator control for startup fitting. |
| Read | `common/arg.cpp:2421`, `{"-ctk", "--cache-type-k"}, "TYPE",` | KV element type; part of the per-cell byte arithmetic. |
| Edit | `src/CMakeLists.txt:37`, `llama-model-loader.cpp` | Source list: register the new unit. |
| Read | `src/llama-impl.h:28`, `#define LLAMA_LOG_INFO(...)` | Stock INFO log level. |

## Allowed paths

The verifier accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `src/llama-kv-ledger.cpp`
- `src/llama-kv-ledger.h`

Existing stock files (edit additively):

- `src/CMakeLists.txt`
- `src/llama-context.cpp`
- `src/llama-context.h`

## Protected paths

The verifier fails a diff that touches a path matching `^(?:src/llama-(?:kv-cache|kv-cells|memory|graph|sampler|model|moe-cache|mmap|quant|batch)[^/]*$|src/models/|ggml/|tools/|common/|include/)`, and fails any path outside the
allowlist. These stay read-only:

- `src/llama-kv-cache*.cpp, src/llama-kv-cells.h, src/llama-memory*.cpp`: cell layout, slot search, shifting and every KV variant (`dsv4`, `dsa`, `msa`, `iswa`, hybrid) stay stock; the component reads them only through the `llama_memory_i` interface
- `src/llama-graph.cpp, src/llama-sampler.cpp, src/models/`: attention reads and sampling stay stock
- `src/llama-batch.cpp, src/llama-model.cpp`: batch splitting and model memory creation stay stock
- `include/, common/, tools/, ggml/`: no public API, flag or server change; `--fit` and the context options are read, not edited

## Not in stock at this pin

- No KV admission exists: `llama_context` sizes the cache from `n_ctx` and allocates it, and a context that does not fit fails at allocation. There is no check against the memory the model, compute buffers and other components already hold, and no runtime occupancy record. `--fit` sizes the context once at startup in `common/fit.cpp`.
- No per-sequence release counter or placement-failure count exists; a failed placement logs a warning and returns 1 from `decode`.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). `llama-context.cpp` receives every context feature; keep each hook to a single call into the new unit.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
