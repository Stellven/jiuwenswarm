# Rust workbench checks

Use the CC v2 stdin packet `{"capability":"…","inputs":{…}}`. The runner reads task-owned sources and compares submitted tensor and token vectors. Require passing `outputs.done` and review build and runtime results against the same candidate and fixtures.

## Workspace preflight

`preflight` takes the task-owned `checkout`, a `config` object and a `gate` object. All path values below are relative to checkout. The crate must contain `Cargo.toml` and `tests/parity.rs`, with Cargo integration tests named `tensor_parity` and `greedy_token_parity`.

- Incremental config has `mode: "incremental"`, `crate`, C ABI `symbol`, generated `header` path and ggml `dispatch` source path. Put cbindgen config at `<crate>/cbindgen.toml` and use the manifest's lib path or `src/lib.rs`. The exported function follows this source-checkable boundary pattern. The reserved panic status is `-1`. The payload can have a destructor that panics, so the error arm discards it without running that destructor.

  ```rust
  #[unsafe(no_mangle)]
  pub extern "C" fn ai4r_kernel() -> i32 {
      match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
          kernel_impl()
      })) {
          Ok(status) => status,
          Err(payload) => { std::mem::forget(payload); -1 }
      }
  }
  ```

- Greenfield config has `mode: "greenfield"`, `crate` in the root Cargo workspace, a Cargo binary `entrypoint`, `cuda` and `ptx` paths and a `kernel` symbol present in both sources. PTX targets `sm_121`. Use `std::env::var` or `std::env::var_os` in the engine entry point.
- The gate contains `env: "AI4R_RUST_ENGINE"`, route `rust` for `"1"`, and the baseline route for `unset`, `"0"` and `invalid`. The baseline route is `stock` for incremental or `stock_adapter` for greenfield. Populate it from actual dispatch probes.

For incremental dispatch preflight, use a null-safe comparison such as
`if (gate && std::strcmp(gate, "1") == 0)` after reading
`std::getenv("AI4R_RUST_ENGINE")` into `gate`. Trace that decision to the
actual call, and verify status-based fallback with enabled, unset, zero and
invalid inputs. Run the AArch64 C-link smoke against the same archive and
generated header used by the engine.

Inspect the compiled static archive with `nm`, compare the generated header to the linked C call site and exercise an injected panic and status recovery through the ABI. Verify effective build flags permit unwinding, including Cargo config and environment overrides. Source checks cover the documented wrapper pattern and integration-test entry points. Use compiled tests to check pointer validity, ABI layout, actual gate branches and harness correctness. For greenfield, retain a build and a kernel launch receipt identifying the loaded PTX.

## Numerical parity

`check_parity` takes `policy` and `evidence`. Pin `reference_sha256`, `candidate_sha256` and `fixture_sha256` in the policy and bind the same identities in the evidence. The task fixes `atol`, `rtol` and coverage before evaluation. Each object also carries `cases`, keyed by case ID.

- A policy case is `{"tensors":{"logits":[1,3]},"greedy_steps":2}`. Each tensor value is its expected shape. Use `[]` for scalar checkpoints.
- The corresponding evidence case is `{"tensors":{"logits":{"shape":[1,3],"reference":[1,2,3],"candidate":[1,2,3]}},"reference_tokens":[2,1],"candidate_tokens":[2,1]}`. Flatten tensors in the agreed layout and use JSON numbers.
- `verify` combines preflight and parity. Use receipt-bound stock and candidate artifacts to establish their identities. The comparator checks the recorded digest fields and exact case/tensor coverage, finite values and per-element and token parity.
