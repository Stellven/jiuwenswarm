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

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the verifier. Prefer
additive, local hooks, a new file and an overload over editing a stock signature. The verifier reports likely
signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`, target, grants and
budget. From the contract use the model and workload, `-b` and `-ub`, the greedy stdout baseline and the shared capacity
ledger with the bytes granted to compute buffers. Preserve explicit contract settings; an explicit `-ub` is a request, not
a constraint, but the admitted value must be reported.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Workspace budget | Ledger-admitted bytes for compute buffers; without a ledger, `ggml_backend_dev_memory` free bytes of the device after the weights and KV cache, minus a 4 GiB headroom, floored at zero | The budget comes from admission, not from the request. Zero admitted bytes means `inactive (no capacity)` and the stock reservation. |
| Measurement | `graph_reserve(..., split_only = true, sizes)` for the prompt graph at the requested `n_ubatch`; sum over backends in the admitted pool | Measure-only: it allocates nothing, so a failed fit costs no memory. |
| Search | Largest divisor of `n_batch` that is at most the requested `n_ubatch`, at least 32, whose measured size fits; at most 8 measurements, each of which re-measures rather than extrapolating | Keeps `n_batch % n_ubatch == 0` and bounds the startup cost. The helper's linear model only chooses the order to try. |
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
3. In `sched_reserve`, after the `sched_need_reserve` early return, read the gate once. When it is set and the context is eligible, measure the prompt graph at the requested `n_ubatch` through `graph_reserve` with `split_only` and a sizes array, and compare the sum with the budget.
4. If it does not fit, lower `cparams.n_ubatch` to the next smaller divisor of `n_batch` and measure again, up to the limit in Defaults. Keep the new value in `cparams` so every later use sees it, and log it in the active line.
5. Reserve for real as stock does. After reservation read the per-backend sizes the stock code already reads, update `reserved_bytes`, `peak_bytes` and `reserves`, and count a stock allocation failure in `alloc_failures`.
6. Emit the first-use decision and the stats line only when the gate is set. With the gate unset `sched_reserve` is byte for byte stock after the early return.

## Runtime pitfalls

- `n_ubatch` changes how a prompt is chunked. Greedy output at a different `n_ubatch` can differ in the last bits of a matmul. Compare the gate-set run with a stock run at the same admitted `-ub`, never with the original `-ub`.
- Measure, do not extrapolate: compute buffers are not exactly linear in `n_ubatch` (attention masks, outputs). The helper's two-point model only orders the search.
- `graph_reserve` with `split_only` still builds the graph. Do it once per candidate and reuse the stock reservation for the real allocation.
- A lower `n_ubatch` slows prefill. State the admitted value next to any timing; a memory win bought with slower prefill is a trade.
- On unified memory the CUDA and the host compute buffers draw on one pool; sum the pool, not one backend.
- Library INFO lines appear at `-lv 4`. Capture stderr at that verbosity and require the `workspace_allocator: active` line.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

## Node contract

Use this snippet in a task's node contract. The verifier checks the `diff` output up to the named stage and an
independent reviewer judges it against the criteria, reading this capsule's method, validation and guide.

```json
{
 "node_id": "integrate_workspace_allocator",
 "kind": "integrate",
 "objective": "Add the workspace allocator to the owned checkout by following its builder capsule, off by default.",
 "requirement_ids": [
  "gate_unset_parity",
  "gate_set_activation"
 ],
 "predecessors": [
  "inspect_engine"
 ],
 "inputs": [
  {
   "name": "engine_map",
   "from": "inspect_engine.engine_map"
  }
 ],
 "outputs": [
  {
   "name": "change",
   "kind": "diff",
   "criteria": [
    "With its switch unset, the engine behaves exactly like stock: `sched_reserve` reserves for the requested n_ubatch, no measure-only call or counter runs and no workspace_allocator line is printed, with identical output.",
    "With its switch set, it prints workspace_allocator active and a stats line whose reserved_bytes equals the stock compute buffer sizes at the admitted n_ubatch, with n_ubatch_admitted a divisor of n_batch and at most n_ubatch_requested.",
    "peak_bytes never exceeds the admitted budget when a fitting n_ubatch exists, the budget comes from ledger admission with a fallback, and a reduced n_ubatch is logged.",
    "Only the allowed files change, the graph allocator and scheduler are untouched, and the diff applies to the pinned checkout."
   ]
  }
 ],
 "evidence_obligations": [
  "captured_input_and_output",
  "mandatory_checks",
  "semantic_assessment"
 ],
 "node_limits": {
  "turns": 40,
  "build_attempts": 0
 },
 "authority_ceiling": {
  "effects": [
   "workspace.read",
   "workspace.write",
   "process.exec"
  ],
  "workspace": "write"
 },
 "work": {
  "helpful_ccs": [
   "memory.build_workspace_allocator",
   "factory.integration_skill",
   "factory.source_workbench"
  ],
  "capability": "memory.build_workspace_allocator.verify"
 },
 "verifiers": [
  {
   "output": "change",
   "verifier": "memory.build_workspace_allocator.verify",
   "stage": "native CC execution",
   "review": true
  }
 ],
 "hands_to": "combine"
}
```

## Done

Keep the candidate diff and the ordered checks in [METHOD.md](METHOD.md). The native `verify` result covers
static checks. Builder completion also requires a configured compile of every touched translation unit, runtime
marker evidence including the gate-unset silence arm, output parity, and the replay named in METHOD stage 1.
A check that the measured bytes equal the stock `compute buffer size` lines for the same `n_ubatch` is part of completion. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.
