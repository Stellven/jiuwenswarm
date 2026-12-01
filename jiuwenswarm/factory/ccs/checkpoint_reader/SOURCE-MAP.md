# Engine source map

Locate the following responsibilities in the assigned engine lineage. The paths below describe the stock viability pin.

Trace GGUF directory parsing in `ggml/src/gguf.cpp`, then `llama_tensor_weight` and `weights_map` in the model loader. Record each shard's data offset and alignment while its metadata is live. Follow `done_getting_tensors` through `init_mappings` and `load_all_data` to distinguish index completion from payload I/O. Compare expert slices with the consumer's tensor strides. Register an added unit in the loader's CMake source list.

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

- Stock validates sequential padded offsets and shard registration before building this index.
- No public per-expert range accessor exists. Expert slices are derived by consumers from `ggml_nbytes` and `ne[2]`; the index centralizes that arithmetic.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). The loader is a core file that every architecture goes through; keep each hook a single call into the new unit.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
