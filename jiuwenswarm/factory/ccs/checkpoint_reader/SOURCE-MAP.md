# llama.cpp source map

Anchors were checked with grep in `~/predemo/llama.cpp-stock` at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Line numbers are those of that pin.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Edit | `src/llama-model-loader.h:32`, `struct llama_tensor_weight {` | Existing per-tensor record: file index, data offset and the bounds check the index must agree with. |
| Edit | `src/llama-model-loader.h:124`, `weights_map;` | Name-ordered tensor directory that the index mirrors. |
| Read | `src/llama-model-loader.h:66`, `static const int TENSOR_DUPLICATED` | Duplicated tensors alias one range legitimately; do not reject them. |
| Read | `src/llama-model-loader.h:87`, `struct lazy_read {` | Lazy ranges are the consumers of validated source ranges. |
| Edit | `src/llama-model-loader.cpp:537`, `llama_model_loader::llama_model_loader(` | Construction: the point where every shard and tensor is known. |
| Read | `src/llama-model-loader.cpp:84`, `static std::vector<std::string> llama_get_list_splits` | Split path enumeration, to check declared against found shards. |
| Read | `src/llama-model-loader.cpp:604`, `get_key(llm_kv(LLM_KV_SPLIT_COUNT), n_split, false);` | Declared shard count. |
| Edit | `src/llama-model-loader.cpp:805`, `n_tensors = weights_map.size();` | Directory complete: build the index here, after all shards are read. |
| Read | `src/llama-model-loader.cpp:777`, `if (use_mmap && gguf_get_data_offset(metadata) % tensor_a...` | Existing alignment check for an embedded GGUF. |
| Edit | `src/llama-model-loader.cpp:1487`, `void llama_model_loader::done_getting_tensors(bool partia...` | Once every tensor is created: print the stats line. |
| Read | `src/llama-model-loader.cpp:1505`, `void llama_model_loader::init_mappings(bool prefetch, lla...` | Mapping setup; the index must not trigger it or touch mapped bytes. |
| Read | `src/llama-model-loader.cpp:1647`, `bool llama_model_loader::load_all_data(` | Where tensor bytes are actually read; the index runs before it. |
| Read | `src/llama.cpp:316`, `static std::pair<int, llama_model *> llama_model_load(` | Loader construction and error translation to a failed load. |
| Read | `src/llama-model.cpp:1708`, `bool llama_model_base::load_tensors(` | Consumer of the directory; leave read-only. |
| Read | `ggml/src/gguf.cpp:1050`, `size_t gguf_get_data_offset(const struct gguf_context * c...` | Public accessor for the aligned data section start. |
| Read | `ggml/src/gguf.cpp:1213`, `size_t gguf_get_tensor_offset(const struct gguf_context *...` | Public accessor for a tensor's offset within the data section. |
| Read | `common/arg.cpp:2924`, `{"--check-tensors"},` | Stock tensor-content check that reads every byte; the index never does. |
| Edit | `src/CMakeLists.txt:37`, `llama-model-loader.cpp` | Source list: register the new unit. |
| Read | `src/llama-impl.h:28`, `#define LLAMA_LOG_INFO(...)` | Stock INFO log level. |

## Allowed paths

The verifier accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `src/llama-checkpoint-index.cpp`
- `src/llama-checkpoint-index.h`

Existing stock files (edit additively):

- `src/CMakeLists.txt`
- `src/llama-model-loader.cpp`
- `src/llama-model-loader.h`

## Protected paths

The verifier fails a diff that touches a path matching `^(?:src/llama-(?:graph|sampler|mmap|context|moe-cache|quant)\.|src/llama-model\.|src/models/|ggml/|tools/|common/)`, and fails any path outside the
allowlist. These stay read-only:

- `src/llama-graph.cpp, src/llama-sampler.cpp, src/models/`: router, graph and sampling stay stock
- `src/llama-model.cpp`: tensor creation order, offload and mapping decisions stay stock; read it, do not edit it
- `src/llama-mmap.cpp, src/llama-mmap.h`: the mapping and prefetch layer is owned by the host expert store
- `ggml/src/gguf.cpp, ggml/include/gguf.h`: the file format parser; the index reads its public accessors only
- `src/llama-moe-cache.cpp, src/llama-context.cpp, src/llama-quant.cpp`: consumers of ranges, not producers
- `tools/, common/`: no flag or server change in this component

## Not in stock at this pin

- No range overlap, ordering or shard-completeness validation exists in the loader: `llama_tensor_weight` checks only that one tensor lies inside its own file (`src/llama-model-loader.h`, constructor). Checked by reading the constructor.
- No public per-expert range accessor exists. Expert slices are derived by consumers from `ggml_nbytes` and `ne[2]`; the index centralizes that arithmetic.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). The loader is a core file that every architecture goes through; keep each hook a single call into the new unit.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
