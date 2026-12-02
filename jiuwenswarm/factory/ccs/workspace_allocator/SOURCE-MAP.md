# llama.cpp source map

Locate these responsibilities by symbol and caller in the assigned lineage. The reference checkout is `9048bad8d`.

| Follow in this checkout | What to inspect |
| --- | --- |
| `llama_context::sched_reserve` | Place admission after the early return and fresh scheduler construction. Follow the actual prompt/decode/prompt order and pipeline-parallel allocation retry. |
| `llama_context::graph_reserve`, `ggml_backend_sched_reserve_size` and graph allocator | Probe all required shapes. Read sizes only after success. Host metadata can allocate and measurement can release old buffers. |
| `ggml_backend_sched_get_buffer_size` and `llama_context::memory_breakdown` | Read exact completed allocations per backend, including re-reservation. The stock MiB display rounds. |
| `llama_context` batch normalization and context/CMake source lists | Preserve the original normalized request, eligibility and stock configuration. |

## Allowed paths

The capsule checker accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `src/llama-workspace-ledger.cpp`
- `src/llama-workspace-ledger.h`

Existing stock files (edit additively):

- `src/CMakeLists.txt`
- `src/llama-context.cpp`
- `src/llama-context.h`

## Protected paths

The capsule checker fails a diff that touches a path matching `^(?:src/llama-(?:kv-cache|kv-cells|memory|graph|sampler|model|moe-cache|mmap|quant|batch)[^/]*$|src/models/|ggml/|tools/|common/|include/)`, and fails any path outside the
allowlist. These stay read-only:

- `ggml/src/ggml-alloc.c, ggml/src/ggml-backend.cpp, ggml/include/ggml-alloc.h`: the graph allocator and the scheduler stay stock; the component reads sizes through their public measure-only API and never changes how buffers are laid out or reused
- `src/llama-graph.cpp, src/models/`: graph construction decides the buffer demand; it stays stock
- `src/llama-kv-cache*.cpp, src/llama-memory*.cpp, src/llama-batch.cpp`: KV admission is another component, and batch splitting stays stock
- `include/, common/, tools/`: no public API or flag change; `-b` and `-ub` are read, not redefined

## Not in stock at this pin

- No workspace budget exists: `sched_reserve` reserves the worst-case graph for `n_tokens = min(n_ctx, n_ubatch)` and fails with `failed to allocate compute pp buffers` if the backend cannot allocate it. Nothing compares the demand with what the model, KV cache and other components hold, and nothing lowers `n_ubatch` in response.
- No cross-reservation record exists: the allocated compute bytes are logged once per backend and kept in `backend_buf_exp_size`, but there is no peak across re-reservations and no failure count.

## High-churn files

The existing files listed above are scanned by the capsule checker for likely replacement of a function signature
(`high_churn_signatures`, informational). `llama-context.cpp` receives every context feature; keep each hook to a single call into the new unit, and place it after the early return of `sched_reserve`.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
