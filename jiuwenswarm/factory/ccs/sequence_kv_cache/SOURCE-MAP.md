# llama.cpp source map

Locate these responsibilities by symbol and caller in the assigned lineage. The reference checkout is `9048bad8d`.

| Follow in this checkout | What to inspect |
| --- | --- |
| `llama_context` constructor and `llama_model::create_memory` | Stock context normalization, unified versus split streams, construction and failure cleanup. KV is created before scheduler compute buffers. |
| `llama_memory_i::memory_breakdown`, KV variant constructors | Read currently owned buffers, including rotation storage. Stock allocation log lines are rounded and can include freed attempts. |
| `llama_context::decode`, `seq_pos_max`, `llama_memory_seq_rm` | Count actual placement failures and successful full removals on the bound memory handle. A position high-water mark measures sequence extent. |
| `common_params_fit_impl`, context/CMake source lists | Preserve operator fit settings and register the new unit. |

## Allowed paths

The capsule checker accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `src/llama-kv-ledger.cpp`
- `src/llama-kv-ledger.h`

Existing stock files (edit additively):

- `src/CMakeLists.txt`
- `src/llama-context.cpp`
- `src/llama-context.h`

## Protected paths

The capsule checker fails a diff that touches a path matching `^(?:src/llama-(?:kv-cache|kv-cells|memory|graph|sampler|model|moe-cache|mmap|quant|batch)[^/]*$|src/models/|ggml/|tools/|common/|include/)`, and fails any path outside the
allowlist. These stay read-only:

- `src/llama-kv-cache*.cpp, src/llama-kv-cells.h, src/llama-memory*.cpp`: cell layout, slot search, shifting and every KV variant (`dsv4`, `dsa`, `msa`, `iswa`, hybrid) stay stock; the component reads them only through the `llama_memory_i` interface
- `src/llama-graph.cpp, src/llama-sampler.cpp, src/models/`: attention reads and sampling stay stock
- `src/llama-batch.cpp, src/llama-model.cpp`: batch splitting and model memory creation stay stock
- `include/, common/, tools/, ggml/`: no public API, flag or server change; `--fit` and the context options are read, not edited

## Not in stock at this pin

- No KV admission exists: `llama_context` sizes the cache from `n_ctx` and allocates it, and a context that does not fit fails at allocation. There is no check against the memory the model, compute buffers and other components already hold, and no runtime occupancy record. `--fit` sizes the context once at startup in `common/fit.cpp`.
- No per-sequence release counter or placement-failure count exists; a failed placement logs a warning and returns 1 from `decode`.

## High-churn files

The existing files listed above are scanned by the capsule checker for likely replacement of a function signature
(`high_churn_signatures`, informational). `llama-context.cpp` receives every context feature; keep each hook to a single call into the new unit.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
