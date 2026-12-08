# Verification method

## Actor Workflow & Callable Tools

Use the actor's deterministic callable tools in your own session before editing or handing off:

1. **Anchor hooks with `weights.build_checkpoint_reader.locate_hooks`** — pass `checkout` (and optional `patterns` / `globs`) to get exact `{file, line, symbol, text}` locations for GGUF metadata, tensor-weight map, and shard-offset indexing hooks (`gguf_init_from_file`, `llama_model_loader`, `weights_map`, `done_getting_tensors`) without blind grepping.
2. **Keep edits surgical & off by default** — stay within the allowed source files, preserve stock behavior when `LLAMA_CHECKPOINT_INDEX` is unset/non-`1`, and follow the marker/invariant contract below.
3. **Self-verify with `weights.build_checkpoint_reader.local_patch_check`** — validate `base_commit`, `head`, `diff_sha256`, changed paths, UTF-8/size limits, absence of merge-conflict markers, and lightweight syntax directly in your session.
4. **Source-only delivery boundary** — deliver the verified source diff/commit on your owned checkout for checker and Lab Manager custody; **no Factory Docker image build is required** in this specialist node.

Run these checks in order and retain the diff, source pin, workload identity,
commands and outputs with the task.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run the capsule's unittest suite. Exercise a good diff, a commented and a missing INFO marker, a stats line that omits a field, a protected-path edit, an inapplicable diff, a gate that enables by default and a gate without the literal `1`. Run `helpers/validate_ranges.py` on a synthetic GGUF: a clean directory, a truncated shard, an overlap and an alias. Replay the candidate's range index against it and compare every `range_of` and `expert_range` result with the helper's arithmetic. |
| 2 | native CC execution | The CC checker runs `verify` on the owned checkout and diff. Require a passing `git apply --check`, the verifier path allowlist, the protected-path scan, an added default-off gate declaration, the three INFO marker signatures with every stats field named, and a `gate_unset_silence` result of `pass` or an explained `inconclusive`. Check by inspection what the scan cannot see: that the build hook reads no tensor data, that hard problems throw only before the first consumer read, and that the stats line is printed once per load. |
| 3 | compile | Review the verifier's best-effort `g++ -fsyntax-only` result for new sources and headers. Then compile every changed translation unit under the configured engine build and link a runnable binary. The loader is compiled into every tool; a single signature change shows up as a link error in `llama-quantize` and the server. |
| 4 | runtime acceptance | Within one frozen configuration compare plain stock, patched gate unset and patched gate set via byte-identical greedy stdout, with `-lv 4`. Require one active line, one stats line, `tensors` equal to the model's tensor count and `bytes_indexed` equal to the sum of tensor sizes from `validate_ranges.py`. Run a deliberately truncated copy of a small model and confirm the load fails with a named tensor before decoding. Run once with `-lm mmap` and once with `-lm none` and confirm identical counts. |
| 5 | hardware measurement | Not a speed component. If authorized, record model load wall time with the gate unset and set under the same frozen workload and report the difference, including zero. The index must add no page-cache reads: trace reads and minor and major faults over the indexing interval. Confirm that no instruction touches tensor payloads; a zero major-fault count alone cannot show this. |

The checker retains the host receipt or captures the native JSON reply from stdout. The host packet reserves output_dir for artifact ports. This tool declares JSON outputs; redirect stdout to verify.json for a standalone receipt. The equivalent native stdin packet is
`{"capability":"verify","inputs":{"checkout":"/owned/llama.cpp","diff_path":"/owned/candidate.diff"}}`.
Relative patch paths resolve from the native process working directory. Omitting
`diff_path` checks staged, unstaged and nonignored untracked edits against HEAD.
The verifier expects adjacent added C++ declarations equivalent to
`const char * gate = std::getenv("LLAMA_CHECKPOINT_INDEX");` and
`const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;`
(either may carry `static`). Use `LLAMA_LOG_INFO` with each required literal prefix in added lines:
`checkpoint_reader: active`, `checkpoint_reader: inactive (` and `checkpoint_reader: stats`. The stats literal must name every field in
`tensors, shards, bytes_indexed, expert_tensors, rejected`. For an existing part include the final declarations and log calls in the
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
cached `getenv` check. Inspect `gate_read_cached`: the gate is read once while the loader is constructed, so a plain local read is acceptable here, but it must not sit in a per-tensor loop. In the gate-unset arm at `-lv 4`,
require the saved server log to pass:

```sh
python helpers/check_markers.py candidate-unset.server.log --name checkpoint_reader --expect-silent
python helpers/compare_outputs.py stock.stdout candidate-unset.stdout
```

Require all component marker lines to come from gate-set arms.

## Real effect: what to compare against

A component can be on and do nothing. Compare the candidate with stock under identical settings and report the
difference, including a null or negative one:

- Stock loader with the same `-lm` and `--check-tensors` setting. `--check-tensors` reads all tensor bytes; the index must not.
- Load wall time and major page faults during load, gate unset against gate set, on the same model and load mode.
- A truncated and an overlapping copy of a small GGUF: record the stock parser or loader rejection before the optional index exists. Exercise index-specific rejection on direct metadata fixtures.

Match model, prompt, seed, request length, placement, load mode and every flag above between arms. Change only
`LLAMA_CHECKPOINT_INDEX`. Require the engagement counters in the stats line to be positive on a workload that should engage the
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

1. Build the directory after shard metadata is complete. Pin each shard's identity and alignment, borrow names only within loader lifetime, check offsets and extents without overflowing, and publish the immutable index atomically. Read metadata only. Compare every tensor and expert extent with an independent directory reader, including the last down-projection block and a delayed lookup across retirement.

2. Distinguish the producer of each rejection. The stock GGUF parser enforces sequential padded offsets, known types and unique names. The loader rejects truncation before the index hook. Exercise aliases, unknown sizes, overlap and misalignment separately with in-memory metadata where appropriate. Stock failures need no component marker. Logical duplication in the loader differs from aliased GGUF offsets.

3. Obtain a real shared metadata reservation before constructing the index or growing any container. Include owner, shard alignment storage, actual vector capacities and transient growth below 1 MiB. Return the debit on all exits. With no ledger on stock, report inactive and retain stock loading. Inject a refused grant and a targeted allocation failure with fitting disabled in every arm.

4. For expert slices verify contiguous 3D layout, positive count, exact divisibility and agreement with nb[2]. Reject invalid IDs. done_getting_tensors precedes mapping and load_all_data. Its stats describe directory construction. Check successful model loading separately.

## Gates

Keep evidence for these component obligations with the candidate. The CC checker signs off the part at the stage the node requests.

**Pass** when all of these hold:

- A truncated shard, an overlapping pair and a misaligned offset each fail the load with a message naming the tensor, before any decode step.
- `tensors` and `bytes_indexed` in the stats line equal the values computed independently from the GGUF directory, and `rejected` equals the soft findings.
- With `LLAMA_CHECKPOINT_INDEX` unset, the `checkpoint_reader: ` prefix appears nowhere in a `-lv 4` server log, stdout is byte-identical to stock, and the diff shows only one cached `getenv` check on that path.
- With `LLAMA_CHECKPOINT_INDEX=1`, the log carries one `checkpoint_reader: active` or `checkpoint_reader: inactive (<reason>)` line and one `checkpoint_reader: stats` line whose fields satisfy the rules in `helpers/check_stats.py`.
- `verify` returns `done: true` with no failed check, and every `inconclusive` or `skipped` result has a written explanation.

**Fail** when any of these hold:

- Any read, hash or page touch of tensor data by the index, visible as extra major faults during load or in the diff.
- A tied or duplicated tensor rejected as an overlap, or a loadable stock model that now fails to load.
- A changed loader signature or any edit to `llama-model.cpp`, `gguf.cpp` or the mapping layer.
- Any `checkpoint_reader: ` line with the gate unset, any extra work on the unset path (a counter read, an allocation, a lock, a log call) or any change to stock output.
- A claim of engagement from a log that has only `inactive (...)`, or counters that are all zero on a workload built to engage the component.
- A budget taken from the requested size alone, without the admission and fallback described under Resource admission.
- An edit outside the allowlist or inside a protected path, a diff that does not apply, or a syntax error in a new file.
- A speed or benefit claim without a same-flag stock comparison on the target hardware.
