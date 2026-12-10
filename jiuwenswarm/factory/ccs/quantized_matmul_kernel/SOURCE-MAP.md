# Engine source map

Locate the following responsibilities in the assigned engine lineage. The line numbers below refer to `9048bad8d6e3a0f9f1726e238e451181c7e02613`.

| Source at pin | IQ2_XS and MXFP4 anchor |
| --- | --- |
| `ggml/src/ggml-cuda/ggml-cuda.cu:2517,2554` | `ggml_cuda_mul_mat_id_needs_sync` and `ggml_cuda_mul_mat_id` must agree on capture-safe routing. |
| `ggml/src/ggml-cuda/mmvq.cu:36,628,1359,1407` | Device dot selection, shared staging candidate in `mul_mat_vec_q`, and MXFP4 / IQ2_XS vector dispatch. |
| `ggml/src/ggml-cuda/mmq.cu:54,73,164,395` | IQ2_XS Q8 and MXFP4 Q4/Q8 cases, `ggml_cuda_mul_mat_q` entry and `ggml_cuda_should_use_mmq` eligibility. Trace tile-loader selection at `mmq.cuh:693,730,752` (same directory). |
| `ggml/src/ggml-cuda/vecdotq.cuh:310,1146` | Read-only dot semantics in `vec_dot_mxfp4_q8_1` and `vec_dot_iq2_xs_q8_1`. |
| `ggml/src/ggml-cpu/arch/arm/quants.c:752,3696` | Grace CPU anchors `ggml_vec_dot_mxfp4_q8_0` and `ggml_vec_dot_iq2_xs_q8_K`, including stock NEON/generic paths. |
| `ggml/src/ggml-cpu/ggml-cpu.c:290,352,1495,1566` | CPU type traits, expert chunk kernel and `ggml_compute_forward_mul_mat_id`. Keep existing strides, type selection and worker behavior. |

Follow dense and expert dispatch in the CUDA backend through MMVQ, few-row MMQ, MMQ, fusion predicates and the cuBLAS fallback. Locate the compiled MMVQ ceiling and the conversion from external compute capability to device cc. Read the backend-op test's expert-ID restrictions and numerical oracle. Trace temporary backend probes and final process retirement before choosing a counter owner.

## Allowed paths

The verifier accepts a diff only when every changed path is one of these. New files have no stock anchor.

New files:

- `ggml/src/ggml-cuda/qmm-switch.cuh`

Existing stock files (edit additively):

- `ggml/src/ggml-cuda/ggml-cuda.cu`
- `ggml/src/ggml-cuda/mmq-config-blackwell.cuh`
- `ggml/src/ggml-cuda/mmq.cu`
- `ggml/src/ggml-cuda/mmvq.cu`
- `ggml/src/ggml-cuda/mmvq.cuh`

With `target: arm64_cpu`, the verifier accepts only
`ggml/src/ggml-cpu/arch/arm/quants.c` and
`ggml/src/ggml-cpu/ggml-cpu.c`. The ARM implementation must touch the former.
CUDA and ARM changes use separate candidate diffs.

## Protected paths

These stay read-only:

- `ggml/src/ggml-cuda/vecdotq.cuh, mmq-vec-dot.cuh, mmq-load-tiles.cuh`: the block dot products and tile loads define the arithmetic; the component changes only which path runs and its tile shape
- `ggml/src/ggml-cuda/convert.cu, convert.cuh`: the dequantize fallback is the reference; it must not change
- `ggml/src/ggml-cuda/common.cuh, mmid.cu, mmvf.cu, quantize.cu, fattn*`: shared device helpers, the expert-ID prepass, float matvec, activation quantization and attention stay stock
- `ggml/src/ggml-backend.cpp and every backend outside the selected target`: scheduling and other backends are other components
- `src/, include/, tools/, common/`: no loader, graph, flag or server change

## Not in stock at this pin

- No IQ2_XXS entry exists in the `MUL_MAT_ID` switch table: `get_mmvq_mmid_max_batch_turing_plus` lists IQ2_S, IQ3_S, IQ3_XXS, MXFP4, NVFP4, Q2_K and Q3_K only, and `get_mmvq_mmid_max_batch` returns `MMVQ_MAX_BATCH_SIZE` for every type on Blackwell. Checked by reading both functions.
- No per-path counter and no override hook exist; the switch is compile-time `constexpr` selection plus the host functions above.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). `ggml-cuda.cu` is a very large shared file; keep each hook to one call into `qmm-switch.cuh`. For switch-only candidates, leave device kernels stock. For an admitted kernel experiment, localize staging changes to the selected specialization.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
