# Rust custom engine workbench

Use this capsule with a Factory task that selects either an incremental ggml kernel port or a greenfield inference engine. Start both tracks by pinning the stock reference build, model/tokenizer, fixture identity, tensor checkpoints and tolerances, and greedy decode policy. Keep this policy fixed across candidate iterations.

## Incremental static library

1. Choose one kernel and capture its inputs and outputs with the stock engine. Include normal shapes, boundaries, odd dimensions, unsupported layouts and fallback paths.
2. Create a Cargo library with `[lib] crate-type = ["staticlib"]`. Export a small C ABI with integer status codes, fixed-width fields and explicit pointer, length, alignment and ownership rules. Put the implementation behind an unwind guard. Validate pointers and sizes before forming slices, and avoid transferring Rust allocations or Rust layout types across the ABI.
3. Pin cbindgen and regenerate the header as part of the build. Link the static archive for the ggml target architecture, and inspect global symbols and build flags. Call the export from one ggml dispatch hook when `AI4R_RUST_ENGINE=1` and the selected shapes are supported. On unset, zero, invalid value or unsupported dispatch, run stock. Preserve output ownership so a failed Rust call cannot commit partial data before fallback.
4. Build stock and candidate through the normal Factory/Lab build flow. Run the integration tests, a C link smoke test, and a deliberate Rust panic test. Exercise both enabled dispatch and stock fallback at the same call site.

## Greenfield engine

1. Bootstrap a Cargo workspace with a Rust binary crate, a CUDA source module built for SM121, and an emitted PTX artifact. Pin Rust, the CUDA toolkit and flags. Record model-format scope, allocator limits and kernel loading/launch parameters.
2. Bring up a stock adapter, the Rust scheduler, and one CUDA kernel at a time. Track device buffers and CUDA streams with explicit ownership, check launch/synchronization errors, and keep unsupported operations on an explicit reference path until ported.
3. Select the new engine only with `AI4R_RUST_ENGINE=1`. Keep the reference adapter callable in the same deployment for other values. Execute the same parity contract on both engines. Extend the tensor checkpoints as ownership moves from the stock adapter to Rust/CUDA.

Use `abs(candidate - reference) <= atol + rtol * abs(reference)` at every pinned tensor element and require identical greedy token IDs for all pinned decode steps. Check tensors before end-to-end generation so token agreement cannot conceal numerical drift. Keep architecture, source and run identities with the paired evidence. Time the candidate after it passes the correctness contract.
