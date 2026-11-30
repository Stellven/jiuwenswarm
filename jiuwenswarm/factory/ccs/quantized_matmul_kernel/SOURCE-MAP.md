# llama.cpp source map

Anchors were checked with grep in `~/predemo/llama.cpp-stock` at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Line numbers are those of that pin.

| Access | Stock file and anchor | Purpose |
| --- | --- | --- |
| Edit | `ggml/src/ggml-cuda/mmvq.cu:281`, `int get_mmvq_mmid_max_batch(ggml_type type, int cc) {` | Largest expert-batch for MMVQ in `MUL_MAT_ID`, per type and architecture. Blackwell and Ada return the maximum for every type; the override table sits here. |
| Read | `ggml/src/ggml-cuda/mmvq.cu:173`, `static constexpr __host__ __device__ int get_mmvq_mmid_ma...` | Stock per-type table for Turing: IQ2_S, IQ3_S, IQ3_XXS, MXFP4, NVFP4, Q2_K, Q3_K only. IQ2_XXS is absent, so it takes the maximum. |
| Edit | `ggml/src/ggml-cuda/mmvq.cu:315`, `bool ggml_cuda_should_use_mmvq(enum ggml_type type, int c...` | Dense vector-versus-tile decision by batch width ne11; stock tunes Q2_K and Q3_K on Ada only. |
| Read | `ggml/src/ggml-cuda/mmvq.cu:99`, `MMVQ_PARAMETERS_GB10` | Existing GB10 launch parameters (warps and rows per block); the Spark already has a table. |
| Read | `ggml/src/ggml-cuda/mmvq.cu:457`, `static constexpr __host__ __device__ int calc_nwarps(ggml...` | Launch geometry by type, batch width and table. |
| Read | `ggml/src/ggml-cuda/mmvq.cu:52`, `case GGML_TYPE_IQ2_XXS: return vec_dot_iq2_xxs_q8_1;` | The IQ2_XXS vector dot the MMVQ path uses. |
| Edit | `ggml/src/ggml-cuda/mmvq.cu:1460`, `void ggml_cuda_mul_mat_vec_q(` | Vector path entry; the path-taken counter and the batch guard `dst->ne[2] <= get_mmvq_mmid_max_batch` live here. |
| Read | `ggml/src/ggml-cuda/mmvq.cuh:3`, `#define MMVQ_MAX_BATCH_SIZE 8` | Hard ceiling of the MMVQ kernels; an override must stay at or below it. |
| Read | `ggml/src/ggml-cuda/mmvq.cuh:9`, `int get_mmvq_mmid_max_batch(ggml_type type, int cc);` | Declaration to keep stable. |
| Edit | `ggml/src/ggml-cuda/mmq.cu:395`, `bool ggml_cuda_should_use_mmq(enum ggml_type type, int cc...` | Tile path eligibility by type, architecture, batch width and expert count. |
| Read | `ggml/src/ggml-cuda/mmq.cu:164`, `void ggml_cuda_mul_mat_q(` | Tile path entry; tile counter goes here. |
| Read | `ggml/src/ggml-cuda/mmq-few.cu:909`, `bool ggml_cuda_should_use_mmq_few(const ggml_tensor * src...` | Few-row MMQ route for small expert groups; part of the switch the sweep must cover. |
| Edit | `ggml/src/ggml-cuda/mmq-config-blackwell.cuh:1`, `ggml_cuda_mmq_get_config_blackwell(ggml_type type, int J,...` | Blackwell tile configuration table (tile width, warps and layout per type and batch width); a tile change belongs here and is checked by the sweep. |
| Edit | `ggml/src/ggml-cuda/ggml-cuda.cu:2451`, `static void ggml_cuda_mul_mat(ggml_backend_cuda_context &...` | Dense dispatch among MMVQ, MMQ and cuBLAS. |
| Edit | `ggml/src/ggml-cuda/ggml-cuda.cu:2554`, `static void ggml_cuda_mul_mat_id(ggml_backend_cuda_contex...` | Expert dispatch: where `MUL_MAT_ID` chooses vector, few-row tile, tile or the fallback. |
| Read | `ggml/src/ggml-cuda/ggml-cuda.cu:2252`, `static bool ggml_cuda_should_fuse_mul_mat_vec_q(const ggm...` | Fusion decisions that also read the switch; an override must agree with them. |
| Edit | `ggml/src/ggml-cuda/ggml-cuda.cu:3099`, `static void ggml_backend_cuda_free(ggml_backend_t backend) {` | Backend teardown: print the stats line once per CUDA backend. |
| Read | `ggml/src/ggml-cuda/ggml-cuda.cu:845`, `getenv("GGML_CUDA_PDL")` | Existing env-switch precedent in this backend, read at setup. |
| Read | `ggml/src/ggml-cuda/convert.cu:555`, `to_fp16_cuda_t ggml_get_to_fp16_cuda(ggml_type type) {` | Dequantize-then-cuBLAS fallback; the reference path that must still run when no quantized kernel applies. |
| Read | `tests/test-backend-ops.cpp:5863`, `struct test_mul_mat_id : public test_case {` | Backend op test that compares `MUL_MAT_ID` against the CPU reference with an NMSE limit. |
| Read | `ggml/src/ggml-cuda/CMakeLists.txt:115`, `file(GLOB   GGML_HEADERS_CUDA "*.cuh")` | Headers are globbed; a new `.cuh` needs no list edit. |
| Read | `ggml/src/ggml-impl.h:126`, `#define GGML_LOG_INFO(...)` | Backend INFO log level. |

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
