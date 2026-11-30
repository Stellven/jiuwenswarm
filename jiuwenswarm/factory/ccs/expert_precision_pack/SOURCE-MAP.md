# llama.cpp source map

Anchors were checked with grep in the pinned stock source (`llama.cpp-stock`) at
`9048bad8d6e3a0f9f1726e238e451181c7e02613` (b12493). Line numbers are those of that pin. This tool edits no engine
file: every row is Read. The format it writes is read by `weights.build_expert_precision_bank`.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Read | `src/models/muse-spark.cpp:73`, `layer.ffn_gate_exps = create_tensor(` | Muse expert tensors: `{n_embd_moe, n_ff_exp, n_expert}` for up, gate and down; the shapes the planner reads from the header. |
| Read | `src/models/muse-spark.cpp:172`, `ggml_tensor * moe_out = build_moe_ffn(moe_inp,` | The one call that consumes the three expert tensors of a layer. |
| Read | `src/llama-arch.cpp:84`, `{ LLM_ARCH_MUSE_SPARK, "muse-spark" }` | Architecture string that prefixes `expert_count`, `expert_used_count` and `block_count`. |
| Read | `src/llama-model.cpp:1897`, `MoE expert weight scales (per-expert, shape {n_expert})` | Per-expert `scale` tensors (NVFP4): split with their experts. |
| Read | `src/llama-quant.cpp:933`, `static bool tensor_requires_imatrix(` | IQ2_XXS needs an importance matrix, the hot types on the ladder do not. |
| Read | `src/llama-quant.cpp:598`, `new_type = GGML_TYPE_MXFP4;` | The only FP4 ftype rule in the quantizer (`MXFP4_MOE`). |
| Read | `src/llama-quant.cpp:560`, `if (arch == LLM_ARCH_MUSE_SPARK &&` | Muse-specific type bump of latent and attention-gate tensors to Q8_0; explains the q8_0 count in the pack. |
| Read | `tools/quantize/quantize.cpp:317`, `static bool parse_tensor_type(` | `--tensor-type name=type` syntax the hot-bank quantizer run uses. |
| Read | `tools/quantize/quantize.cpp:305`, `static ggml_type parse_ggml_type(` | Type names resolved from the ggml type table, so `mxfp4` and `nvfp4` are accepted. |
| Read | `ggml/include/ggml.h:258`, `GGML_TYPE_MXFP4 = 39` and `:259` `GGML_TYPE_NVFP4 = 40` | FP4-family type ids. |
| Read | `ggml/src/ggml-common.h:218`, `} block_mxfp4;` and `:226` `} block_nvfp4;` | Block layouts; the header reader's size table repeats them. |
| Read | `ggml/src/ggml.c:8037`, `case GGML_TYPE_NVFP4: result = quantize_nvfp4` | NVFP4 is encodable by `ggml_quantize_chunk`. |
| Read | `ggml/src/ggml.c:3403`, `struct ggml_tensor * ggml_mul_mat_id(` and `:3401` the -1 rule | `mul_mat_id` semantics the zero slots work around. |
| Read | `ggml/src/ggml-cpu/ggml-cpu.c:1672`, `if (i02 == -1) {` | The CPU backend honors id -1. |
| Read | `ggml/src/ggml-cuda/mmvq.cu:668`, `channel_x = ... ids[channel_dst]` | CUDA indexes the matrix with the id; no -1 check. |
| Read | `src/llama-moe-cache.cpp:452`, `one extra slot at the end, CUDA MMQ can read past the last expert` | Padding slot rule the pack's `zero_slots` copies. |
| Read | `src/llama-moe-cache.cpp:185`, `a zero slot is used at most once per token` | Zero-slot distinctness rule the default `zero_slots` copies. |
| Read | `gguf-py/gguf/gguf_writer.py:338`, `def add_tensor_info(` and `:417` `def write_tensor_data(` | Streaming write: infos first, data tensor by tensor. |
| Read | `gguf-py/gguf/quants.py:711`, `class MXFP4(__Quant` and `:762` `class NVFP4(__Quant` | gguf-py's own FP4 support (the tests use Q4_0 and Q8_0). |
| Read | `tools/gguf-split/gguf-split.cpp:243`, `gguf_set_val_u16(ctx_out, LLM_KV_SPLIT_NO, i_split);` | Split metadata gguf-py's `split_max_size` mirrors. |

## Allowed paths

The tool writes only under the caller's `out_dir` and reads the source and donor GGUFs. It never writes to the source.

## Protected paths

All of the llama.cpp tree. The tool has no engine diff to check; the builder capsule guards the engine side.

## Not in stock at this pin

- No per-expert precision: an `_exps` tensor is one tensor with one type, so a layer is the finest unit stock GGUF
  allows. No loader reads `expert_bank_map` or a `_hot` or `_cold` tensor; a stock engine fails to find
  `blk.N.ffn_up_exps.weight` in a banked pack, by design.
- `GGML_OP_MUL_MAT_ID` skips id -1 on CPU only.
