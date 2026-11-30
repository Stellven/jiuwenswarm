# llama.cpp source map

Anchors were checked with grep in `~/predemo/llama.cpp-stock` at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Line numbers are those of that pin.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Edit | `src/llama-context.cpp:788`, `void llama_context::sched_reserve() {` | Worst-case reservation: the point where compute buffers are measured and allocated. The early return on `sched_need_reserve` keeps the unset path free. |
| Read | `src/llama-context.cpp:789`, `if (!sched_need_reserve) {` | Early return; the gate is read only after it. |
| Edit | `src/llama-context.cpp:802`, `const uint32_t n_tokens = std::min(cparams.n_ctx, cparams...` | Worst-case token count of the reserved prompt-processing graph; this is the quantity admission lowers. |
| Read | `src/llama-context.cpp:3016`, `ggml_cgraph * llama_context::graph_reserve(` | Builds and reserves a worst-case graph; its `split_only` and `sizes` arguments measure without allocating. |
| Read | `src/llama-context.cpp:3065`, `ggml_backend_sched_reserve_size(sched.get(), gf, sizes);` | Measure-only call: per-backend bytes for a graph without allocating them. |
| Read | `src/llama-context.cpp:852`, `// reserve pp (prompt processing) graph first so that buf...` | Order of the three reservations; admission measures the prompt graph first. |
| Read | `src/llama-context.cpp:926`, `compute buffer size = %8.2f MiB` | Stock per-backend compute buffer log; the stats line reports their sum. |
| Read | `src/llama-context.cpp:923`, `backend_buf_exp_size[i] = ggml_backend_sched_get_buffer_s...` | Per-backend allocated compute bytes after reservation. |
| Read | `src/llama-context.cpp:858`, `compute buffer allocation failed, retrying without pipeli...` | Existing allocation-failure fallback; admission must not hide or duplicate it. |
| Read | `src/llama-context.cpp:352`, `cparams.n_ubatch = std::min(cparams.n_batch, params.n_uba...` | Where the micro-batch size is fixed. |
| Read | `src/llama-context.cpp:2229`, `GGML_ASSERT((cparams.causal_attn \|\| cparams.n_ubatch >= n...` | Non-causal attention requires the whole batch in one micro-batch; admission must report inactive there. |
| Read | `src/llama-context.cpp:4144`, `llama_memory_breakdown llama_context::memory_breakdown() ...` | In-engine ledger entry for the compute bytes per buffer type. |
| Read | `src/llama-context.h:408`, `sched_need_reserve` | Flag that triggers a re-reservation; set when the graph assumptions change. |
| Read | `ggml/src/ggml-backend.cpp:2419`, `void ggml_backend_sched_reserve_size(ggml_backend_sched_t...` | Public measure-only reservation. |
| Read | `ggml/src/ggml-backend.cpp:2550`, `size_t ggml_backend_sched_get_buffer_size(ggml_backend_sc...` | Allocated size per backend. |
| Read | `ggml/src/ggml-backend.cpp:2433`, `bool ggml_backend_sched_reserve(ggml_backend_sched_t sche...` | Real reservation that allocates the compute buffers. |
| Read | `ggml/src/ggml-alloc.c:199`, `static struct buffer_address ggml_dyn_tallocr_alloc(` | Best-fit allocator inside a compute buffer; reuse after the last reader is its job, and it stays stock. |
| Read | `common/arg.cpp:1659`, `{"-ub", "--ubatch-size"}, "N",` | Operator control for the micro-batch size. |
| Edit | `src/CMakeLists.txt:37`, `llama-model-loader.cpp` | Source list: register the new unit. |
| Read | `src/llama-impl.h:28`, `#define LLAMA_LOG_INFO(...)` | Stock INFO log level. |

## Allowed paths

The verifier accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `src/llama-workspace-ledger.cpp`
- `src/llama-workspace-ledger.h`

Existing stock files (edit additively):

- `src/CMakeLists.txt`
- `src/llama-context.cpp`
- `src/llama-context.h`

## Protected paths

The verifier fails a diff that touches a path matching `^(?:src/llama-(?:kv-cache|kv-cells|memory|graph|sampler|model|moe-cache|mmap|quant|batch)[^/]*$|src/models/|ggml/|tools/|common/|include/)`, and fails any path outside the
allowlist. These stay read-only:

- `ggml/src/ggml-alloc.c, ggml/src/ggml-backend.cpp, ggml/include/ggml-alloc.h`: the graph allocator and the scheduler stay stock; the component reads sizes through their public measure-only API and never changes how buffers are laid out or reused
- `src/llama-graph.cpp, src/models/`: graph construction decides the buffer demand; it stays stock
- `src/llama-kv-cache*.cpp, src/llama-memory*.cpp, src/llama-batch.cpp`: KV admission is another component, and batch splitting stays stock
- `include/, common/, tools/`: no public API or flag change; `-b` and `-ub` are read, not redefined

## Not in stock at this pin

- No workspace budget exists: `sched_reserve` reserves the worst-case graph for `n_tokens = min(n_ctx, n_ubatch)` and fails with `failed to allocate compute pp buffers` if the backend cannot allocate it. Nothing compares the demand with what the model, KV cache and other components hold, and nothing lowers `n_ubatch` in response.
- No cross-reservation record exists: the allocated compute bytes are logged once per backend and kept in `backend_buf_exp_size`, but there is no peak across re-reservations and no failure count.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). `llama-context.cpp` receives every context feature; keep each hook to a single call into the new unit, and place it after the early return of `sched_reserve`.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
