# Workspace allocator

Build a workspace budget for the compute buffers in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. `sched_reserve` allocates the scheduler's compute buffers for the worst-case
prompt graph, whose size grows with the micro-batch size `n_ubatch`. On a DGX Spark those bytes come out of the same
pool as the weights, the KV cache and the expert cache, and stock allocates them without asking what is left. The
component measures the worst-case demand with the scheduler's measure-only call, compares it with the bytes the
ledger admits, lowers `n_ubatch` to the largest divisor of `n_batch` that fits, then reserves for real. It records
reserved and peak bytes across re-reservations and allocation failures. It sits above the graph allocator and does
not change how buffers are laid out or reused inside a compute buffer.

## Zero footprint when off

When `LLAMA_WORKSPACE_BUDGET` is unset, use the stock path after one cached `getenv` check. Do zero component work beyond that
check: no allocation, no lock, no counter read or write, no extra log call. Emit zero lines with the `workspace_allocator:`
prefix, including at teardown. The `active`, `inactive (<reason>)` and `stats` markers are emitted only when the
gate is set. Keep the cached presence bit distinct from eligibility so a set but invalid value can still report a
reason. Any value other than the literal `1` leaves the feature off.

```cpp
static const char * gate = std::getenv("LLAMA_WORKSPACE_BUDGET");
static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
if (!enabled) return;  // stock path: nothing else runs
```

## Scope

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the capsule checker. Prefer
additive, local hooks, a new file and an overload over editing a stock signature. The capsule checker reports likely
signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`, target, grants and
budget. From the contract use the model and workload, `-b` and `-ub`, the greedy stdout baseline and the shared capacity
ledger with the bytes granted to compute buffers. Preserve explicit contract settings; an explicit `-ub` is a request, not
a constraint, but the admitted value must be reported.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Workspace budget | Net workspace grant after weights, KV, expert reservations and headroom. Use MemAvailable and cgroup remaining capacity (METHOD.md) | The budget comes from admission, not from the request. Zero admitted bytes means `inactive (no capacity)` and the stock reservation. |
| Measurement | `graph_reserve(..., split_only = true, sizes)` for prompt, decode and every retained shape; sum per-backend maxima | Probe before real reserve. Host metadata can allocate and existing buffers can be freed. |
| Search | Largest divisor of `n_batch` that is at most the requested `n_ubatch`, at least 32, whose measured size fits; try all eligible divisors descending until the first fit | Descending order makes the first fit the largest. The helper’s linear model estimates demand for fixture replay. |
| Ineligible | Encoders and non-causal attention (`n_ubatch >= n_tokens_all` is required), embeddings and training contexts | Lowering `n_ubatch` would break their assertions; report `inactive (<reason>)`. |
| Failure | If nothing fits, keep the stock request and let the stock reservation and its pipeline-parallel retry run; count `alloc_failures` when the stock path then fails | Do not hide or duplicate the stock fallback. |
| Peak | `peak_bytes` is the largest total of allocated compute bytes after any reservation in the context's life | Re-reservations on a shape change can exceed the first. |

## Markers and counters

| Marker | Meaning |
| --- | --- |
| `workspace_allocator: active budget_mib=<n> n_ubatch=<n>` | Once, after the first admitted reservation. `n_ubatch` is the admitted micro-batch size. |
| `workspace_allocator: inactive (<reason>)` | Gate set but admission is off: no capacity, ineligible context, nothing fits. |
| `workspace_allocator: stats reserved_bytes=<n> peak_bytes=<n> n_ubatch_requested=<n> n_ubatch_admitted=<n> reserves=<n> alloc_failures=<n>` | Once at context teardown. `reserved_bytes` is the final allocation, `peak_bytes` the largest, both from the scheduler's own buffer sizes. `n_ubatch_admitted` never exceeds `n_ubatch_requested`. |

## Build or revise

1. Confirm the checkout pin and inspect its current diff. Use [SOURCE-MAP.md](SOURCE-MAP.md) to trace `sched_reserve`, `graph_reserve` and the measure-only scheduler call. If a budget or admission already exists in the owned tree, revise it in place.
2. Put the budget arithmetic, the search over micro-batch sizes and the counters in `src/llama-workspace-ledger.{h,cpp}`. State is one per context.
3. In `sched_reserve`, after the `sched_need_reserve` early return, read the gate once. When it is set and the context is eligible, measure the prompt and decode graphs through `graph_reserve` with `split_only` and a sizes array, and compare the sum with the budget.
4. If it does not fit, lower `cparams.n_ubatch` to the next smaller divisor of `n_batch` and measure again, until the first fit or exhaustion. Keep the new value in `cparams` so every later use sees it, and log it in the active line.
5. Reserve for real as stock does. After reservation read the per-backend sizes the stock code already reads, update `reserved_bytes`, `peak_bytes` and `reserves`, and count a stock allocation failure in `alloc_failures`.
6. Emit the first-use decision and the stats line only when the gate is set. With the gate unset `sched_reserve` is byte for byte stock after the early return.

Check each graph result before reading its size vector. Treat a failed measurement as
unknown demand and resume the original stock request with a reason. Wrap ledger creation,
graph construction, candidate enumeration and callback allocation together. Restore the
original requested microbatch and derived token/output counts on fallback. Follow the
stock pipeline-parallel retry. Record successful fallback allocations after a prior
admission so lifetime accounting survives changes of eligibility.

## Runtime pitfalls

- `n_ubatch` changes how a prompt is chunked. Greedy output at a different `n_ubatch` can differ in the last bits of a matmul. Compare the gate-set run with a stock run at the same admitted `-ub`, never with the original `-ub`.
- Measure, do not extrapolate: compute buffers are not exactly linear in `n_ubatch` (attention masks, outputs). The two-point helper model is for fixture replay.
- `graph_reserve` with `split_only` still builds the graph. Do it once per candidate and reuse the stock reservation for the real allocation.
- A lower `n_ubatch` slows prefill. State the admitted value next to any timing; a memory win bought with slower prefill is a trade.
- On unified memory the CUDA and the host compute buffers draw on one pool; sum the pool, not one backend.
- Library INFO lines appear at `-lv 4`. Capture stderr at that verbosity and require the `workspace_allocator: active` line.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

The actor tool `compare_budget` uses the bundled helper. Compare a single reservation log against a workspace budget at its displayed precision.

## Bound capsule

Deliver the candidate diff and the build, parity and activation evidence requested by the
assigned task. The capsule checker uses this capsule’s rules and native tool to sign off its
part. The node verifier judges the integrated outputs against the node contract.

For a node that delivers `change`, the scheduler can bind this capsule in its node contract.

```json
{"cc": "memory.build_workspace_allocator", "outputs": ["change"],
 "checker": {"tool": "memory.build_workspace_allocator.verify", "stage": "native CC execution"}}
```

## Done

Keep the candidate diff and the ordered checks in [METHOD.md](METHOD.md). The native `verify` result covers
static checks. Builder completion also requires a configured compile of every touched translation unit, runtime
marker evidence including the gate-unset silence arm, output parity, and the replay named in METHOD stage 1.
Compare exact scheduler bytes at the admitted microbatch. The rounded stock log supports only an interval comparison. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.
