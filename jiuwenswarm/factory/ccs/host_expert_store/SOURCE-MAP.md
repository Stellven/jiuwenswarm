# llama.cpp source map

Anchors were checked with grep in `~/predemo/llama.cpp-stock` at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Line numbers are those of that pin.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Read | `src/llama-mmap.cpp:708`, `struct llama_mmap::impl {` | POSIX mapping of the checkpoint; the store advises ranges of this mapping and never copies them. |
| Read | `src/llama-mmap.cpp:730`, `// page-aligned madvise over [beg, end), clamped to the file` | Existing page-aligned advise helper to mirror. |
| Read | `src/llama-mmap.cpp:738`, `posix_madvise((char *) addr + beg, end - beg, advice)` | The advice call; WILLNEED admits a range, DONTNEED releases it. |
| Edit | `src/llama-mmap.cpp:1067`, `void llama_prefetch(llama_memory_ranges mr) {` | Stock batched WILLNEED over merged ranges; reuse for admission rather than duplicating it. |
| Read | `src/llama-mmap.cpp:926`, `struct llama_mlock::impl {` | mlock path; pinned slots may use it only within the admitted budget and RLIMIT_MEMLOCK. |
| Edit | `src/llama-mmap.h:90`, `void llama_prefetch(llama_memory_ranges mr);` | Declaration to extend additively (an advise overload), never to change. |
| Read | `src/llama-mmap.h:82`, `struct llama_memory_range {` | Range type passed to prefetch. |
| Edit | `src/llama-context.cpp:3159`, `bool llama_context::sched_copy_experts(` | Authoritative selected-expert demand per graph compute; record touches here. |
| Read | `src/llama-context.cpp:782`, `ggml_backend_sched_set_copy_callback(sched.get(), sched_c...` | Callback registration; the callback carries the context. |
| Edit | `src/llama-context.cpp:633`, `llama_context::~llama_context` | Teardown: print the stats line and release advised ranges. |
| Read | `src/llama-context.cpp:4144`, `llama_memory_breakdown llama_context::memory_breakdown() ...` | In-engine ledger of model, context and compute bytes per buffer type; input to admission. |
| Edit | `src/llama-context.h:317`, `static bool sched_copy_experts(` | Context declaration next to the proposed owned state. |
| Read | `src/llama-moe-cache.cpp:881`, `llama_moe_cache::llama_moe_cache` | Native GPU bank constructor: if it is configured, this store reports inactive. |
| Read | `ggml/include/ggml-backend.h:188`, `ggml_backend_dev_memory(ggml_backend_dev_t device, size_t...` | Free and total bytes of a device: the fallback source for admission. |
| Read | `common/arg.cpp:2752`, `{"--moe-cache-mib"}, "N",` | Native bank option; takes precedence over this store. |
| Read | `common/arg.cpp:2666`, `{"-lm", "--load-mode"}, "MODE",` | Load modes `mmap`, `mlock`, `mmap+mlock`, `dio`, `none`; the store needs an effective mmap. |
| Read | `src/llama-model.cpp:1708`, `bool llama_model_base::load_tensors(` | Effective load mode and mapping-backed buffers; read-only. |
| Edit | `src/CMakeLists.txt:37`, `llama-model-loader.cpp` | Source list: register the new unit. |
| Read | `src/llama-impl.h:28`, `#define LLAMA_LOG_INFO(...)` | Stock INFO log level. |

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
