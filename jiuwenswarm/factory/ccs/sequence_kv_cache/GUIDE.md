# Sequence KV manager

Build admission and occupancy accounting for the sequence KV cache in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Stock allocates the cache for the context size the caller asked for. On a
DGX Spark the KV cache, the streamed experts, the compute buffers and the page cache share one pool, so a context
size that fits alone can leave no room for the others. The component estimates the KV bytes from the model's
per-layer K and V widths and the cache types, clamps `n_ctx` to the bytes the ledger admits (padded as stock pads),
verifies the real allocation through `memory_breakdown()`, and counts occupancy, releases and placement failures. It
does not change how cells are placed, shifted or read, and works through the `llama_memory_i` interface so the
DeepSeek and Muse cache variants are covered without touching them.

## Zero footprint when off

When `LLAMA_KV_ADMISSION` is unset, use the stock path after one cached `getenv` check. Do zero component work beyond that
check: no allocation, no lock, no counter read or write, no extra log call. Emit zero lines with the `sequence_kv_cache:`
prefix, including at teardown. The `active`, `inactive (<reason>)` and `stats` markers are emitted only when the
gate is set. Keep the cached presence bit distinct from eligibility so a set but invalid value can still report a
reason. Any value other than the literal `1` leaves the feature off.

```cpp
static const char * gate = std::getenv("LLAMA_KV_ADMISSION");
static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
if (!enabled) return;  // stock path: nothing else runs
```

## Scope

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the verifier. Prefer
additive, local hooks, a new file and an overload over editing a stock signature. The verifier reports likely
signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`, target, grants and
budget. From the contract use the model and workload, the requested context and parallelism (`-c`, `-np`, `-kvu`), the KV
types (`-ctk`, `-ctv`), the greedy stdout baseline and the shared capacity ledger with the bytes granted to the KV
cache. Preserve explicit contract settings.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Requested size | The context the caller asked for (`n_ctx`, padded to 256 as stock does) | Admission only ever lowers it. |
| KV budget | Ledger-admitted bytes for the KV cache; without a ledger, `ggml_backend_dev_memory` free bytes of the cache's device minus the model, compute and a 4 GiB headroom, floored at zero | The budget comes from admission, not from the request. Zero admitted bytes means `inactive (no capacity)` and the stock allocation. |
| Estimate | `bytes_per_cell * cells`, with `bytes_per_cell` the sum over layers of `ggml_row_size(type_k, n_embd_k_gqa) + ggml_row_size(type_v, n_embd_v_gqa)` | The arithmetic of the stock tensors; verified, not trusted. |
| Clamp | Largest padded `n_ctx` whose estimate fits the budget; `n_ctx_seq` follows as stock derives it. Reported as `n_ctx_admitted` | A smaller context is a visible, logged change, never a silent one. |
| Verification | After `create_memory`, compare `memory_breakdown()` KV bytes with the estimate; if the real bytes exceed the budget, recreate once at the next smaller padded size, then fall back to the stock request with `inactive (estimate mismatch)` | KV variants (sliding window, compressed, hybrid) differ from the simple estimate. |
| Occupancy | `pos_peak` is the largest `seq_pos_max + 1` seen over all sequences at the end of each `decode` | Interface-level; valid for every variant. |
| Releases | Count of `seq_rm` calls that remove a whole sequence (`p0 <= 0`, `p1 < 0`) | Shows that cancelled or finished sequences return their cells. |

## Markers and counters

| Marker | Meaning |
| --- | --- |
| `sequence_kv_cache: active budget_mib=<n> n_ctx=<n>` | Once, after the cache is created. `budget_mib` is the admitted KV budget and `n_ctx` the admitted context. |
| `sequence_kv_cache: inactive (<reason>)` | Gate set but admission is off: no capacity, estimate mismatch, context already smaller than the budget needs nothing. |
| `sequence_kv_cache: stats kv_bytes=<n> n_ctx_requested=<n> n_ctx_admitted=<n> pos_peak=<n> seq_releases=<n> slot_failures=<n>` | Once at context teardown. `kv_bytes` is the real allocation from `memory_breakdown()`. `n_ctx_admitted` never exceeds `n_ctx_requested`. |

## Build or revise

1. Confirm the checkout pin and inspect its current diff. Use [SOURCE-MAP.md](SOURCE-MAP.md) to trace the context-size derivation, `create_memory`, the `llama_memory_i` interface and the decode failure path. If admission or an occupancy record already exists in the owned tree, revise it in place.
2. Put the byte arithmetic, the clamp and the counters in `src/llama-kv-ledger.{h,cpp}`. State is one per context.
3. Before `create_memory`, estimate the KV bytes from the model hyper-parameters and the cache types, take the budget from the ledger with the documented fallback, and clamp `n_ctx` and `n_ctx_seq` as described. With the gate unset, leave both untouched.
4. After `create_memory`, read the KV bytes from `memory_breakdown()` and compare. On a mismatch above the budget recreate once smaller, then fall back and log `inactive (estimate mismatch)`.
5. At the end of each `decode`, update `pos_peak` from `seq_pos_max` over the active sequences, behind the cached gate. Count whole-sequence removals in `llama_memory_seq_rm` and placement failures at the stock warning site.
6. Emit the first-use decision and the stats line only when the gate is set.

## Runtime pitfalls

- Do not clamp silently. A caller that asked for 32768 and received 16384 must see `n_ctx_admitted` in the log and the stats; a prompt longer than the admitted context fails with the stock placement error.
- `--fit` may already have reduced the context. Admission works on the value it receives and may only reduce it further.
- The simple per-cell estimate is wrong for sliding-window, compressed and hybrid caches. Use it only to size the request, and let `memory_breakdown()` decide.
- Do not add a call into the KV classes; reading `seq_pos_max` on a hot path is cheap but still must not run with the gate unset.
- Library INFO lines appear at `-lv 4`. Capture stderr at that verbosity and require the `sequence_kv_cache: active` line.
- Compare outputs within one configuration, with identical `-c` after admission. A different context size can change the position embeddings only through RoPE scaling; confirm none is set.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

## Node contract

Use this snippet in a task's node contract. The verifier checks the `diff` output up to the named stage and an
independent reviewer judges it against the criteria, reading this capsule's method, validation and guide.

```json
{
 "node_id": "integrate_sequence_kv_cache",
 "kind": "integrate",
 "objective": "Add the sequence kv manager to the owned checkout by following its builder capsule, off by default.",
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
    "With its switch unset, the engine behaves exactly like stock: the context size and KV allocation are the stock ones, no occupancy call runs and no sequence_kv_cache line is printed, with identical output.",
    "With its switch set, it prints sequence_kv_cache active and a stats line whose kv_bytes equals the real KV allocation, n_ctx_admitted at most n_ctx_requested and positive pos_peak on a decode workload.",
    "kv_bytes never exceeds the admitted budget, the budget comes from ledger admission with a fallback, and a reduced context is logged, never silent.",
    "Only the allowed files change, the KV classes and the graph are untouched, and the diff applies to the pinned checkout."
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
   "memory.build_sequence_kv_cache",
   "factory.integration_skill",
   "factory.source_workbench"
  ],
  "capability": "memory.build_sequence_kv_cache.verify"
 },
 "verifiers": [
  {
   "output": "change",
   "verifier": "memory.build_sequence_kv_cache.verify",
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
A replay of the byte estimate against the real `memory_breakdown()` of at least one dense and one windowed model is part of completion. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.
