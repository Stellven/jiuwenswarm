# llama.cpp source map

Anchors were checked with grep in the pinned stock source (`llama.cpp-stock`) at
`9048bad8d6e3a0f9f1726e238e451181c7e02613` (b12493). Line numbers are those of that pin.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Edit | `src/llama-graph.cpp:2252`, `ggml_tensor * llm_graph_context::build_moe_ffn(` (full overload; the short one is at `:2204`) | Where a banked layer builds two bank chains and adds them. The router, gating and weights stay stock. |
| Edit | `src/llama-graph.cpp:2445`, `auto build_experts = [&](ggml_tensor * cur, ggml_tensor * ids, ggml_tensor * mm_ids, bool cached) {` | The expert chain (up, gate, activation, down). Run once per bank with that bank's weights, scales and ids. |
| Edit | `src/llama-graph.cpp:2607`, `moe_cache->build_experts(*this, cache, cur, selected_experts,` | Call site that already merges two partial results; the bank combine goes at the same position. |
| Read | `src/llama-graph.cpp:2370`, `ggml_tensor * selected_experts = selected_experts_in;` | The router's selected ids [n_expert_used, n_tokens]: the input to the remap. |
| Read | `src/llama-graph.cpp:2432`, `moe_cache->build_lookup(*this` | Cache lookup; gets the cold bank and the cold ids. |
| Read | `src/llama-graph.cpp:2629`, `experts = ggml_mul(ctx0, experts, weights);` | The combine must come before this multiply, before `down_exps_b` and before `post_exp_norm` (`:2622`). |
| Read | `src/llama-graph.cpp:1761`, `ggml_tensor * llm_graph_context::build_lora_mm_id(` | Where `w`, `ids`, the per-expert scale (`w_s`, applied by `ggml_get_rows` on `ids`, `:1783`) and the NVFP4 precision (`:1779`) are bound; banks need per-bank scales and ids. |
| Read | `src/models/muse-spark.cpp:172`, `ggml_tensor * moe_out = build_moe_ffn(moe_inp,` and `:73` `layer.ffn_gate_exps = create_tensor(` | Muse: three expert tensors per layer, router logits as `probs_in`, `post_exp_norm`. Read only. |
| Read | `src/llama-arch.cpp:84`, `{ LLM_ARCH_MUSE_SPARK, "muse-spark" }` | Architecture name. |
| Edit | `src/llama-model-loader.cpp:1330`, `if (tensor_buft_overrides) {` | Override scan by tensor name: the placement of the bank tensors comes from here. The loader hook creates the cold bank under the stock name and registers the hot bank. |
| Read | `src/llama-model.cpp:2063`, `bool buffer_from_host_ptr_supported = props.caps.buffer_from_host_ptr;` | Why a device bank is a copy and a host bank keeps the mmap. |
| Edit | `src/llama-model.cpp:1897`, `MoE expert weight scales (per-expert, shape {n_expert})` | Per-expert scale tensors created next to the experts; banks split them. |
| Read | `src/llama-moe-cache.cpp:891`, `llama_moe_cache_lookup llama_moe_cache::build_lookup(` | Cache lookup for host-resident layers. |
| Read | `src/llama-moe-cache.cpp:949`, `ggml_tensor * llama_moe_cache::build_experts(` and `:958` the `ggml_add` merge | The existing two-part merge with zero reads; the model for the bank combine. |
| Read | `src/llama-moe-cache.cpp:452`, `one extra slot at the end, CUDA MMQ can read past the last expert` | Padding slot rule. |
| Read | `src/llama-moe-cache.cpp:185`, `a zero slot is used at most once per token` | Distinct zero slots per token. |
| Read | `src/llama-moe-cache.h:35`, `class llama_moe_cache {` | Interface; not edited. |
| Read | `ggml/src/ggml.c:3403`, `struct ggml_tensor * ggml_mul_mat_id(` and `:3401` the -1 rule | `mul_mat_id` shapes and the skip rule. |
| Read | `ggml/src/ggml-cpu/ggml-cpu.c:1672`, `if (i02 == -1) {` | The only backend that honors -1. |
| Read | `ggml/src/ggml-cuda/ggml-cuda.cu:2554`, `static void ggml_cuda_mul_mat_id(` | CUDA dispatch: few-row MMQ, MMVQ, MMQ, MMF, then the synchronizing fallback. |
| Read | `ggml/src/ggml-cuda/ggml-cuda.cu:2517`, `static bool ggml_cuda_mul_mat_id_needs_sync(` and `:3239` the graph-disable call | A bank type that reaches the fallback disables CUDA graphs. |
| Read | `ggml/src/ggml-cuda/ggml-cuda.cu:2143`, `const bool is_mul_mat_id = ffn_up->op == GGML_OP_MUL_MAT_ID` | Up, gate and GLU fusion that each bank chain keeps. |
| Read | `ggml/src/ggml-cuda/ggml-cuda.cu:345`, `info.devices[id].integrated = false;` | GB10 is not treated as integrated at this pin. |
| Read | `ggml/src/ggml-cuda/mmvq.cu:668`, `channel_x = ... ids[channel_dst]` and `:948` | CUDA indexes the matrix with the id, no -1 check. |
| Read | `ggml/src/ggml-cuda/mmvq.cu:281`, `int get_mmvq_mmid_max_batch(` and `ggml/src/ggml-cuda/mmvq.cuh:3`, `#define MMVQ_MAX_BATCH_SIZE 8` | Batch ceiling for the MMVQ path on Blackwell. |
| Read | `ggml/src/ggml-cuda/mmid.cu:57`, `if (expert_used == expert) {` | MMQ id grouping: one slot per expert per token. |
| Read | `ggml/src/ggml-cuda/mmq-few.cu:29`, `mmq_few_unit_size(` and `:891` the DGX Spark minimum columns | Few-row MMQ type list and its Spark tuning. |
| Read | `ggml/src/ggml-cuda/mmq.cu:127`, `const bool can_use_q4 = (type == GGML_TYPE_NVFP4` and `:395` `bool ggml_cuda_should_use_mmq(` | MMQ types and the native FP4 path. |
| Read | `ggml/src/ggml-cuda/common.cuh:62`, `#define GGML_CUDA_CC_DGX_SPARK 1210` and `:397` `static bool blackwell_mma_available(` | Device identification. |
| Read | `ggml/src/ggml-cuda/CMakeLists.txt:68`, `121a-real` | The architecture the Spark build targets. |
| Read | `common/arg.cpp:2729`, `{"-ot", "--override-tensor"}` and `:2752` `{"--moe-cache-mib"}` | Placement and cache options the banks use unchanged. |
| Edit | `src/CMakeLists.txt:37`, `llama-model-loader.cpp` | Source list: register the new unit. |

## Allowed paths

The verifier accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `src/llama-expert-banks.cpp`
- `src/llama-expert-banks.h`

Existing stock files (edit additively):

- `src/CMakeLists.txt`
- `src/llama-graph.cpp`
- `src/llama-graph.h`
- `src/llama-model-loader.cpp`
- `src/llama-model-loader.h`
- `src/llama-model.cpp`
- `src/llama-model.h`

## Protected paths

The verifier fails a diff that touches a path matching `^(?:src/(?!llama-graph\.|llama-model\.|llama-model-loader\.|llama-expert-banks\.|CMakeLists\.txt$)|include/|ggml/|common/|tools/)`, and fails any path outside the
allowlist. These stay read-only:

- `ggml/` (all kernels, `mmvq.cu`, `mmq.cu`, `mmq-few.cu`, the CPU backend): the component chooses ids and weights, never how a matmul runs
- `src/models/` (`muse-spark.cpp`, the DeepSeek files) and `src/llama-arch.cpp`: the architecture files keep asking for the stock tensor names; the loader hook answers
- `src/llama-moe-cache.cpp`, `src/llama-moe-cache.h`, `src/llama-context.cpp`: the cache and the scheduler keep their own state; the component hands them the cold bank
- `include/llama.h`, `common/`, `tools/`: no public parameter or flag change; the gate is an environment variable

## Not in stock at this pin

- No per-expert precision and no reader for `expert_precision.*` keys, `_exps_hot` and `_exps_cold` tensors or
  `expert_bank_map`. A stock engine asks for `blk.N.ffn_up_exps.weight` and fails on a banked pack.
- No CUDA support for `mul_mat_id` id -1 (CPU only), so the zero-slot rule is the portable one.
- No bank-aware placement: a layer's experts are one tensor, so one buffer type.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). `llama-graph.cpp` carries the MoE cache hooks and `llama-model.cpp` the
loader; keep the hooks small and put the logic in the new unit. Prefer additive, local hooks: observe through existing
callbacks and public queries, wrap a stock function, add an overload that preserves the existing signature, or add a
new file. When none of these works, make the smallest additive diff and name the file and the reason in the final
report.
