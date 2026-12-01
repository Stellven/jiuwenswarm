# Verification method

Run these checks in order and retain the diff, source pin, workload identity,
commands and outputs with the task.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run the capsule's unittest suite. Exercise a good diff, a commented and a missing INFO marker, a stats line missing a field, a protected-path edit (the graph allocator), an inapplicable diff, a gate that enables by default and a gate without the literal `1`. Parse a synthetic load log with `helpers/workspace_budget.py`, fit the two-point model and compare the candidate's choice of `n_ubatch` with the helper's on the same budgets: a divisor of `n_batch`, the largest that fits, and nothing when the floor does not fit. Replay a budget check on a log with two backends. |
| 2 | native CC execution | Call `verify` on the owned checkout and diff. Require a passing `git apply --check`, the path allowlist, the protected-path scan, an added default-off gate declaration, the three INFO marker signatures with every stats field named, and either a passing `gate_unset_silence` or an inconclusive scan with a passing `gate_unset_parity` and a checked call path. Check by inspection what the scan cannot see: that the gate is read after the `sched_need_reserve` early return, that the measurement avoids new backend compute buffers, that the search exhausts eligible divisors, that `cparams.n_ubatch` is the only value changed and that ineligible contexts return before any measurement. |
| 3 | compile | Review the capsule checker's `g++ -fsyntax-only` result for new sources and headers. Then compile every changed translation unit under the configured engine build and link a runnable binary. `llama-context.cpp` is compiled into every tool; build `llama-cli`, `llama-server` and `llama-bench`. |
| 4 | runtime acceptance | Within each frozen configuration compare plain stock, patched gate unset and patched gate set via byte-identical greedy stdout, with `-lv 4`, at a budget that fits the requested `-ub`: gate set must report the requested `n_ubatch` and equal stock. Then set a budget below the requested demand, read the admitted `n_ubatch` from the active line, run stock again with `-ub` equal to it and require byte-identical stdout with the gate-set run. Require `reserved_bytes` equal to exact per-backend scheduler bytes of that run and `peak_bytes` at most the admitted budget (`check_stats.py --admitted-bytes`). Run a non-causal or embedding model and confirm `inactive (<reason>)` with unchanged stock settings. Count completed reservation bytes even after admission becomes inactive. |
| 5 | hardware measurement | If authorized, measure prefill throughput and peak memory for stock at the original `-ub`, stock at the admitted `-ub` and the component under the same frozen workload with the factory's paired method. The component and stock-at-admitted `-ub` must agree. Report null or negative outcomes as measured. |

Use the [CC v2 Host command](VALIDATION.md) for a receipt. The equivalent native stdin packet is
`{"capability":"verify","inputs":{"checkout":"/owned/llama.cpp","diff_path":"/owned/candidate.diff"}}`.
Relative patch paths resolve from the native process working directory. Omitting
`diff_path` checks staged, unstaged and nonignored untracked edits against HEAD.
The capsule checker expects adjacent added C++ declarations equivalent to
`const char * gate = std::getenv("LLAMA_WORKSPACE_BUDGET");` and
`const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;`
(either may carry `static`). Use `LLAMA_LOG_INFO` with each required literal prefix in added lines:
`workspace_allocator: active`, `workspace_allocator: inactive (` and `workspace_allocator: stats`. The stats literal must name every field in
`reserved_bytes, peak_bytes, n_ubatch_requested, n_ubatch_admitted, reserves, alloc_failures`. For an existing part include the final declarations and log calls in the
candidate diff, rather than relying on strings outside the diff. The static gate and marker scans check source
shape. Inspect control flow and use runtime acceptance to establish their behavior. The syntax probe checks an
isolated overlay of the patched files.

A failed check or an inconclusive gate scan without matching unset captures keeps `done` false. A missing compiler tool halts the check. A skip for missing include context supplies no compile evidence. A fixture pass establishes fixture coverage. An apply pass establishes applicability. A
configured compile establishes compilation and linking. Use runtime acceptance for parity, activation and
observed fallback. Use hardware measurement for a speed claim. Do not infer runtime engagement, output parity,
the component's own invariants or speed from a fixture, a native signature check or a compile.

## Gate-unset silence check

Inspect `verify` result `gate_unset_silence` and trace any inconclusive call through the local code and its
callers. Review first use, fallback and teardown for an early stock return with no component work beyond one
cached `getenv` check. Inspect `gate_read_cached`: the gate is evaluated inside `sched_reserve`, after the `sched_need_reserve` early return, so it runs once per reservation and never per decode. A plain local read there is acceptable; a read before the early return would run on every decode and is a defect. In the gate-unset arm at `-lv 4`,
require the saved server log to pass:

```sh
python helpers/check_markers.py candidate-unset.server.log --name workspace_allocator --expect-silent
python helpers/compare_outputs.py stock.stdout candidate-unset.stdout
```

Require all component marker lines to come from gate-set arms.

## Real effect: what to compare against

A component can be on and do nothing. Compare the candidate with stock under identical settings and report the
difference, including a null or negative one:

- Stock llama.cpp at the same `-b` and the original `-ub` (what the contract asked for), and stock at the admitted `-ub` (what the component produced). A claim needs both.
- Stock with `--fit` set as the contract sets it, since it sizes the context and layers once at startup.
- Same prompt, seed, `-ngl`, `-cmoe`, `-c` and `-np` in every arm; only `LLAMA_WORKSPACE_BUDGET` changes.
- Report prefill time alongside memory: a smaller micro-batch frees bytes and costs time.

Match model, prompt, seed, request length, placement, load mode and every flag above between arms. For matched-size stock change only the admitted `-ub`. Require positive completed reserves and reserved bytes on a workload that should engage the
component before reading any timing.

## Resource admission

The grant is a reservation in bytes, scoped to the physical pool and the lifetime of this
context. Consume it before allocating and release it on rollback or teardown. On Spark, host
and CUDA share one pool. The capacity owner takes the minimum of Linux MemAvailable and
remaining cgroup capacity (finite ancestor limits minus their current usage), subtracts
outstanding reservations and operator headroom with saturating arithmetic, and serializes
competing grants. Count resident weights and buffers once. Never use the backend free-memory
figure. A per-process environment cap can lower a grant. It cannot establish shared ownership.
Use the assigned capacity owner’s interface. For an isolated pool, a local owner may issue
a grant under the same accounting rules. If ownership or measurements are unknown, record
the missing input and take stock.

Credit an existing reservation to its owner on re-reserve. Probe a fresh scheduler before
real allocation. Measure-only builds host graph metadata and can free an existing buffer.
For every eligible divisor in descending order, check success of both prompt and decode
graph measurements. Sum the per-backend maxima over all retained shapes, checking overflow.
On this pin the ggml size probe returns void and has internal assertions. Validate its
preconditions before calling it. A C++ catch cannot recover from a process abort. Bypass
any shape for which the measurement and its error path cannot be established. Stop at the first measured fit or exhaust all candidates.
For every completed reservation, including later inactive fallback, retain actual bytes,
lifetime peak, and failure count. Compare the active reservation to its grant at that
reservation, and compare lifetime peak to the grant only for runs under one active grant.
Read exact scheduler bytes; two-decimal MiB log lines give a rounding interval per backend.

Put every fallible feature operation inside a no-throw boundary. Check null and status
returns as well as exceptions. Publish state only after success. On failure discard tentative
state, restore the original parameters, report the reason with the gate set, and resume stock.
An error from stock itself keeps its ordinary result. Inject a failure at each acquisition and
verify recovery, including a second request or reservation after failure.

An inconclusive gate_unset_silence row leaves silence unproved. Trace gate ownership to
every call site including teardown and retain the silent gate-unset log plus byte-identical
stock output. Halt sign-off while either proof is missing.

## Gates

Plain-English pass and fail conditions for capsule checks and the release gate. Each is checkable from the diff, the
logs or the counters.

**Pass** when all of these hold:

- Greedy stdout with the gate set equals stock run at the same admitted `-ub` byte for byte, and equals stock at the original `-ub` when the budget fits.
- `reserved_bytes` equals the sum of the stock compute buffer sizes, `peak_bytes` is at most the grant during a single-grant active run, and `n_ubatch_admitted` divides `n_batch`.
- A non-causal, encoder or embedding context reports inactive and keeps the requested `n_ubatch`.
- With `LLAMA_WORKSPACE_BUDGET` unset, the `workspace_allocator: ` prefix appears nowhere in a `-lv 4` server log, stdout is byte-identical to stock, and the diff shows only one cached `getenv` check on that path.
- With `LLAMA_WORKSPACE_BUDGET=1`, the log carries one `workspace_allocator: active` or `workspace_allocator: inactive (<reason>)` line and one `workspace_allocator: stats` line whose fields satisfy the rules in `helpers/check_stats.py`.
- `verify` returns `done: true` with no failed check, and evidence exists for each required stage.

**Fail** when any of these hold:

- A silent `n_ubatch` reduction, or an admitted value that does not divide `n_batch`.
- A gate read before the `sched_need_reserve` early return, or a measurement made with the gate unset.
- A backend compute buffer allocated to test a candidate, or any change to the graph allocator or scheduler.
- A memory claim from the model instead of the scheduler's measured sizes, or a speed claim that ignores the smaller micro-batch.
- Any `workspace_allocator: ` line with the gate unset, any extra work on the unset path (a counter read, an allocation, a lock, a log call) or any change to stock output.
- A claim of engagement from a log that has only `inactive (...)`, or counters that are all zero on a workload built to engage the component.
- A budget taken from the requested size alone, without the admission and fallback described under Resource admission.
- An edit outside the allowlist or inside a protected path, a diff that does not apply, or a syntax error in a new file.
- A speed or benefit claim without a same-flag stock comparison on the target hardware.
