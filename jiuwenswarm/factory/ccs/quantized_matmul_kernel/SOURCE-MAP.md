# Engine source map

Locate the following responsibilities in the assigned engine lineage. The paths below describe the stock viability pin.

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

## Protected paths

The verifier fails a diff that touches a path matching `^(?:src/|include/|tools/|common/|ggml/include/|ggml/src/(?!ggml-cuda/)|ggml/src/ggml-cuda/(?:vecdotq|convert|common|fattn|mmid|mmvf|mmq-vec-dot|mmq-load-tiles|quantize)[^/]*$)`, and fails any path outside the
allowlist. These stay read-only:

- `ggml/src/ggml-cuda/vecdotq.cuh, mmq-vec-dot.cuh, mmq-load-tiles.cuh`: the block dot products and tile loads define the arithmetic; the component changes only which path runs and its tile shape
- `ggml/src/ggml-cuda/convert.cu, convert.cuh`: the dequantize fallback is the reference; it must not change
- `ggml/src/ggml-cuda/common.cuh, mmid.cu, mmvf.cu, quantize.cu, fattn*`: shared device helpers, the expert-ID prepass, float matvec, activation quantization and attention stay stock
- `ggml/src/ggml-backend.cpp and every other ggml backend`: scheduling and other backends are other components
- `src/, include/, tools/, common/`: no loader, graph, flag or server change

## Not in stock at this pin

- No IQ2_XXS entry exists in the `MUL_MAT_ID` switch table: `get_mmvq_mmid_max_batch_turing_plus` lists IQ2_S, IQ3_S, IQ3_XXS, MXFP4, NVFP4, Q2_K and Q3_K only, and `get_mmvq_mmid_max_batch` returns `MMVQ_MAX_BATCH_SIZE` for every type on Blackwell. Checked by reading both functions.
- No per-path counter and no override hook exist; the switch is compile-time `constexpr` selection plus the host functions above.

## High-churn files

The existing files listed above are scanned by the verifier for likely replacement of a function signature
(`high_churn_signatures`, informational). `ggml-cuda.cu` is a very large shared file; keep each hook to one call into `qmm-switch.cuh`. Device kernels are not touched.
Prefer additive, local hooks: observe through existing callbacks and public queries, wrap a stock function, add
an overload that preserves the existing signature, or add a new file. When none of these works, make the
smallest additive diff and name the file and the reason in the final report.
