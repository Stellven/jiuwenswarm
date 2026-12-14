# Rust custom engine workbench

Use this capsule with a Factory task that selects either an incremental ggml kernel port or a greenfield inference engine. Start both tracks by pinning the stock reference build, model/tokenizer, fixture identity, tensor checkpoints and tolerances, and greedy decode policy. Keep this policy fixed across candidate iterations.

## Incremental static library

1. Choose one kernel and capture its inputs and outputs with the stock engine. Include normal shapes, boundaries, odd dimensions, unsupported layouts and fallback paths.
2. Create a Cargo library with `[lib] crate-type = ["staticlib"]`. Export a small C ABI with integer status codes, fixed-width fields and explicit pointer, length, alignment and ownership rules. Put the implementation behind an unwind guard. Validate pointers and sizes before forming slices, and avoid transferring Rust allocations or Rust layout types across the ABI.
3. Pin cbindgen and regenerate the header as part of the build. Link the static archive for the ggml target architecture, and inspect global symbols and build flags. Call the export from one ggml dispatch hook when `AI4R_RUST_ENGINE=1` and the selected shapes are supported. On unset, zero, invalid value or unsupported dispatch, run stock. Preserve output ownership so a failed Rust call cannot commit partial data before fallback.
4. Build stock and candidate through the normal Factory/Lab build flow. Run the integration tests, a C link smoke test, and a deliberate Rust panic test. Exercise both enabled dispatch and stock fallback at the same call site.

### Run 2.1 on Grace ARM64

Use the incremental track and port one measured CPU kernel from llama.cpp
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Record its contribution to the
step critical path before designing the ABI. Rank the following options
against the frozen placement and choose one.

- **Quantized CPU offload.** Start at
  `ggml/src/ggml-cpu/arch/arm/quants.c:3696` (`ggml_vec_dot_iq2_xs_q8_K`) or
  `quants.c:752` (`ggml_vec_dot_mxfp4_q8_0`, same directory). The traits at
  `ggml/src/ggml-cpu/ggml-cpu.c:352,290` pair each weight format with its
  stock activation block. Use Rust `core::arch::aarch64` NEON for the selected
  block dot and keep scale, signed codebook or nibble decoding, exact block
  layout and strides. Check single-block, multi-block, alignment and fallback
  cases. Compare block outputs and expert output before comparing logits.
- **MoE top-k or residency scoring.** The main `build_moe_ffn` overload in
  `src/llama-graph.cpp:2252` selects experts with `ggml_argsort_top_k` at
  line 2372. Locate the existing CPU execution or scoring hook for the
  admitted placement. Port only the local score or CPU top-k operation
  behind one C ABI call. Preserve exact expert IDs, tie order and cache
  slot mapping, and compare routing weights with the pinned tolerances.
  Keep duplicate-across-token, near-tie, invalid-ID and fallback fixtures.
  Avoid copying GPU-resident scores to the host just to use the Rust path.

Build the `staticlib` for the same AArch64 target as ggml. Generate its C
header with cbindgen. Compile a C smoke program that includes the header and
links the archive with its reported native libraries. Run known-input, invalid
argument and injected-panic cases; require normal output and the reserved
panic status `-1` through the actual ABI. Link the same archive into the
configured engine target and exercise both stock and Rust routes. Keep
C caller buffers owned by the caller and publish an output only after success
so failed dispatch can safely fall back. Pin input and output digests, exact
routing/token IDs and `atol/rtol` for floating tensors. Collect a matched
stock-versus-Rust run before making a performance claim.

## Greenfield engine

1. Bootstrap a Cargo workspace with a Rust binary crate, a CUDA source module built for SM121, and an emitted PTX artifact. Pin Rust, the CUDA toolkit and flags. Record model-format scope, allocator limits and kernel loading/launch parameters.
2. Bring up a stock adapter, the Rust scheduler, and one CUDA kernel at a time. Track device buffers and CUDA streams with explicit ownership, check launch/synchronization errors, and keep unsupported operations on an explicit reference path until ported.
3. Select the new engine only with `AI4R_RUST_ENGINE=1`. Keep the reference adapter callable in the same deployment for other values. Execute the same parity contract on both engines. Extend the tensor checkpoints as ownership moves from the stock adapter to Rust/CUDA.

Use `abs(candidate - reference) <= atol + rtol * abs(reference)` at every pinned tensor element and require identical greedy token IDs for all pinned decode steps. Check tensors before end-to-end generation so token agreement cannot conceal numerical drift. Keep architecture, source and run identities with the paired evidence. Time the candidate after it passes the correctness contract.

### Run 4 on Bluezone x86-64 (`Granite-4.0-H-Tiny` Hybrid Mamba2 + MoE)

For x86-64 AVX2/FMA/AVX-VNNI targets running `LLM_ARCH_GRANITE_HYBRID` (`src/models/granite-hybrid.cpp`, ~90% Mamba2 SSM layers + MoE FFN with shared experts), use the incremental `staticlib` track against `llama.cpp` `9048bad8` and target one or more measured FP32 hotspots in `ggml/src/ggml-cpu/ops.cpp`:

- **Mamba2 1D depthwise convolution (`ggml_compute_forward_ssm_conv_f32`):** Stock `ops.cpp` runs a scalar `d_conv` dot loop (`nc == 4` for Granite-4.0-H-Tiny). Export a C-ABI `bluezone_granite_ssm_conv_f32(ir, nc, ncs, s, c, x)` specializing `nc == 4` with unrolled 4-way FMA accumulation and a generic fallback for other `nc`.
- **Mamba2 recurrent state scan (`ggml_compute_forward_ssm_scan_f32`):** Export `bluezone_granite_ssm_scan_mamba2_row_f32(nc, d_a, x_dt, s0, b, c, s_out)` with 8-way unrolled `mul_add` state update (`state = s0 * dA + B * x_dt`) and `C` dot product (`d_state = 128`).
- **RMSNorm + grouped `ssm_norm` (`ggml_compute_forward_rms_norm_f32`):** Export `bluezone_granite_rmsnorm_f32(n, x, w, y, eps)` supporting both unfused (`w == NULL`) and fused `GGML_RMS_NORM_FUSE_OP_MUL` paths.

Build the Rust `staticlib` (`opt-level = 3`, `lto = "thin"`, `codegen-units = 1`) via CMake with `RUSTFLAGS="-C target-cpu=native"` and `--release --locked --offline` (reusing `CARGO_TARGET_DIR` when set). Gate dispatch strictly behind `AI4R_RUST_ENGINE=1`, emit one canonical activation marker to `stderr` via `std::call_once`, and fall back cleanly to stock when unset, `0`, or invalid. Verify every exported kernel with a standalone C bit-exactness harness (`max_abs_err <= 1e-5` against scalar C reference) before running paired Stock vs Candidate greedy-parity and warmed throughput checks in the Lab.
