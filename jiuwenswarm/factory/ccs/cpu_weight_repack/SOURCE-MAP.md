# Engine source map

Locate the following responsibilities in the assigned engine lineage. The paths below describe the stock viability pin.

Follow buffer selection and the shared zero-size support probe from the loader and model to the CPU repack buffer type. Distinguish selection, whole-buffer allocation, tensor initialization, upload and backend release. Read existing four-row traits in `ggml/src/ggml-cpu/repack.cpp` and the unchanged IQ2_XXS/Q8_K dot. Trace ordinary and expert matmul batch strides independently. The CPU backend CMake list controls linkage.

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
