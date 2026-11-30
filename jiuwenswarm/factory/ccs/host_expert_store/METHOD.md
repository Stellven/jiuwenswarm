# Verification method

Run these checks in order and retain the diff, source pin, workload identity,
commands and outputs with the task.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run the capsule's unittest suite. Exercise a good diff, a commented and a missing INFO marker, a stats line missing a field, a protected-path edit, an inapplicable diff, a gate that enables by default, a gate without the literal `1` and a plain (uncached) gate read on the per-compute path. Replay the candidate's resident-set logic and `helpers/replay_policy.py` on the same synthetic trace under a small budget for each policy: compare hits, misses and evictions, assert `peak_bytes` at most the budget, assert a pinned expert is never evicted, and exercise an oversize expert and a pinned-full store. |
| 2 | native CC execution | Call `verify` on the owned checkout and diff. Require a passing `git apply --check`, the verifier path allowlist, the protected-path scan, an added default-off gate declaration, the three INFO marker signatures with every stats field named, and a `gate_unset_silence` result of `pass` or an explained `inconclusive`. Check by inspection what the scan cannot see: that the hook sits behind the static gate before any lock or map lookup, that eviction never selects a pinned key, that `DONTNEED` is issued only for ranges the store itself advised, and that the native bank check precedes everything else. |
| 3 | compile | Review the verifier's best-effort `g++ -fsyntax-only` result for new sources and headers. Then compile every changed translation unit under the configured engine build and link a runnable binary. `llama-mmap.cpp` compiles per platform (`__linux__` branch); build on the Spark, not only a desktop target. |
| 4 | runtime acceptance | Within each frozen configuration compare plain stock, patched gate unset and patched gate set via byte-identical greedy stdout. Run with `-lv 4 -lm mmap` and confirm the effective load mode. Use a repeat-demand workload that selects the same experts across steps. Require one active line, one stats line, positive `hits` and `advised_bytes`, and `peak_bytes` at most the admitted budget (`check_stats.py --admitted-bytes`). Run with `--moe-cache-mib` set and confirm `inactive (native moe cache configured)` and zero counters. Run with `-lm none` and confirm `inactive (not mapped)`. Confirm residency of the advised set with `mincore` or the page-residency tool, not the counters. |
| 5 | hardware measurement | If authorized, measure stock against the engaged store under the same frozen workload and placement with the factory's paired method. Record elapsed time, major faults, storage read bytes and the page-cache size. Report null or negative outcomes as measured. |

Use the [CC v2 Host command](VALIDATION.md) for a receipt. The equivalent native stdin packet is
`{"capability":"verify","inputs":{"checkout":"/owned/llama.cpp","diff_path":"/owned/candidate.diff"}}`.
Relative patch paths resolve from the native process working directory. Omitting
`diff_path` checks staged, unstaged and nonignored untracked edits against HEAD.
The verifier expects adjacent added C++ declarations equivalent to
`const char * gate = std::getenv("LLAMA_HOST_EXPERT_STORE");` and
`const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;`
(either may carry `static`). Use `LLAMA_LOG_INFO` with each required literal prefix in added lines:
`host_expert_store: active`, `host_expert_store: inactive (` and `host_expert_store: stats`. The stats literal must name every field in
`hits, misses, evictions, advised_bytes, peak_bytes`. For an existing part include the final declarations and log calls in the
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
cached `getenv` check. Inspect `gate_read_cached`: `sched_copy_experts` runs once per graph compute, so the gate must be a `static` read; a plain local `getenv` there is a failed check. In the gate-unset arm at `-lv 4`,
require the saved server log to pass:

```sh
python helpers/check_markers.py candidate-unset.server.log --name host_expert_store --expect-silent
python helpers/compare_outputs.py stock.stdout candidate-unset.stdout
```

Require all component marker lines to come from gate-set arms.

## Real effect: what to compare against

A component can be on and do nothing. Compare the candidate with stock under identical settings and report the
difference, including a null or negative one:

- Stock `-lm mmap` with the OS page cache alone (the default and the arm the store must beat).
- Stock `-lm mmap+mlock` only where the model fits; on a checkpoint larger than memory it cannot be the comparison.
- Stock with `--moe-cache-mib` at the same total memory, since the native bank also keeps experts warm on the GPU side.
- Same prompt, seed, `-ngl`, `-cmoe`, threads and context size in every arm; only `LLAMA_HOST_EXPERT_STORE` changes.

Match model, prompt, seed, request length, placement, load mode and every flag above between arms. Change only
`LLAMA_HOST_EXPERT_STORE`. Require the engagement counters in the stats line to be positive on a workload that should engage the
component before reading any timing.

## Resource admission

The budget is `min(requested, admitted)`. `admitted` is the host bytes the shared ledger grants after weights, KV, compute buffers and headroom; without a ledger it is `ggml_backend_dev_memory` free bytes minus 4 GiB of headroom. Zero admitted bytes means `inactive (no capacity)` and the stock path. `peak_bytes` is the largest resident-set size the store itself held and must never exceed the admitted budget; `check_stats.py --admitted-bytes` enforces it from the log.

## Gates

Plain-English pass and fail conditions for a node check and a release gate. Each is checkable from the diff, the
logs or the counters.

**Pass** when all of these hold:

- `peak_bytes` is at most the admitted budget in every run, and the budget in the active line is the admitted value.
- A replay with a pinned expert shows zero pinned evictions, and an oversize or pinned-full demand is counted as a miss and leaves the store unchanged.
- With `--moe-cache-mib` set, or a non-mapped load, the store is inactive with the stated reason and all counters are zero.
- With `LLAMA_HOST_EXPERT_STORE` unset, the `host_expert_store: ` prefix appears nowhere in a `-lv 4` server log, stdout is byte-identical to stock, and the diff shows only one cached `getenv` check on that path.
- With `LLAMA_HOST_EXPERT_STORE=1`, the log carries one `host_expert_store: active` or `host_expert_store: inactive (<reason>)` line and one `host_expert_store: stats` line whose fields satisfy the rules in `helpers/check_stats.py`.
- `verify` returns `done: true` with no failed check, and every `inconclusive` or `skipped` result has a written explanation.

**Fail** when any of these hold:

- A budget equal to the requested size when the ledger or free-memory fallback would grant less.
- Any `WILLNEED` or `DONTNEED` issued with the gate unset, or a lock, map or counter touched on the unset path of `sched_copy_experts`.
- A pinned expert evicted, or an advise call over a range the store did not admit.
- Residency claimed from counters without a page-residency check, or speed claimed from advised bytes.
- Any `host_expert_store: ` line with the gate unset, any extra work on the unset path (a counter read, an allocation, a lock, a log call) or any change to stock output.
- A claim of engagement from a log that has only `inactive (...)`, or counters that are all zero on a workload built to engage the component.
- A budget taken from the requested size alone, without the admission and fallback described under Resource admission.
- An edit outside the allowlist or inside a protected path, a diff that does not apply, or a syntax error in a new file.
- A speed or benefit claim without a same-flag stock comparison on the target hardware.
