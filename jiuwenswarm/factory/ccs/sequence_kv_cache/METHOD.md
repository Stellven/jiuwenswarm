# Verification method

Run these checks in order and retain the diff, source pin, workload identity,
commands and outputs with the task.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run the capsule's unittest suite. Exercise a good diff, a commented and a missing INFO marker, a stats line missing a field, a protected-path edit (the KV cache source), an inapplicable diff, a gate that enables by default, a gate without the literal `1` and a plain (uncached) gate read. Replay the candidate's estimate and clamp against `helpers/kv_ledger.py` on synthetic layer widths: compare `bytes_per_cell`, the admitted `n_ctx` in 256-cell steps and the per-sequence rounding when the cache is not unified, and require `kv_bytes` at most the budget. |
| 2 | native CC execution | Call `verify` on the owned checkout and diff. Require a passing `git apply --check`, the verifier path allowlist, the protected-path scan, an added default-off gate declaration, the three INFO marker signatures with every stats field named, and a `gate_unset_silence` result of `pass` or an explained `inconclusive`. Check by inspection what the scan cannot see: that the clamp runs before `create_memory`, that the recreate-once path cannot loop, that `pos_peak` reads only the generic interface, and that nothing but the context file and the new unit changed. |
| 3 | compile | Review the verifier's best-effort `g++ -fsyntax-only` result for new sources and headers. Then compile every changed translation unit under the configured engine build and link a runnable binary. `llama-context.cpp` is compiled into every tool; build `llama-cli`, `llama-server` and `llama-bench` to catch a link error from a changed context signature. |
| 4 | runtime acceptance | Within each frozen configuration compare plain stock, patched gate unset and patched gate set via byte-identical greedy stdout, with `-lv 4` and a request that fits the budget. Require one active line, one stats line, `kv_bytes` equal to the sum of the stock `KV buffer size` lines, `n_ctx_admitted` equal to `n_ctx_requested`, positive `pos_peak` and zero `slot_failures`. Then run with a budget smaller than the request and confirm `n_ctx_admitted` is smaller, the log says so, and a prompt longer than it fails with the stock placement warning counted in `slot_failures`. Cancel a request and confirm `seq_releases` increases. Repeat on a windowed or compressed model to confirm the mismatch path. |
| 5 | hardware measurement | Not a speed component. If authorized, record peak memory and the largest context that starts with and without the component under the same frozen workload and model, and report the difference, including zero. |

Use the [CC v2 Host command](VALIDATION.md) for a receipt. The equivalent native stdin packet is
`{"capability":"verify","inputs":{"checkout":"/owned/llama.cpp","diff_path":"/owned/candidate.diff"}}`.
Relative patch paths resolve from the native process working directory. Omitting
`diff_path` checks staged, unstaged and nonignored untracked edits against HEAD.
The verifier expects adjacent added C++ declarations equivalent to
`const char * gate = std::getenv("LLAMA_KV_ADMISSION");` and
`const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;`
(either may carry `static`). Use `LLAMA_LOG_INFO` with each required literal prefix in added lines:
`sequence_kv_cache: active`, `sequence_kv_cache: inactive (` and `sequence_kv_cache: stats`. The stats literal must name every field in
`kv_bytes, n_ctx_requested, n_ctx_admitted, pos_peak, seq_releases, slot_failures`. For an existing part include the final declarations and log calls in the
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
cached `getenv` check. Inspect `gate_read_cached`: `decode` runs for every batch and the sequence-removal API for every request, so the gate must be a `static` read evaluated once, and no `seq_pos_max` call may precede it. In the gate-unset arm at `-lv 4`,
require the saved server log to pass:

```sh
python helpers/check_markers.py candidate-unset.server.log --name sequence_kv_cache --expect-silent
python helpers/compare_outputs.py stock.stdout candidate-unset.stdout
```

Require all component marker lines to come from gate-set arms.

## Real effect: what to compare against

A component can be on and do nothing. Compare the candidate with stock under identical settings and report the
difference, including a null or negative one:

- Stock llama.cpp with the same `-c`, `-np`, `-kvu`, `-ctk`, `-ctv`, and with `--fit` set as the contract sets it (the arm admission must not worsen).
- Stock with `-c` lowered by hand to the admitted value, to separate the effect of the smaller context from the component.
- Same prompt, seed, `-ngl`, `-cmoe` and batch settings in every arm; only `LLAMA_KV_ADMISSION` changes.
- Report the largest context that loads and the memory left for the expert cache; a smaller KV is a trade, not a win by itself.

Match model, prompt, seed, request length, placement, load mode and every flag above between arms. Change only
`LLAMA_KV_ADMISSION`. Require the engagement counters in the stats line to be positive on a workload that should engage the
component before reading any timing.

## Resource admission

The KV budget is the ledger's grant for the cache after weights, compute buffers and headroom; without a ledger it is the cache device's free bytes minus the other components and 4 GiB. The request is clamped to the largest padded `n_ctx` that fits, and the real allocation from `memory_breakdown()` is checked against the budget after creation, with one smaller retry and then the stock fallback. `kv_bytes` is the real allocation and must never exceed the admitted budget; `check_stats.py --admitted-bytes` enforces it from the log.

## Gates

Plain-English pass and fail conditions for a node check and a release gate. Each is checkable from the diff, the
logs or the counters.

**Pass** when all of these hold:

- `kv_bytes` equals the real allocation and is at most the admitted budget; `n_ctx_admitted` is at most `n_ctx_requested` and any reduction is logged.
- A request that fits the budget runs with an unchanged context and byte-identical output; a prompt longer than the admitted context fails with the stock error and `slot_failures` counts it.
- A cancelled request raises `seq_releases` and the next request reuses its cells.
- With `LLAMA_KV_ADMISSION` unset, the `sequence_kv_cache: ` prefix appears nowhere in a `-lv 4` server log, stdout is byte-identical to stock, and the diff shows only one cached `getenv` check on that path.
- With `LLAMA_KV_ADMISSION=1`, the log carries one `sequence_kv_cache: active` or `sequence_kv_cache: inactive (<reason>)` line and one `sequence_kv_cache: stats` line whose fields satisfy the rules in `helpers/check_stats.py`.
- `verify` returns `done: true` with no failed check, and every `inconclusive` or `skipped` result has a written explanation.

**Fail** when any of these hold:

- A silent context reduction, or a budget equal to the requested size when the ledger would grant less.
- Any `seq_pos_max` call, counter or estimate computed with the gate unset.
- A change to a KV class, to cell placement or to the shift path.
- A memory or capacity claim from the estimate instead of `memory_breakdown()`.
- Any `sequence_kv_cache: ` line with the gate unset, any extra work on the unset path (a counter read, an allocation, a lock, a log call) or any change to stock output.
- A claim of engagement from a log that has only `inactive (...)`, or counters that are all zero on a workload built to engage the component.
- A budget taken from the requested size alone, without the admission and fallback described under Resource admission.
- An edit outside the allowlist or inside a protected path, a diff that does not apply, or a syntax error in a new file.
- A speed or benefit claim without a same-flag stock comparison on the target hardware.
