# Verification method

## Actor Workflow & Callable Tools

Use the actor's deterministic callable tools in your own session before editing or handing off:

1. **Anchor hooks with `backend.build_quantized_matmul_kernel.locate_hooks`** — pass `checkout` (and optional `patterns` / `globs`) to get exact `{file, line, symbol, text}` locations for CUDA quantized matmul and grouped-expert dispatch hooks (`ggml_cuda_op_mul_mat_vec_q`, `ggml_cuda_mul_mat_id`, `mmvq`, `mmq`) without blind grepping.
2. **Keep edits surgical and honor the pinned activation policy** — stay within the allowed source files and preserve stock behavior on the disabled path. The examples below use `default_off`. When the node pins `default_on`, unset enables the override on eligible inputs and `LLAMA_QMM_SWITCH=0` takes the quiet stock path. Expect the `env_gate_default_on` source row and inspect the explicit zero path by hand.
3. **Self-verify with `backend.build_quantized_matmul_kernel.local_patch_check`** — validate `base_commit`, `head`, `diff_sha256`, changed paths, UTF-8/size limits, absence of merge-conflict markers, and lightweight syntax directly in your session.
4. **Source-only delivery boundary** — deliver the verified source diff/commit on your owned checkout for checker and Lab Manager custody; **no Factory Docker image build is required** in this specialist node.

## Run 2.1 kernel experiments

Use [µSmith §4.1 and Appendix H](https://arxiv.org/html/2612.02898v1) to
identify whether the pinned expert path waits on weight loads, handoff or
compute. Hold the pack, residency, shape and selected expert IDs fixed for a
paired trial. Change one mechanism, check numerical outputs, then time the
un-instrumented run with the same placement.

- **SM121, IQ2_XS and MXFP4.** Follow [SOURCE-MAP.md](SOURCE-MAP.md) from
  dense and expert dispatch to the MMVQ and MMQ specializations. In MMVQ, try
  cooperative, aligned vector loads of contiguous weight blocks into a
  CTA-local shared-memory tile when sibling work can reuse them. In MMQ,
  compare the pinned loader/precision paths before adding staging around a
  candidate specialization. Preserve IQ2_XS codebook, signs and sub-block
  scales, and MXFP4 nibbles, E8M0 scaling and precision selection. Use a
  block-safe scalar or stock tail for alignment, stride and partial tiles.
  Keep the stock dot products as the oracle. Measure DRAM transactions,
  shared footprint, bank conflicts, spills and occupancy. Drop staging when
  a batch-one path has insufficient reuse or when it reduces occupancy
  enough to lose step latency. Avoid adding a host sync or lifting an
  eligibility ceiling to force the candidate to run.
- **Grace ARM64 CPU offload.** Use `verify` with `target: arm64_cpu` and the
  actual CPU-resident expert placement. Compare an aligned NEON block loop
  against stock. Test SVE separately only when the deployment provides it,
  using vector-length-agnostic predication for tails and retaining NEON
  or stock dispatch when unavailable. Keep the IQ2_XS/Q8_K and MXFP4/Q8_0
  contracts and the stock scalar/reference path. Cache the exact
  `LLAMA_QMM_SWITCH` decision at CPU backend initialization, before worker
  dispatch. For this target, a plain C getenv in initialization needs
  checker confirmation that worker calls never repeat it. Do not conflate
  CPU offload gains with changes in GPU residency.

For both targets, use one fixture group per format and backend, covering
dense and expert operations, nonaligned and boundary sizes, repeated expert
IDs across tokens and empty groups. Use `switch_sweep.py cases --block 256`
for IQ2_XS and `--block 32` for MXFP4. Preserve the configured backend-op
reference and run the comparator against exact case coverage. Time the
actual format path after proving path engagement, numerical parity and stock
fallthrough. The switch-only workflow below still applies to a switch task.

Run these checks in order and retain the diff, source pin, workload identity,
commands and outputs with the task.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run the capsule's unittest suite. Exercise a good diff, a commented and a missing INFO marker, a stats line missing a field, a protected-path edit (the block dot-product header), an inapplicable diff, a gate that enables by default, a gate without the literal `1` and a plain (uncached) gate read, which fails here. Generate the sweep with `helpers/switch_sweep.py cases` for the format and threshold, run the candidate's decision functions over the sweep on the host and assert that each dense or expert decision agrees with the corresponding fusion and sync checks and never exceed the ceiling. Compare reference and candidate outputs with `switch_sweep.py compare`. |
| 2 | native CC execution | The CC checker runs `verify` on the owned checkout and diff. Require a passing `git apply --check`, the verifier path allowlist, the protected-path scan, an added default-off gate declaration, the three INFO marker signatures with every stats field named, and a `gate_unset_silence` result of `pass` or an explained `inconclusive`. Check by inspection what the scan cannot see: that the gate is a `static` read before any counter, that all three decision sites share one lookup, that no override exceeds the ceiling and that `ggml-cuda.cu` changes are single calls. |
| 3 | compile | Review the verifier's best-effort `g++ -fsyntax-only` result for new sources and headers. Then compile every changed translation unit under the configured engine build and link a runnable binary. `.cu` and `.cuh` files that contain device code cannot be syntax-checked by the verifier's host `g++`; only the host-only `qmm-switch.cuh` is. Compile the whole backend with `nvcc` for `sm_121`. |
| 4 | runtime acceptance | Within each frozen configuration compare plain stock, patched gate unset and patched gate set on an IQ2_XXS MoE checkpoint with `-lv 4 -ngl 99`: byte-identical greedy stdout for gate unset against stock, and exact greedy text for the gate-set parity arm; apply numeric tolerances to tensor outputs. Run `test-backend-ops` `MUL_MAT_ID` and `MUL_MAT` for IQ2_XXS over the sweep with the gate set. Require one active line, one stats line, positive `switch_changed` and `calls`, and `vector_path` plus `tile_path` plus `fallback_path` accounting for the calls. Run a workload whose batch widths never cross the override and require `switch_changed` of zero. |
| 5 | hardware measurement | If authorized, measure decode and prefill throughput for stock against the engaged table under the same frozen workload and placement with the factory's paired method, across at least two batch widths. A threshold that helps decode and hurts prefill is a negative result for the prefill arm. Report null or negative outcomes as measured. |

The checker retains the host receipt or captures the native JSON reply from stdout. The host packet reserves output_dir for artifact ports. This tool declares JSON outputs; redirect stdout to verify.json for a standalone receipt. The equivalent native stdin packet is
`{"capability":"verify","inputs":{"checkout":"/owned/llama.cpp","diff_path":"/owned/candidate.diff"}}`.
Relative patch paths resolve from the native process working directory. Omitting
`diff_path` checks staged, unstaged and nonignored untracked edits against HEAD.
The verifier expects adjacent added C++ declarations equivalent to
`const char * gate = std::getenv("LLAMA_QMM_SWITCH");` and
`const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;`
(either may carry `static`). Use `GGML_LOG_INFO` with each required literal prefix in added lines:
`quantized_matmul_kernel: active`, `quantized_matmul_kernel: inactive (` and `quantized_matmul_kernel: stats`. The stats literal must name every field in
`calls, vector_path, tile_path, fallback_path, switch_changed`. For an existing part include the final declarations and log calls in the
candidate diff, rather than relying on strings outside the diff. The static gate and marker scans check source
shape. Inspect control flow and use runtime acceptance to establish their behavior. The syntax probe checks an
isolated overlay of the patched files.

Any failed check makes verifier `done` false. A skipped syntax probe permits static completion and supplies no
compile evidence. A fixture pass establishes fixture coverage. An apply pass establishes applicability. A
configured compile establishes compilation and linking. Use runtime acceptance for parity, activation and
observed fallback. Use hardware measurement for a speed claim. Do not infer runtime engagement, output parity,
the component's own invariants or speed from a fixture, a native signature check or a compile.

## Gate-unset silence check

Inspect `verify` result `gate_unset_silence` and trace any inconclusive call through the local code and its
callers. Review first use, fallback and teardown for an early stock return with no component work beyond one
cached `getenv` check. Inspect `gate_read_cached`: `ggml_cuda_should_use_mmvq` and `get_mmvq_mmid_max_batch` run for every matmul and every fusion check, so the gate must be a `static` read evaluated once, and no counter may be touched before it. In the gate-unset arm at `-lv 4`,
require the saved server log to pass:

```sh
python helpers/check_markers.py candidate-unset.server.log --name quantized_matmul_kernel --expect-silent
python helpers/compare_outputs.py stock.stdout candidate-unset.stdout
```

Require all component marker lines to come from gate-set arms.

## Real effect: what to compare against

A component can be on and do nothing. Compare the candidate with stock under identical settings and report the
difference, including a null or negative one:

- Stock CUDA backend with the unmodified switch (`get_mmvq_mmid_max_batch` returning `MMVQ_MAX_BATCH_SIZE` on Blackwell), same `-ngl`, `-cmoe`, `-b`, `-ub` and flash-attention flags.
- Stock with `GGML_CUDA_FORCE_MMQ` or `GGML_CUDA_FORCE_CUBLAS` builds are not matched comparators; they change more than the switch.
- Same prompt, seed, context size and batch settings in every arm; only `LLAMA_QMM_SWITCH` (and its table) changes.
- Serving flags such as `-ub` change the batch widths the switch sees; match them before attributing a difference to the override.

Match model, prompt, seed, request length, placement, load mode and every flag above between arms. Change only
`LLAMA_QMM_SWITCH`. Require the engagement counters in the stats line to be positive on a workload that should engage the
component before reading any timing.

## Resource admission and recovery

Bound the host table at setup and preserve the compiled kernel ceiling. Include any change in backend scratch demand in the workload measurements.

Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

## Implementation and evidence

1. Generate distinct expert IDs within each token; use one selected ID for single-expert cases. Keep repeated IDs across tokens, uneven groups and unused experts. Execute the generated shapes with real backend operators when authorized. Compare uniquely tagged expert matrices and independently dequantized FP64 references, including fused launches, fallback, graph sync and the compiled ceiling.

2. Treat the sweep helper as a case generator and numerical comparator. Use paired device timing to choose each threshold. Preserve stock eligibility and few-row priority; normalize external 121 to the pinned internal 1210. Reject an invalid table atomically with a reason. An illustrative threshold, a Q8_0 completion smoke or a CPU syntax receipt cannot establish IQ2_XXS MoE server acceptance or tuning.

3. Count one final host submission per eligible operation. Keep speculative dispatch predicates pure. Require vector_path + tile_path + fallback_path == calls and switch_changed <= calls. Use an engaged control and a separate unchanged control with positive calls and zero changed decisions. Compare greedy text exactly and numeric tensors using the declared NMSE.

4. Give counters and reporting the same lifetime. For the process aggregate, emit one final stats row after all participating backends retire. An unused probe teardown cannot report early or consume activation. Exercise two backends plus a probe and distinguish host submissions from graph replays.

## Gates

Keep evidence for these component obligations with the candidate. The CC checker signs off the part at the stage the node requests.

**Pass** when all of these hold:

- `vector_path + tile_path + fallback_path` accounts for `calls` and `switch_changed` is positive when batch widths cross the override and zero when they do not.
- At every sweep boundary (block edge, switch point, tile edge, empty and single-expert groups) the kernels match the dequantize reference within the NMSE limit.
- Each decision function agrees with fusion and sync checks for its operation over the sweep. Require evidence for both operation classes before sharing a threshold.
- With `LLAMA_QMM_SWITCH` unset, the `quantized_matmul_kernel: ` prefix appears nowhere in a `-lv 4` server log, stdout is byte-identical to stock, and the diff shows only one cached `getenv` check on that path.
- With `LLAMA_QMM_SWITCH=1`, the log carries one `quantized_matmul_kernel: active` or `quantized_matmul_kernel: inactive (<reason>)` line and one `quantized_matmul_kernel: stats` line whose fields satisfy the rules in `helpers/check_stats.py`.
- `verify` returns `done: true` with no failed check, and every `inconclusive` or `skipped` result has a written explanation.

**Fail** when any of these hold:

- A counter, lock or table lookup executed with the gate unset, or a gate read that is not `static` in a decision function.
- An override above the kernel ceiling, an override that was not measured by a sweep, or a decision site that does not use the shared lookup.
- Any change to a device kernel, a dot-product helper or the dequantize fallback.
- A throughput claim from one batch width, or without matching `-ub` and the other serving flags.
- Any `quantized_matmul_kernel: ` line with the gate unset, any extra work on the unset path (a counter read, an allocation, a lock, a log call) or any change to stock output.
- A claim of engagement from a log that has only `inactive (...)`, or counters that are all zero on a workload built to engage the component.
- A budget taken from the requested size alone, without the admission and fallback described under Resource admission.
- An edit outside the allowlist or inside a protected path, a diff that does not apply, or a syntax error in a new file.
- A speed or benefit claim without a same-flag stock comparison on the target hardware.

## GB10 Between-Kernel & CUDA Graph Playbook (uSmith Blackwell Lessons)

- **Between-kernel boundaries > single-kernel micro-tuning:** On Blackwell MoE decode, eliminating kernel-boundary HBM round-trips and host syncs saves >2x more latency than isolated matmul micro-tuning.
- **Preserve whole-step CUDA Graph capture:** Never introduce per-layer host synchronization inside ggml_cuda_mul_mat_id or get_mmvq_mmid_max_batch on decode (atch=1..8).
- **Target GGML_TYPE_IQ2_XS and GGML_TYPE_MXFP4:** Prioritize in-register dequantization and mmvq / mmq-few dispatch for Uniform IQ2_XS (94.04 GB, full GPU offload) and selective MXFP4 packs.
- **Negative results (DO NOT repeat):**
  - Do NOT fuse full Attention + MoE into one megakernel (causes register/icache pressure regression, +244 us in uSmith).
  - Do NOT fuse MoE gate/up and down GEMMs into a single persistent kernel when overlapping pairs drain earlier (+68 us regression).
  - Always gate behind LLAMA_QMM_SWITCH=1 and emit GGML_LOG_INFO("quantized_matmul_kernel: active ...") visible at -lv 3.
