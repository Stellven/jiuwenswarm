# Verification method

## Actor Workflow & Callable Tools

Use the actor's deterministic callable tools in your own session before editing or handing off:

1. **Anchor hooks with `backend.build_cpu_weight_repack.locate_hooks`** — pass `checkout` (and optional `patterns` / `globs`) to get exact `{file, line, symbol, text}` locations for CPU weight repack buffer traits and quantized kernel hooks (`ggml_backend_cpu_repack`, `supports_op`, `GGML_TYPE_IQ2_XXS`, `ggml_mul_mat_id`) without blind grepping.
2. **Keep edits surgical & off by default** — stay within the allowed source files, preserve stock behavior when `LLAMA_CPU_REPACK_IQ2_XXS` is unset/non-`1`, and follow the marker/invariant contract below.
3. **Self-verify with `backend.build_cpu_weight_repack.local_patch_check`** — validate `base_commit`, `head`, `diff_sha256`, changed paths, UTF-8/size limits, absence of merge-conflict markers, and lightweight syntax directly in your session.
4. **Source-only delivery boundary** — deliver the verified source diff/commit on your owned checkout for checker and Lab Manager custody; **no Factory Docker image build is required** in this specialist node.

Run these checks in order and retain the diff, source pin, workload identity,
commands and outputs with the task.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run the capsule's unittest suite. Exercise a good diff, a commented and a missing INFO marker, a stats line missing a field, a protected-path edit (the plain quants file), an inapplicable diff, a gate that enables by default, a gate without the literal `1` and a plain (uncached) gate read. Run `helpers/repack_reference.py`: round-trip the interleave for 4 and 8 bytes, require `bytes_out` equal to `bytes_in`, and compare the repacked toy gemv with the plain one. Replay the candidate's pack and unpack on the same synthetic blocks and compare bytes. |
| 2 | native CC execution | The CC checker runs `verify` on the owned checkout and diff. Require a passing `git apply --check`, the verifier path allowlist, the protected-path scan, an added default-off gate declaration, the three INFO marker signatures with every stats field named, and a `gate_unset_silence` result of `pass` or an explained `inconclusive`. Check by inspection what the scan cannot see: that the gated branch returns null when the gate is unset, that the full backing extent is reserved before buffer selection and allocation, that `supports_op` does no logging or allocation, and that the scalar reference reuses the plain decode. |
| 3 | compile | Review the verifier's best-effort `g++ -fsyntax-only` result for new sources and headers. Then compile every changed translation unit under the configured engine build and link a runnable binary. Build both with and without `GGML_CPU_REPACK`, and on a non-ARM target if one is available, because the new unit must compile where the kernels it names are absent. |
| 4 | runtime acceptance | Within each frozen configuration compare plain stock, patched gate unset and patched gate set via byte-identical greedy stdout on an IQ2_XXS checkpoint with CPU-lane experts (`-cmoe` or tensor overrides), with `-lv 4`. Require one active line, one stats line, positive `tensors`, equal `bytes_in` and `bytes_out`, zero `selfcheck_fail` and `bytes_out` at most the admitted cap (`check_stats.py --admitted-bytes`). Run once with a cap smaller than one tensor and confirm every tensor falls back (`fallback_tensors` equals the eligible count) and stdout is unchanged. Run a ragged expert-group shape through `test-backend-ops` or an equivalent. |
| 5 | hardware measurement | If authorized, measure CPU-lane decode time and expert-matmul time for stock against the repacked layout under the same frozen workload with the factory's paired method, and record host memory and load time (the repack copies). Report null or negative outcomes as measured. |

The checker retains the host receipt or captures the native JSON reply from stdout. The host packet reserves output_dir for artifact ports. This tool declares JSON outputs; redirect stdout to verify.json for a standalone receipt. The equivalent native stdin packet is
`{"capability":"verify","inputs":{"checkout":"/owned/llama.cpp","diff_path":"/owned/candidate.diff"}}`.
Relative patch paths resolve from the native process working directory. Omitting
`diff_path` checks staged, unstaged and nonignored untracked edits against HEAD.
The verifier expects adjacent added C++ declarations equivalent to
`const char * gate = std::getenv("LLAMA_CPU_REPACK_IQ2_XXS");` and
`const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;`
(either may carry `static`). Use `GGML_LOG_INFO` with each required literal prefix in added lines:
`cpu_weight_repack: active`, `cpu_weight_repack: inactive (` and `cpu_weight_repack: stats`. The stats literal must name every field in
`tensors, bytes_in, bytes_out, fallback_tensors, selfcheck_fail`. For an existing part include the final declarations and log calls in the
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
cached `getenv` check. Inspect `gate_read_cached`: `supports_op` runs for every operator during scheduling, so the gate must be a `static` read evaluated once. In the gate-unset arm at `-lv 4`,
require the saved server log to pass:

```sh
python helpers/check_markers.py candidate-unset.server.log --name cpu_weight_repack --expect-silent
python helpers/compare_outputs.py stock.stdout candidate-unset.stdout
```

Require all component marker lines to come from gate-set arms.

## Real effect: what to compare against

A component can be on and do nothing. Compare the candidate with stock under identical settings and report the
difference, including a null or negative one:

- Stock CPU lane with the plain IQ2_XXS dot (`ggml_vec_dot_iq2_xxs_q8_K`), same threads and placement.
- Stock repack-capable formats are not comparators: the claim is only for IQ2_XXS.
- Same prompt, seed, `-ngl`, `-cmoe`, `-t` and context size in every arm; only `LLAMA_CPU_REPACK_IQ2_XXS` changes.
- Report load time and resident memory with and without repack, since the repack buffer is a copy that the mapped plain tensor is not.

Match model, prompt, seed, request length, placement, load mode and every flag above between arms. Change only
`LLAMA_CPU_REPACK_IQ2_XXS`. Require the engagement counters in the stats line to be positive on a workload that should engage the
component before reading any timing.

## Resource admission and recovery

On the 128 GB unified-memory Spark, bound host admission by the smaller of Linux
`MemAvailable` and remaining cgroup bytes. Resolve the process's actual cgroup and every
finite ancestor limit, subtract current usage at that level, and floor at zero. Treat
`max` as unlimited only at that level. Preserve headroom (4 GiB on this pin) and account
for outstanding weights, KV and compute reservations once. Missing or invalid required
measurements disable the optional path with a reason. The backend free-memory query on
this pin returns total RAM. A snapshot can bound a request; only a shared debit held for
the allocation lifetime reserves capacity.

Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

## Implementation and evidence

1. Freeze tensor placement and register the new unit in the configured target. CUDA_Host can outrank ordinary host RAM. Use matched --no-host where needed and check the actual buffer type. Recognize the shared zero-size support probe without relaxing live host and stride checks. Keep supports_op pure. Build with repack on and off, and execute the packed CPU lane.

2. Acquire the shared grant before selecting and allocating the repack backing buffer. Include the whole allocation and padding and preserve plain mmap placement for rejected weights. Returning null from a late allocator can abort the load. If stock exposes no pre-placement grant, report the missing integration and use plain selection. Release lifetime charges after the final user.

3. For ordinary 3D MUL_MAT derive the weight matrix from the broadcast batch indices and byte strides. For MUL_MAT_ID use the selected expert and preserve skipped IDs. Compare distinct nonzero matrices and multiple batch ratios with the stock dot, including ragged groups and multiple workers. Toy round trips establish only byte layout. Compile and run both layouts against the plain dot. Verify the execution counter and model lifetime across empty probes and concurrent loads.

4. On upload self-check failure restore the original bytes and plain traits as one transaction, release the debit and report the reason. Exercise an injected mismatch and failed tracking allocation. Check that fallback executes the plain operator before any packed interpretation.

## Gates

Keep evidence for these component obligations with the candidate. The CC checker signs off the part at the stage the node requests.

**Pass** when all of these hold:

- Greedy stdout with the gate set equals stock byte for byte, and the repacked scalar kernel equals the plain dot on shared inputs, including a ragged expert group.
- `bytes_out` equals `bytes_in`, `selfcheck_fail` is zero, and `bytes_out` is at most the admitted cap.
- With a cap below one tensor every tensor falls back and the output is unchanged.
- With `LLAMA_CPU_REPACK_IQ2_XXS` unset, the `cpu_weight_repack: ` prefix appears nowhere in a `-lv 4` server log, stdout is byte-identical to stock, and the diff shows only one cached `getenv` check on that path.
- With `LLAMA_CPU_REPACK_IQ2_XXS=1`, the log carries one `cpu_weight_repack: active` or `cpu_weight_repack: inactive (<reason>)` line and one `cpu_weight_repack: stats` line whose fields satisfy the rules in `helpers/check_stats.py`.
- `verify` returns `done: true` with no failed check, and every `inconclusive` or `skipped` result has a written explanation.

**Fail** when any of these hold:

- Any change to the plain IQ2_XXS path or to another format's repack instance.
- A repacked tensor mapped from the file, a conversion that ignores the cap, or a cap taken from the request alone.
- Any log call, allocation or lock in `ggml_repack_get_optimal_repack_type` or `supports_op`, or a non-static gate read there.
- A speed claim without a same-flag CPU-lane comparison, or from the byte counters.
- Any `cpu_weight_repack: ` line with the gate unset, any extra work on the unset path (a counter read, an allocation, a lock, a log call) or any change to stock output.
- A claim of engagement from a log that has only `inactive (...)`, or counters that are all zero on a workload built to engage the component.
- A budget taken from the requested size alone, without the admission and fallback described under Resource admission.
- An edit outside the allowlist or inside a protected path, a diff that does not apply, or a syntax error in a new file.
- A speed or benefit claim without a same-flag stock comparison on the target hardware.
