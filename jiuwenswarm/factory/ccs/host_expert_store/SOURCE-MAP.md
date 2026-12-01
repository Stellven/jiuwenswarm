# Engine source map

Locate the following responsibilities in the assigned engine lineage. The paths below describe the stock viability pin.

Trace selected-expert copies from `sched_copy_experts` and native cache configuration in the context. Follow tensor/shard mapping ownership in the loader and the lifetime of `llama_mmap` through synchronized context retirement. Inspect the Linux implementation in `llama-mmap.cpp` for the actual advice primitive. A device memory query cannot establish host capacity or mapping ownership.

## Allowed paths

The verifier accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `src/llama-host-expert-store.cpp`
- `src/llama-host-expert-store.h`

Existing stock files (edit additively):

- `src/CMakeLists.txt`
- `src/llama-context.cpp`
- `src/llama-context.h`
- `src/llama-mmap.cpp`
- `src/llama-mmap.h`

## Protected paths

The verifier fails a diff that touches a path matching `^(?:src/llama-(?:graph|sampler|moe-cache|model|model-loader|quant)\.|src/models/|ggml/|tools/|common/)`, and fails any path outside the
allowlist. These stay read-only:

- `src/llama-graph.cpp, src/llama-sampler.cpp, src/models/`: expert selection (`ffn_moe_topk`), mixture weights and sampling stay stock
- `src/llama-moe-cache.cpp, src/llama-moe-cache.h`: the native GPU bank; this store is a separate host tier and must yield to it when `--moe-cache-mib` is set
- `src/llama-model.cpp, src/llama-model-loader.cpp`: mapping creation and tensor placement stay stock; read the effective load mode, do not change it
- `ggml/, tools/, common/`: no backend, flag or server change

## Not in stock at this pin

- No host-side expert tier exists. Host-resident experts live only in the OS page cache behind `llama_mmap`; the loader maps the file and `llama_prefetch` only issues WILLNEED. There is no budget, no victim choice and no pinned set. Checked by reading `llama-mmap.cpp` and `llama_context::sched_copy_experts`.
- No frequency or recency bookkeeping of selected experts exists on the host path; `sched_copy_experts` consumes the selection for the copy and resets its state before the next compute.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). `llama-context.cpp` receives every context feature; hook through the existing copy callback and keep each addition to one call into the new unit.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
