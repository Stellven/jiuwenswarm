# Verification method

Run these checks in order and retain the diff, source pin, workload identity,
commands and outputs with the task.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run the capsule's unittest suite. Exercise a good diff, a commented and a missing INFO marker, a stats line missing a field, a protected-path edit (the stock drafters), an inapplicable diff, a gate that enables by default, a gate without the literal `1` and a plain (uncached) gate read. Replay the candidate's controller against `helpers/depth_controller.py` on a recorded acceptance trace: compare the depth sequence step by step, assert the depth stays within `[d_min, d_max]` and at most `n_draft_max`, assert `tokens_accepted` at most `tokens_drafted`, and compare `depth_changes`. |
| 2 | native CC execution | Call `verify` on the owned checkout and diff. Require a passing `git apply --check`, the verifier path allowlist, the protected-path scan, an added default-off gate declaration, the three INFO marker signatures with every stats field named, and a `gate_unset_silence` result of `pass` or an explained `inconclusive`. Check by inspection what the scan cannot see: that the controller can only lower the depth, that it is reset per request, that the accept hook passes the stock accepted count unchanged and that nothing in `common/` changed. |
| 3 | compile | Review the verifier's best-effort `g++ -fsyntax-only` result for new sources and headers. Then compile every changed translation unit under the configured engine build and link a runnable binary. `server-context.cpp` is large; build `llama-server` itself, not only the changed files. |
| 4 | runtime acceptance | Within each frozen configuration compare plain stock, patched gate unset and patched gate set over a mixed-acceptance request sequence with `-lv 4`, a drafter configured and a deterministic sampler. Require gate-unset stdout byte-identical to stock, and gate-set stdout identical to a stock run where output is byte-stable (state the tolerance otherwise). Require one active line, one stats line, positive `drafts` and `depth_changes`, `tokens_accepted` at most `tokens_drafted` and `depth_last` at most `depth_max`. Run with speculation off and confirm `inactive (<reason>)` and zero counters. |
| 5 | hardware measurement | If authorized, measure decode throughput and expert bytes streamed per generated token for stock at the configured depth, stock at depth 1 and the component under the same frozen workload with the factory's paired method. A controller that does not beat the better of the two fixed depths is a negative result. Report null or negative outcomes as measured. |

Use the [CC v2 Host command](VALIDATION.md) for a receipt. The equivalent native stdin packet is
`{"capability":"verify","inputs":{"checkout":"/owned/llama.cpp","diff_path":"/owned/candidate.diff"}}`.
Relative patch paths resolve from the native process working directory. Omitting
`diff_path` checks staged, unstaged and nonignored untracked edits against HEAD.
The verifier expects adjacent added C++ declarations equivalent to
`const char * gate = std::getenv("LLAMA_SPEC_DEPTH_CONTROL");` and
`const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;`
(either may carry `static`). Use `LOG_INF` with each required literal prefix in added lines:
`speculative_decoder: active`, `speculative_decoder: inactive (` and `speculative_decoder: stats`. The stats literal must name every field in
`drafts, tokens_drafted, tokens_accepted, depth_changes, depth_last, depth_max`. For an existing part include the final declarations and log calls in the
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
cached `getenv` check. Inspect `gate_read_cached`: the depth is decided for every slot on every draft step, so the gate must be a `static` read evaluated once and no controller state may be read before it. In the gate-unset arm at `-lv 4`,
require the saved server log to pass:

```sh
python helpers/check_markers.py candidate-unset.server.log --name speculative_decoder --expect-silent
python helpers/compare_outputs.py stock.stdout candidate-unset.stdout
```

Require all component marker lines to come from gate-set arms.

## Real effect: what to compare against

A component can be on and do nothing. Compare the candidate with stock under identical settings and report the
difference, including a null or negative one:

- Stock speculative decoding at the configured `--spec-draft-n-max` (the arm the controller must beat) and at depth 1.
- Stock without speculation (`--spec-type` none) as the floor; a drafter that does not beat it is not a candidate for control.
- Same model, drafter, prompts, seed, `-np`, `-c`, `-ngl` and `-cmoe` in every arm; only `LLAMA_SPEC_DEPTH_CONTROL` changes.
- Match the drafter's own settings (`--spec-draft-p-min`, ngram sizes); they change acceptance more than depth does.

Match model, prompt, seed, request length, placement, load mode and every flag above between arms. Change only
`LLAMA_SPEC_DEPTH_CONTROL`. Require the engagement counters in the stats line to be positive on a workload that should engage the
component before reading any timing.

## Resource admission

This component allocates no memory beyond per-slot counters, so it holds no ledger entry and `check_stats.py` has no admitted-bytes bound. Its admission is the depth ceiling: the depth is `min(configured maximum, get_n_draft_max, controller depth)` and never higher, and a marginal cost taken from the default is reported as such in the active line.

## Gates

Plain-English pass and fail conditions for a node check and a release gate. Each is checkable from the diff, the
logs or the counters.

**Pass** when all of these hold:

- Greedy stdout with the gate unset equals stock byte for byte, and with the gate set equals stock on a deterministic, byte-stable workload.
- `tokens_accepted` is at most `tokens_drafted`, `depth_last` is at most `depth_max`, and `depth_changes` is positive on a workload that mixes high and low acceptance.
- The controller's depth sequence equals the reference on the recorded acceptance trace.
- With `LLAMA_SPEC_DEPTH_CONTROL` unset, the `speculative_decoder: ` prefix appears nowhere in a `-lv 4` server log, stdout is byte-identical to stock, and the diff shows only one cached `getenv` check on that path.
- With `LLAMA_SPEC_DEPTH_CONTROL=1`, the log carries one `speculative_decoder: active` or `speculative_decoder: inactive (<reason>)` line and one `speculative_decoder: stats` line whose fields satisfy the rules in `helpers/check_stats.py`.
- `verify` returns `done: true` with no failed check, and every `inconclusive` or `skipped` result has a written explanation.

**Fail** when any of these hold:

- A depth above the configured maximum or `get_n_draft_max`, or a change to `common/speculative.cpp`.
- Controller state read, a counter written or a lock taken with the gate unset, or a non-static gate read at the draft request.
- A throughput claim that does not beat both fixed depths, or from the counters alone.
- A cost model value hidden from the log, or tuned on a single prompt.
- Any `speculative_decoder: ` line with the gate unset, any extra work on the unset path (a counter read, an allocation, a lock, a log call) or any change to stock output.
- A claim of engagement from a log that has only `inactive (...)`, or counters that are all zero on a workload built to engage the component.
- A budget taken from the requested size alone, without the admission and fallback described under Resource admission.
- An edit outside the allowlist or inside a protected path, a diff that does not apply, or a syntax error in a new file.
- A speed or benefit claim without a same-flag stock comparison on the target hardware.
