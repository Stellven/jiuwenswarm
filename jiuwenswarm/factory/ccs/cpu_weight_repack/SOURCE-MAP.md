# llama.cpp source map

Anchors were checked with grep in `~/predemo/llama.cpp-stock` at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Line numbers are those of that pin.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Edit | `ggml/src/ggml-cpu/repack.cpp:4930`, `static const ggml::cpu::tensor_traits * ggml_repack_get_o...` | Chooses a repack layout per tensor type and shape; returns null for unsupported types such as IQ2_XXS. Add the gated branch here. |
| Read | `ggml/src/ggml-cpu/repack.cpp:4956`, `static const ggml::cpu::repack::tensor_traits<block_iq4_n...` | Closest existing instance: a 4-row non-K block format with Q8_0 activations; IQ2_XXS uses Q8_K. |
| Read | `ggml/src/ggml-cpu/repack.cpp:3939`, `static block_iq4_nlx4 make_block_iq4_nlx4(block_iq4_nl * ...` | Reference for the four-row interleave of scales and quantized bytes. |
| Read | `ggml/src/ggml-cpu/repack.cpp:3974`, `static int repack_iq4_nl_to_iq4_nl_4_bl(struct ggml_tenso...` | Whole-tensor repack loop: row groups of four, blocks in order. |
| Read | `ggml/src/ggml-cpu/repack.cpp:4555`, `template <typename BLOC_TYPE, int64_t INTER_SIZE, int64_t...` | Traits template that binds a layout to its gemv, gemm and mul_mat_id kernels. |
| Read | `ggml/src/ggml-cpu/repack.cpp:4783`, `void forward_mul_mat_id(ggml_compute_params * params, ggm...` | Expert path: per-expert row groups consume the repacked layout. |
| Edit | `ggml/src/ggml-cpu/repack.cpp:5148`, `static enum ggml_status ggml_backend_cpu_repack_buffer_in...` | Tensor init picks the layout; first-use marker and per-tensor admission check go here. |
| Edit | `ggml/src/ggml-cpu/repack.cpp:5155`, `static void ggml_backend_cpu_repack_buffer_set_tensor(ggm...` | Converts bytes on upload; count `bytes_in`, `bytes_out` and run the sampled self-check here. |
| Edit | `ggml/src/ggml-cpu/repack.cpp:5173`, `static ggml_backend_buffer_t ggml_backend_cpu_repack_buff...` | Allocates through the plain CPU buffer, so the repack buffer is a heap copy and never an mmap; count live buffers here. |
| Edit | `ggml/src/ggml-cpu/repack.cpp:5196`, `bool supports_op(ggml_backend_dev_t, const struct ggml_te...` | Per-op eligibility; only F32 activations, host buffers, 2D and 3D weights. |
| Read | `ggml/src/ggml-cpu/repack.cpp:5243`, `ggml_backend_buffer_type_t ggml_backend_cpu_repack_buffer...` | The extra buffer type that CPU tensors may land in. |
| Edit | `ggml/src/ggml-cpu/repack.h:109`, `struct block_iq4_nlx4 {` | Interleaved block definitions; add `block_iq2_xxsx4` next to them. |
| Read | `ggml/src/ggml-cpu/arch/arm/quants.c:3634`, `void ggml_vec_dot_iq2_xxs_q8_K(int n, float * GGML_RESTRI...` | The plain NEON dot the repacked kernel must match, and the fallback. |
| Read | `ggml/src/ggml-common.h:384`, `} block_iq2_xxs;` | Plain block: one half scale plus `QK_K/8` uint16 values, 66 bytes. |
| Read | `ggml/CMakeLists.txt:152`, `option(GGML_CPU_REPACK` | Build option that compiles the repack buffer type in. |
| Read | `ggml/src/ggml-cpu/ggml-cpu.cpp:42`, `std::vector<ggml_backend_buffer_type_t> & ggml_backend_cp...` | Where the repack buffer type is offered to the loader. |
| Read | `src/llama-model.cpp:2064`, `bool is_default_buft = buft == ggml_backend_dev_buffer_ty...` | Only the default buffer type is mapped from the file; a repacked tensor is copied into RAM. |
| Read | `ggml/src/ggml-impl.h:126`, `#define GGML_LOG_INFO(...)` | Backend INFO log level. |

## Allowed paths

The verifier accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `ggml/src/ggml-cpu/repack-iq2-xxs.cpp`
- `ggml/src/ggml-cpu/repack-iq2-xxs.h`

Existing stock files (edit additively):

- `ggml/src/ggml-cpu/CMakeLists.txt`
- `ggml/src/ggml-cpu/repack.cpp`
- `ggml/src/ggml-cpu/repack.h`
- `ggml/src/ggml-cpu/arch/arm/repack.cpp`

## Protected paths

The verifier fails a diff that touches a path matching `^(?:src/|include/|tools/|common/|ggml/include/|ggml/src/ggml-(?!cpu/)|ggml/src/ggml-cpu/(?:quants\.c|ggml-cpu\.|ops\.|vec\.|arch/(?!arm/repack)))`, and fails any path outside the
allowlist. These stay read-only:

- `ggml/src/ggml-cpu/quants.c, ggml/src/ggml-cpu/arch/*/quants.c`: the plain `ggml_vec_dot_iq2_xxs_q8_K` path is the reference and the fallback; it must not change
- `ggml/src/ggml-cpu/ggml-cpu.cpp, ggml-cpu.c, ops.cpp, vec.cpp`: buffer-type registration, scheduling and the generic operators stay stock
- `ggml/src/ggml-cuda/, ggml/src/ggml-backend.cpp, ggml/src/ggml-quants.c`: GPU kernels, the scheduler and the quantizer are other components
- `src/, include/, tools/, common/`: no loader, graph, flag or server change; the repack decision is made inside the CPU backend

## Not in stock at this pin

- No IQ2_XXS repack path exists: `repack.cpp`, `repack.h` and `ggml-cpu.cpp` contain no `iq2_xxs` at this pin (checked with grep), so `ggml_repack_get_optimal_repack_type` returns null for it and the tensor keeps the plain layout. `ggml_vec_dot_iq2_xxs_q8_K` runs instead.
- No admission or byte cap exists on repack: the repack buffer allocates through the plain CPU buffer type for whatever tensors the loader assigns it.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). `repack.cpp` is a large shared file with per-architecture companions; add a new unit for the format's kernels and keep the edits in `repack.cpp` to one instance and one branch.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
